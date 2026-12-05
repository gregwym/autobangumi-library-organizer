import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from test_engine import env as env

from library_organizer.planner import fingerprint


@pytest.fixture
async def archived_series(env):
    engine, first, source = env
    second = {**first, "key": "b" * 32, "rule_id": 2, "files": []}
    first["files"] = []
    tasks = [first, second]
    for season, task in enumerate(tasks, 1):
        offset = 0 if season == 1 else -12
        engine.store.bind(task["key"], {"tmdb_id": season, "season": 1, "episode_offset": offset})
        numbers = range(1, 13) if season == 1 else range(13, 19)
        names = [
            f"Show - {number:02d}{suffix}" for number in numbers for suffix in (".mkv", ".chs.ass")
        ] + ["Fonts/font.ttf"]
        for name in names:
            path = source.parent / task["key"] / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(task["key"] + name)
            task["files"].append(
                dict(
                    index=len(task["files"]),
                    name=name,
                    source=str(path),
                    fingerprint=fingerprint(path),
                    progress=1,
                )
            )
    engine.bridge.scan.return_value = tasks
    engine.bridge.metadata.side_effect = lambda mapping: {
        "title": f"Series {mapping.tmdb_id}",
        "episodes": list(range(1, 13)),
    }
    initial = await engine.preview()
    result = await engine.apply(initial["token"])
    assert all(row["state"] == "linked" for row in result["results"])
    roots = sorted({Path(item["work_root"]) for item in initial["items"]})
    engine.bridge.request_media_server_refresh = Mock()
    for season, task in enumerate(tasks, 1):
        engine.store.bind(
            task["key"],
            {"tmdb_id": 9, "season": season, "episode_offset": 0 if season == 1 else -12},
        )
    return engine, tasks, roots


@pytest.mark.parametrize("replace_marker", [False, True])
async def test_two_seasons_merge_removes_empty_old_trees(archived_series, replace_marker):
    engine, tasks, roots = archived_series
    for root in roots:
        (root / "empty sibling" / "nested").mkdir(parents=True)
        if replace_marker:
            marker = root / "_resources" / ".ignore"
            marker.unlink()
            marker.touch()  # Legacy/user-created empty markers need no ownership record.
    plan = await engine.preview()
    result = await engine.apply(plan["token"])
    assert len(result["results"]) == 38
    assert all(row["state"] == "linked" for row in result["results"])
    assert all(not root.exists() for root in roots)
    assert len({item["work_root"] for item in plan["items"]}) == 1
    for item in plan["items"]:
        assert Path(item["target"]).read_bytes() == Path(item["source"]).read_bytes()
    for task in tasks:
        for item in task["files"]:
            assert fingerprint(Path(item["source"])) == item["fingerprint"]
    assert (Path(engine.options.library_root) / engine.options.tv_subdirectory).is_dir()
    engine.bridge.request_media_server_refresh.assert_called_once()


@pytest.mark.parametrize("blocker", ["resource", "empty-resource", "nonempty-marker", "symlink"])
async def test_migration_preserves_other_content(archived_series, tmp_path, blocker):
    engine, _, roots = archived_series
    archive = roots[0] / "_resources"
    marker = archive / ".ignore"
    if blocker == "nonempty-marker":
        marker.write_bytes(b"user rule")
        kept = marker
    else:
        kept = archive / ".user-resource"
        if blocker == "symlink":
            outside = tmp_path / "outside"
            outside.mkdir()
            (outside / ".ignore").touch()
            kept.symlink_to(outside, target_is_directory=True)
        else:
            kept.write_bytes(b"" if blocker == "empty-resource" else b"user content")
    result = await engine.apply((await engine.preview())["token"])
    assert all(row["state"] == "linked" for row in result["results"])
    assert kept.exists() and marker.is_file() and roots[0].is_dir()
    assert not roots[1].exists()
    if blocker == "symlink":
        assert kept.is_symlink() and (outside / ".ignore").is_file()
    else:
        assert kept.read_bytes() == (
            b"user rule"
            if blocker == "nonempty-marker"
            else b""
            if blocker == "empty-resource"
            else b"user content"
        )


