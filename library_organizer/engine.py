import asyncio
import errno
import hashlib
import json
import logging
import os
import secrets
import time
from pathlib import Path

from .audit import Audit, traced
from .collections import update_collections
from .identity import from_ab
from .legacy import discover, removed_native
from .models import Mapping
from .notifications import Notifications
from .planner import (
    build,
    conflicting_claims,
    contained,
    destination,
    exists_checked,
    fingerprint,
    within_media_roots,
)
from .transfer import publish, rename_noreplace


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


class Engine:
    def __init__(self, store, bridge, options, audit=None):
        self.audit = audit or Audit()
        self.notifications = Notifications(store, bridge, self.audit)
        self.store, self.bridge, self.options = store, bridge, options
        self.lock = asyncio.Lock()
        self.replay_lock = asyncio.Lock()
        self._progress = self.store.get("progress")
        if self._progress and self._progress["state"] == "running":
            self._progress = {**self._progress, "state": "interrupted", "current": ""}

    def progress(self, rule_id=None):
        value = self._progress
        if value and (rule_id is None or value["rule_id"] in (None, rule_id)):
            return {**value, "counts": dict(value["counts"])}
        return None

    def run_items(self, items, rule_id):
        # Keep WAL open across per-file connections without holding a transaction.
        # Otherwise closing the last connection checkpoints/recreates it each time.
        # Every ownership intent still commits durably before filesystem publication.
        with self.store.db() as reader:
            reader.execute("SELECT key FROM kv LIMIT 1").fetchall()
            return self._run_items(items, rule_id)

    def _run_items(self, items, rule_id):
        self._progress = {
            "state": "running",
            "rule_id": rule_id,
            "total": len(items),
            "completed": 0,
            "current": "",
            "counts": {},
            "started_at": time.time(),
        }
        self.store.set("progress", self._progress)
        results = []
        try:
            for item in items:
                self._progress = {**self._progress, "current": item["name"]}
                mutating = item.get("target") and item.get("operation") not in {
                    "unchanged",
                    "skipped",
                }
                self.audit.emit(
                    "file.start",
                    level=logging.INFO if mutating else logging.DEBUG,
                    key=item["key"],
                    rule_id=item.get("rule_id"),
                    source=item["source"],
                    target=item.get("target"),
                    operation=item.get("operation"),
                )
                result = self.link(item)
                self.audit.emit(
                    "file.finish",
                    level=logging.WARNING
                    if result["state"] == "failed"
                    else logging.INFO
                    if mutating or result.get("changed")
                    else logging.DEBUG,
                    source=item["source"],
                    target=item.get("target"),
                    **result,
                )
                results.append(result)
                counts = dict(self._progress["counts"])
                kind = (
                    "reused"
                    if result.get("action") == "relocated"
                    else result.get("method")
                    if result["state"] == "linked"
                    else result["state"]
                )
                counts[kind] = counts.get(kind, 0) + 1
                self._progress = {**self._progress, "completed": len(results), "counts": counts}
            self._progress = {
                **self._progress,
                "state": "completed",
                "current": "",
                "finished_at": time.time(),
            }
            return results
        except BaseException:
            self._progress = {**self._progress, "state": "interrupted"}
            raise
        finally:
            self.store.set("progress", self._progress)

    def maintenance(self):
        return self.store

    def settings_digest(self):
        return digest({"layout": 9, "options": self.options.model_dump()})

    def ownership(self, item, target):
        return next((r for r in self.store.owned(item["key"]) if r["target"] == str(target)), None)

    def valid_owned(self, item, target, ownership):
        return bool(
            ownership
            and json.loads(ownership["source_fingerprint"]) == item["fingerprint"]
            and json.loads(ownership["fingerprint"]) == fingerprint(target)
        )

    def output_target(self, path):
        target = destination(self.options, path)
        for root, label in (
            (self.options.movie_root, "独立电影库"),
            (self.options.music_root, "音乐库"),
        ):
            if root and Path(root).resolve() in target.parents and not Path(root).is_dir():
                raise ValueError(f"{label}根目录不存在或尚未挂载，已保留原文件")
        return target

    async def resolve(self, task, raw):
        if raw and raw.get("tmdb_id"):
            mapping = Mapping.model_validate(raw)
            return mapping, await self.bridge.metadata(mapping)
        return from_ab(task, raw)

    async def preview(self, rule_id=None, bound_only=False, automatic=False):
        async with self.lock:
            tasks = await self.bridge.scan(
                rule_id=rule_id, bound_only=bound_only, associated_only=automatic
            )
            if rule_id is not None:
                tasks = [t for t in tasks if t.get("rule_id") == rule_id]
            self.notifications.observe(tasks, full=rule_id is None and not bound_only)
            items = []
            mappings = {}
            for task in tasks:
                raw = self.store.binding(task)
                mappings[task["key"]] = raw
                try:
                    mapping, metadata = await self.resolve(task, raw)
                    entries = await asyncio.to_thread(build, task, mapping, metadata, self.options)
                except (ValueError, OSError) as error:
                    entries = [
                        {
                            "key": task["key"] + ":" + str(f["index"]),
                            "task": task["key"],
                            "source": f["source"],
                            "name": f["name"],
                            "target": None,
                            "fingerprint": f.get("fingerprint"),
                            "kind": "unknown",
                            "reason": str(error),
                            "retryable": bool(raw and raw.get("tmdb_id")),
                        }
                        for f in task["files"]
                    ]
                for entry in entries:
                    entry["rule_id"] = task.get("rule_id")
                    entry["restore_missing"] = not automatic
                items.extend(entries)
            # Cross-task target collisions are never decided by iteration order.
            by_target = {}
            for item in items:
                if item["target"]:
                    by_target.setdefault(item["target"], []).append(item)
            for group in by_target.values():
                for i in conflicting_claims(group):
                    i["target"] = None
                    i["reason"] = "不同任务目标重名；请开启版本后缀或修改映射"
            layout = (
                await self.bridge.legacy_layout() if hasattr(self.bridge, "legacy_layout") else {}
            )
            await asyncio.to_thread(self.describe_items, items, layout)
            reused = {}
            for item in items:
                if item.get("target") and item.get("adopt"):
                    reused.setdefault(item["adopt"]["path"], []).append(item)
            for group in reused.values():
                for item in conflicting_claims(group):
                    item.update(
                        target=None,
                        operation="held",
                        reason="多个任务指向同一已有文件，需确认归属",
                        explanation="多个任务指向同一已有文件，需确认归属",
                    )
            blocked = {i["key"] for i in items if not i["target"]}
            for i in items:
                if i.get("video_key") in blocked:
                    i["target"] = None
                    i["reason"] = "对应视频有冲突，暂不挂载字幕或音轨"
                    i["operation"] = "held"
                    i["explanation"] = i["reason"]
            payload = {
                "items": items,
                "rule_id": rule_id,
                "bound_only": bound_only,
                "automatic": automatic,
                "tasks_digest": digest(tasks),
                "settings_digest": self.settings_digest(),
                "mappings": mappings,
            }
            token = secrets.token_urlsafe(24)
            self.store.plan(token, payload)
            counts = {}
            for i in items:
                counts[i["operation"]] = counts.get(i["operation"], 0) + 1
            self.audit.emit(
                "organize.preview",
                level=logging.DEBUG if automatic else logging.INFO,
                rule_id=rule_id,
                automatic=automatic,
                tasks=len(tasks),
                files=len(items),
                counts=counts,
                reads=["downloads", "source/target metadata", "legacy outputs"],
                writes=["plugin cache/preview/progress"],
            )
            return {
                "token": token,
                "items": items,
                "counts": counts,
                "linkable": sum(bool(i["target"]) for i in items),
                "held": sum(not i["target"] for i in items),
            }

    def describe_items(self, items, layout):
        self._progress = {
            "state": "running",
            "phase": "preview",
            "rule_id": None,
            "total": len(items),
            "completed": 0,
            "current": "",
            "counts": {},
        }
        try:
            for index, i in enumerate(items):
                self._progress = {**self._progress, "current": i["name"], "completed": index}
                i["old_targets"] = [
                    r["target"] for r in self.store.owned(i["key"]) if r["target"] != i["target"]
                ]
                i["planned_target"] = i["target"]
                i["operation"], i["explanation"] = "held", i.get("reason", "")
                i["existing_paths"] = []
                if i["target"]:
                    try:
                        target = self.output_target(i["target"])
                        ownership = self.ownership(i, target)
                        verified = []
                        removed_owned = False
                        inaccessible_old_target = False
                        for old in i["old_targets"]:
                            try:
                                path = destination(self.options, old)
                            except ValueError:
                                inaccessible_old_target = True
                                continue
                            if not exists_checked(path):
                                if self.store.completed({**i, "target": old}):
                                    removed_owned = True
                            elif self.valid_owned(i, path, self.ownership(i, path)):
                                verified.append(str(path))
                        i["existing_paths"] = verified
                        if exists_checked(target) and self.valid_owned(i, target, ownership):
                            i.update(
                                operation="unchanged",
                                explanation="目标已核验，不重新复制",
                                existing_paths=[str(target), *verified],
                            )
                        elif (
                            not exists_checked(target)
                            and not i.get("restore_missing", True)
                            and not verified
                            and (removed_owned or (ownership and self.store.completed(i)))
                        ):
                            i.update(
                                operation="skipped", explanation="已整理目标被移除，自动扫描不重建"
                            )
                        elif not exists_checked(target) and verified:
                            explanation = "复用本插件已有副本，核验新路径后清理旧路径"
                            if self.options.movie_root:
                                movie_root = Path(self.options.movie_root).resolve()
                                if movie_root in target.parents and any(
                                    not Path(old).is_relative_to(movie_root) for old in verified
                                ):
                                    explanation = "优先移动已有副本，跨挂载可能需要复制；新目标核验后清理旧路径"
                            i.update(
                                operation="reuse",
                                explanation=explanation,
                            )
                        elif (
                            self.options.music_root
                            and Path(self.options.music_root).resolve() in target.parents
                            and any(
                                not Path(old).is_relative_to(
                                    Path(self.options.music_root).resolve()
                                )
                                and not any(
                                    Path(old).is_relative_to(Path(root).resolve())
                                    for root in self.options.video_roots
                                )
                                for old in i["old_targets"]
                            )
                        ):
                            raise ValueError(
                                "音乐目录已变更；请先在全局设置的“音乐目录已在外部移动”中核验并更新路径记录，不会重新复制"
                            )
                        elif not i.get("replay_source"):
                            candidates = discover(i, self.options, layout, self.store)
                            i["existing_paths"] = [r["path"] for r in candidates]
                            if len(candidates) > 1:
                                raise ValueError(
                                    "找到多个相同内容的已有文件，需确认保留路径；不会自动新建或删除"
                                )
                            if candidates:
                                candidate = candidates[0]
                                i["adopt"] = candidate
                                i.update(
                                    operation="adopt"
                                    if candidate["path"] != str(target)
                                    else "adopt_existing",
                                    explanation=candidate["proof"]
                                    + (
                                        "；复用并改名，不重新复制"
                                        if candidate["path"] != str(target)
                                        else "；接管现有文件，不重新复制"
                                    ),
                                )
                            elif exists_checked(target):
                                raise ValueError("目标已存在且未能确认是同一源文件")
                            elif (
                                inaccessible_old_target
                                and i.get("work_type") == "movie"
                                and Path(i["target"]).is_relative_to(i["work_root"])
                            ):
                                raise ValueError(
                                    "原电影路径不在当前可核验范围，已保留旧文件，不重复创建"
                                )
                            elif not i.get("restore_missing", True) and removed_native(
                                i, self.options, layout
                            ):
                                i.update(
                                    operation="skipped",
                                    explanation="AB 曾整理的文件已移除，自动整理不重建；可手动预览补链",
                                )
                            else:
                                i.update(
                                    operation="create",
                                    explanation="未找到可复用文件；尝试硬链 → Reflink → 复制，普通复制会新增空间占用",
                                )
                        else:
                            i.update(operation="create", explanation="从已验证的归档副本建立目标")
                    except (ValueError, OSError) as e:
                        i["reason"] = str(e)
                        i["target"] = None
                        i.update(operation="held", explanation=str(e))
        finally:
            self._progress = {
                **self._progress,
                "state": "completed",
                "completed": len(items),
                "current": "",
            }

    def link(self, item):
        if not item["target"]:
            # Keep prior ownership when a changed mapping is ambiguous or blocked.
            return {"key": item["key"], "state": "held", "detail": item["reason"]}
        library_changed = False
        try:
            src = contained(self.options.source_root, item["source"])
            expected = item["fingerprint"]
            if item.get("replay_source"):
                src = destination(self.options, item["replay_source"])
                expected = item["replay_fingerprint"]
                if not self.valid_owned(item, src, self.ownership(item, src)):
                    raise ValueError("归档副本所有权或内容已变化，请重新预览")
            dst = self.output_target(item["target"])
            if fingerprint(src) != expected:
                raise ValueError("源文件已变化，请重新预览")
            if item.get("operation") == "skipped":
                return {
                    "key": item["key"],
                    "state": "skipped",
                    "changed": False,
                    "detail": item["explanation"],
                }
            if item.get("operation") == "unchanged" and (
                not exists_checked(dst)
                or not self.valid_owned(item, dst, self.ownership(item, dst))
            ):
                raise ValueError("预览中的已有目标已变化，请重新预览")
            if item.get("operation") == "reuse" and not any(
                exists_checked(old)
                and self.valid_owned(
                    item, destination(self.options, old), self.ownership(item, old)
                )
                for old in item.get("existing_paths", [])
            ):
                raise ValueError("预览中的可复用副本已变化，未重新复制；请重新预览")
            if item.get("adopt"):
                candidate = item["adopt"]
                old = destination(self.options, candidate["path"])
                if fingerprint(old) != candidate["fingerprint"]:
                    raise ValueError("预览中的已有文件已变化，请重新预览")
                if any(
                    r["key"] != item["key"] for r in self.store.owned() if r["target"] == str(old)
                ):
                    raise ValueError("已有文件已归属其他任务，请重新预览")
                self.store.claim(
                    {**item, "target": str(old)}, candidate["fingerprint"], candidate["method"]
                )
                if old != dst:
                    item = {**item, "old_targets": [str(old), *item.get("old_targets", [])]}
            archive_changed = (
                self.ensure_archive(item["archive_root"]) if item.get("archive_root") else False
            )
            ownership = self.ownership(item, dst)
            if (
                not exists_checked(dst)
                and ownership
                and json.loads(ownership["source_fingerprint"]) == item["fingerprint"]
                and self.store.completed(item)
                and not item.get("restore_missing", True)
            ):
                return {
                    "key": item["key"],
                    "state": "skipped",
                    "changed": False,
                    "detail": "已整理的目标被移除，自动扫描不重建；可手动预览补链",
                }
            method = ownership["method"] if ownership else None
            action = "unchanged" if exists_checked(dst) else "created"
            if exists_checked(dst):
                if not self.valid_owned(item, dst, ownership):
                    if fingerprint(dst) != item["fingerprint"]:
                        raise ValueError("目标已存在，未覆盖")
                    return {
                        "key": item["key"],
                        "state": "exists",
                        "method": "hardlink",
                        "changed": archive_changed,
                        "detail": "已有同源硬链，未接管其所有权",
                    }
            else:
                dst = self.output_target(dst)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst = destination(self.options, dst)
                # A naming/mapping edit can reuse our verified existing replica
                # on the library filesystem, instead of copying the video again.
                for old in item.get("old_targets", []):
                    try:
                        old_path = destination(self.options, old)
                    except ValueError:
                        continue
                    prior = self.ownership(item, old_path)
                    if exists_checked(old_path) and self.valid_owned(item, old_path, prior):
                        method = prior["method"]
                        prior_fingerprint = json.loads(prior["fingerprint"])
                        try:
                            self.store.claim(item, prior_fingerprint, method)
                            self.audit.emit(
                                "file.move.start", source=str(old_path), target=str(dst)
                            )
                            rename_noreplace(old_path, dst)
                            library_changed = "_resources" not in old_path.parts
                        except OSError as error:
                            if item.get("adopt"):
                                raise ValueError(
                                    "已有文件无法在媒体库内改名，已保留原文件，未重新复制"
                                ) from error
                            if error.errno not in {errno.EXDEV, errno.EOPNOTSUPP, errno.ENOSYS}:
                                raise
                            method = publish(
                                old_path,
                                dst,
                                prior_fingerprint,
                                lambda fp, mode: self.store.claim(item, fp, mode),
                            )
                        action = "relocated"
                        break
                else:
                    self.audit.emit("file.publish.start", source=str(src), target=str(dst))
                    method = publish(
                        src,
                        dst,
                        expected,
                        lambda fp, mode: self.store.claim(item, fp, mode),
                    )
                if not self.valid_owned(item, dst, self.ownership(item, dst)):
                    raise ValueError("目标文件校验失败")
                library_changed |= not item.get("archive_root")
            detail = ""
            obsolete = []
            cleaned_directories = []
            # Only remove links explicitly owned by this plugin, after new link verified.
            for old in item.get("old_targets", []):
                ownership = next(
                    (r for r in self.store.owned(item["key"]) if r["target"] == old), None
                )
                if not ownership:
                    continue
                try:
                    old_path = destination(self.options, old)
                except ValueError:
                    detail = "旧目录已不在配置范围，已保留"
                    continue
                if exists_checked(old_path):
                    if fingerprint(old_path) != json.loads(ownership["fingerprint"]):
                        detail = "旧路径已改变，已保留"
                        continue
                    self.audit.emit("file.remove.start", target=str(old_path))
                    old_path.unlink()
                    library_changed |= "_resources" not in old_path.parts
                    self.audit.emit("file.remove.finish", target=str(old_path))
                old_work = next(
                    (
                        previous["work_root"]
                        for previous in self.store.get("last_items", [])
                        if previous["key"] == item["key"] and previous.get("target") == old
                    ),
                    None,
                )
                cleaned_directories.extend(
                    self.prune_empty_directories(old_path.parent, tree_root=old_work)
                )
                obsolete.append(old)
            library_changed |= any("_resources" not in Path(p).parts for p in cleaned_directories)
            label = {
                "hardlink": "硬链",
                "reflink": "Reflink",
                "copy": "普通复制",
                "existing": "已有文件，存储方式未知",
            }[method]
            if action == "relocated":
                label = "复用原副本（" + label + "）"
            cleanup = f"清理空目录 {len(cleaned_directories)} 个" if cleaned_directories else ""
            detail = "；".join(filter(None, (label, detail, item.get("notice"), cleanup)))
            self.store.record(item, "linked", detail, obsolete=obsolete)
            return {
                "key": item["key"],
                "state": "exists" if action == "unchanged" and not obsolete else "linked",
                "method": method,
                "action": action,
                "changed": action != "unchanged" or bool(obsolete) or archive_changed,
                "library_changed": library_changed,
                "detail": detail,
                "cleaned_directories": cleaned_directories,
            }
        except (OSError, ValueError) as e:
            # Preserve any existing ownership record; failed plans can be retried safely.
            return {
                "key": item["key"],
                "state": "failed",
                "detail": str(e),
                "library_changed": library_changed,
            }

    def prune_empty_directories(self, directory, *, tree_root=None):
        """Recursively clean only the old work, then rmdir its empty ancestors."""
        directory = Path(directory).absolute()
        tree_root = Path(tree_root).absolute() if tree_root else None
        roots = [Path(r).resolve() for r in self.options.media_roots]
        roots.sort(key=lambda r: len(r.parts), reverse=True)
        root = next((r for r in roots if r in directory.parents), None)
        if root is None:
            return []
        source = Path(self.options.source_root).resolve()
        protected = [source, *roots]
        protected.extend(
            (Path(self.options.library_root) / name).resolve()
            for name in (self.options.tv_subdirectory, self.options.movie_subdirectory)
            if name
        )
        if self.options.collections_root:
            protected.append(Path(self.options.collections_root).resolve())
        removed = []
        while root in directory.parents:
            try:
                directories, markers = [directory], []
                for candidate in directories:
                    candidate = contained(root, candidate)
                    if (
                        source == candidate
                        or source in candidate.parents
                        or any(candidate == p or candidate in p.parents for p in protected)
                    ):
                        return removed
                    if tree_root is None or not directory.is_relative_to(tree_root):
                        continue
                    for child in candidate.iterdir():
                        child = contained(root, child)
                        if child.is_dir():
                            directories.append(child)
                        elif (
                            child.name == ".ignore"
                            and child.is_file()
                            and child.stat().st_size == 0
                        ):
                            markers.append(child)
                        else:
                            return removed
                # Check the whole tree before removing any exclusion markers.
                for marker in markers:
                    contained(root, marker).unlink()
                    self.audit.emit("archive.exclude.removed", target=str(marker))
                for empty in reversed(directories):
                    contained(root, empty).rmdir()
                    removed.append(str(empty))
                    self.audit.emit("directory.removed", target=str(empty))
            except OSError, ValueError:
                break
            directory = directory.parent
        return removed

    def ensure_archive(self, root):
        root = within_media_roots(self.options.video_roots, root)
        if root.name != "_resources":
            raise ValueError("归档目录无效")
        root.mkdir(parents=True, exist_ok=True)
        marker = within_media_roots(self.options.video_roots, root / ".ignore")
        try:
            with marker.open("xb") as handle:
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError:
            if not marker.is_file() or marker.stat().st_size:
                raise ValueError("归档目录已有非空 .ignore，未覆盖；请确认排除规则")
            return False
        self.audit.emit("archive.exclude.created", target=str(marker))
        return True

    @traced("organize.apply")
    async def apply(self, token, rule_id=None, enable_automatic=False):
        async with self.replay_lock, self.lock:
            if not self.store.get("active", False):
                raise ValueError("请先启用媒体库接管")
            health = self.bridge.health()
            if health["native_rename"] or health["native_hardlink"]:
                raise ValueError("原生整理或硬链仍启用，已停止以避免并发修改")
            plan = self.store.take_plan(token)
            if plan.get("kind"):
                raise ValueError("预览类型不匹配，请重新预览整理计划")
            if plan.get("rule_id") != rule_id:
                raise ValueError("预览不属于当前番剧，请重新预览")
            if enable_automatic and (not plan.get("automatic") or rule_id is not None):
                raise ValueError("开启自动整理需要完整的自动整理预览")
            tasks = await self.bridge.scan(
                rule_id=rule_id,
                bound_only=plan.get("bound_only", False),
                associated_only=plan.get("automatic", False),
            )
            if rule_id is not None:
                tasks = [t for t in tasks if t.get("rule_id") == rule_id]
            if (
                plan["tasks_digest"] != digest(tasks)
                or plan["settings_digest"] != self.settings_digest()
            ):
                raise ValueError("文件或配置已变化，请重新预览")
            for task in tasks:
                if plan["mappings"].get(task["key"]) != self.store.binding(task):
                    raise ValueError("整理映射已变化，请重新预览")
            # Keep the lock through file writes and event publication if the caller disconnects.
            worker = asyncio.create_task(self._apply_plan(plan, tasks, rule_id, enable_automatic))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                await worker
                raise

    async def _apply_plan(self, plan, tasks, rule_id, enable_automatic):
        backup = str(self.store.backup())
        results = await asyncio.to_thread(self.run_items, plan["items"], rule_id)
        for item, result in zip(plan["items"], results, strict=True):
            result.update(name=item["name"], source=item["source"], target=item["target"])
        self.store.set("last_results", results)
        published = [
            item
            for item, result in zip(plan["items"], results, strict=True)
            if result["state"] in {"linked", "exists"}
        ]
        processed = {i["key"] for i in published}
        retained = [i for i in self.store.get("last_items", []) if i["key"] not in processed]
        self.store.set("last_items", retained + published)
        for rid in {t.get("rule_id") for t in tasks}:
            if rid is None:
                continue
            keys = {i["key"] for i in plan["items"] if i.get("rule_id") == rid}
            previous = [
                r for r in self.store.get(f"last_results:rule:{rid}", []) if r["key"] not in keys
            ]
            self.store.set(
                f"last_results:rule:{rid}", previous + [r for r in results if r["key"] in keys]
            )
        collections = await asyncio.to_thread(
            update_collections, self.store, self.options, plan["items"], results
        )
        self.store.set("collection_results", collections)
        self.log_collections(collections)
        self.request_refresh(results, collections)
        await self.notifications.flush()
        self.audit.emit(
            "organize.summary",
            rule_id=rule_id,
            files=len(results),
            changed=sum(bool(r.get("changed")) for r in results),
            failed=sum(r["state"] == "failed" for r in results),
            counts=self._progress["counts"],
        )
        if enable_automatic:
            if any(r["state"] == "failed" for r in results + collections):
                self.store.set("automatic", False)
            else:
                self.store.set("automatic", True)
                self.store.set("retry_at", 0)
                self.store.set("automatic_signature", None)
        return {
            "results": results,
            "backup": backup,
            "collections": collections,
            "automatic": self.store.get("automatic", False),
        }

    def request_refresh(self, files, collections):
        changed_files = sum(bool(result.get("library_changed")) for result in files)
        changed_collections = sum(result["state"] == "written" for result in collections)
        if (changed_files or changed_collections) and hasattr(
            self.bridge, "request_media_server_refresh"
        ):
            self.bridge.request_media_server_refresh()
            self.audit.emit(
                "media-server-refresh.requested",
                files=changed_files,
                collections=changed_collections,
            )

    def log_collections(self, results):
        for result in results:
            self.audit.emit(
                "collection.finish",
                level=logging.DEBUG
                if result["state"] == "exists"
                else logging.WARNING
                if result["state"] in {"failed", "held"}
                else logging.INFO,
                **result,
            )

    @traced("collection.refresh")
    async def refresh_collections(self):
        """Rebuild associations from successful history without reprocessing media."""
        async with self.replay_lock, self.lock:
            backup = str(self.store.backup())
            results = await asyncio.to_thread(update_collections, self.store, self.options, [], [])
            self.store.set("collection_results", results)
            self.log_collections(results)
            self.request_refresh([], results)
            return {"collections": results, "backup": backup}

    @traced("music.relocation")
    async def music_relocation(self, old_root=None, token=None):
        from . import relocation

        async with self.replay_lock, self.lock:
            if not self.store.get("active", False) or self.store.get("automatic", False):
                raise ValueError("请先接管整理并关闭自动整理，再更新已移动目录的记录")
            if any(self.bridge.health().values()):
                raise ValueError("请先关闭原生重命名与硬链")
            self._progress = {
                "state": "running",
                "phase": "preview",
                "rule_id": None,
                "total": 0,
                "completed": 0,
                "current": "",
                "counts": {},
            }
            self.store.set("progress", self._progress)

            def report(completed, total, current):
                self._progress = {
                    **self._progress,
                    "completed": completed,
                    "total": total,
                    "current": current,
                }

            operation = relocation.apply if token else relocation.preview
            worker = asyncio.create_task(
                asyncio.to_thread(operation, self.store, self.options, token or old_root, report)
            )
            try:
                try:
                    result = await asyncio.shield(worker)
                except asyncio.CancelledError:
                    result = await worker
                    if token:
                        self.request_refresh([], result["collections"])
                    raise
                if token:
                    self.request_refresh([], result["collections"])
                self._progress = {**self._progress, "state": "completed", "current": ""}
                return result
            except BaseException:
                self._progress = {**self._progress, "state": "interrupted", "current": ""}
                raise
            finally:
                self.store.set("progress", self._progress)

    @traced("maintenance.organize", quiet=True)
    async def tick(self):
        # A committed notice survives cancellation/restart and retries even
        # if automatic organization has since been turned off.
        await self.notifications.flush()
        if not self.store.get("active", False) or not self.store.get("automatic", False):
            self.audit.periodic("maintenance.organize", state="disabled")
            return
        # Retry transient failure with bounded backoff; unchanged permanent conflicts stay visible.
        now = __import__("time").time()
        if now < self.store.get("retry_at", 0):
            self.audit.periodic(
                "maintenance.organize", state="backoff", retry_at=self.store.get("retry_at")
            )
            return
        try:
            plan = await self.preview(automatic=True)
            signature = digest({"items": plan["items"], "settings": self.settings_digest()})
            last = self.store.get("automatic_signature")
            if last == signature:
                self.audit.periodic(
                    "maintenance.organize",
                    state="unchanged",
                    files=len(plan["items"]),
                    counts=plan["counts"],
                )
                return
            result = await self.apply(plan["token"])
            failed = any(i.get("retryable") for i in plan["items"]) or any(
                r["state"] == "failed" for r in result["results"] + result["collections"]
            )
            if failed:
                attempts = min(self.store.get("attempts", 0) + 1, 8)
                self.store.set("attempts", attempts)
                self.store.set("retry_at", now + min(3600, 30 * 2**attempts))
            else:
                self.store.set("attempts", 0)
                self.store.set("automatic_signature", signature)
            self.store.set("error", None)
            self.audit.periodic(
                "maintenance.organize",
                state="retry" if failed else "completed",
                files=len(plan["items"]),
                retry_at=self.store.get("retry_at", 0),
            )
        except Exception as e:
            self.store.set("error", str(e))
            self.store.set("retry_at", now + 300)
            self.audit.emit(
                "maintenance.organize.failed",
                level=logging.WARNING,
                error=type(e).__name__,
                detail=str(e),
                retry_at=now + 300,
            )