@pytest.mark.parametrize("keep_media", [False, True])
async def test_archive_move_refreshes_only_if_old_work_disappears(env, keep_media):
    engine, task, source = env
    font = source.parent / "font.ttf"
    font.write_bytes(b"font")
    resource = dict(
        name=font.name,
        source=str(font),
        fingerprint=fingerprint(font),
        progress=1,
        index=0,
    )
    archive = {**task, "key": "b" * 32, "rule_id": 2, "files": [resource]}
    engine.store.bind(archive["key"], {"tmdb_id": 1})
    engine.bridge.scan.return_value = [task, archive] if keep_media else [archive]
    initial = await engine.preview()
    old_work = Path(initial["items"][0]["work_root"])
    await engine.apply(initial["token"])
    engine.bridge.request_media_server_refresh = Mock()
    engine.store.bind(archive["key"], {"tmdb_id": 9})
    result = await engine.apply((await engine.preview())["token"])
    row = next(row for row in result["results"] if row["source"] == str(font))
    assert row["state"] == "linked"
    assert Path(row["target"]).read_bytes() == font.read_bytes()
    assert old_work.exists() == keep_media
    assert not (old_work / "_resources").exists()
    assert row["library_changed"] == (not keep_media)
    if keep_media:
        engine.bridge.request_media_server_refresh.assert_not_called()
    else:
        engine.bridge.request_media_server_refresh.assert_called_once()


@pytest.mark.parametrize(
    "root_kind", ["source_root", "collections_root", "tv_subdirectory", "movie_subdirectory"]
)
def test_cleanup_preserves_configured_roots(env, root_kind):
    engine, _, _ = env
    root = Path(engine.options.library_root)
    if root_kind.endswith("subdirectory"):
        protected = root / getattr(engine.options, root_kind)
    else:
        protected = root / root_kind
        setattr(engine.options, root_kind, str(protected))
    leaf = protected / "empty"
    leaf.mkdir(parents=True)
    engine.prune_empty_directories(leaf)
    assert protected.is_dir()


@pytest.mark.parametrize("nested_work", [False, True])
async def test_native_adoption_preserves_sibling_historical_archive(env, nested_work):
    engine, task, source = env
    group = Path(engine.options.library_root) / "NativeGroup"
    old = (group / "CurrentShow" if nested_work else group) / source.name
    old.parent.mkdir(parents=True)
    os.link(source, old)
    marker = group / "UnrelatedShow" / "_resources" / ".ignore"
    marker.parent.mkdir(parents=True)
    marker.touch()
    expected = fingerprint(marker)
    engine.bridge.legacy_layout = AsyncMock(
        return_value={"records": {str(old): [fingerprint(source), fingerprint(old)]}}
    )
    plan = await engine.preview(rule_id=task["rule_id"])
    assert plan["items"][0]["operation"] == "adopt"
    result = await engine.apply(plan["token"], rule_id=task["rule_id"])
    row = result["results"][0]
    assert row["state"] == "linked" and row["action"] == "relocated"
    assert Path(row["target"]).read_bytes() == source.read_bytes()
    assert old.parent.exists() == (not nested_work)
    assert marker.is_file() and fingerprint(marker) == expected


async def test_archive_mapping_conflict_retry_cleans_previous_successful_work(env):
    engine, task, source = env
    task["files"][0]["name"] = "Fonts/font.ttf"
    initial = await engine.preview(rule_id=task["rule_id"])
    old_work = Path(initial["items"][0]["work_root"])
    await engine.apply(initial["token"], rule_id=task["rule_id"])
    engine.bridge.request_media_server_refresh = Mock()
    engine.store.bind(task["key"], {"tmdb_id": 9})
    changed = await engine.preview(rule_id=task["rule_id"])
    conflict = Path(changed["items"][0]["target"])
    conflict.parent.mkdir(parents=True)
    conflict.write_bytes(b"different user content")
    held = await engine.preview(rule_id=task["rule_id"])
    result = await engine.apply(held["token"], rule_id=task["rule_id"])
    assert result["results"][0]["state"] == "held"
    assert conflict.read_bytes() == b"different user content"
    engine.bridge.request_media_server_refresh.assert_not_called()
    conflict.unlink()
    result = await engine.apply(
        (await engine.preview(rule_id=task["rule_id"]))["token"], rule_id=task["rule_id"]
    )
    assert result["results"][0]["state"] == "linked"
    assert conflict.read_bytes() == source.read_bytes()
    assert not old_work.exists()
    engine.bridge.request_media_server_refresh.assert_called_once()
