"""任务授权、可恢复的沙箱文件和正式工作区提交。"""

from datetime import timedelta
from difflib import unified_diff
from hashlib import sha256
from pathlib import Path
import json

from sqlalchemy import func, select

from app.core.config import settings
from app.models.agent_runtime import FileRevision
from app.models.plugin import SandboxJob, SandboxSession, SandboxWorkspaceFile
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceAgentPolicy
from app.services.plugin_service import PluginError
from app.services.resource_quota_service import quota_lock
from app.services.runtime_lease import aware, utcnow
from app.services.sandbox_policy import SandboxPolicyError, SandboxSessionLimits, SandboxSubmissionLimits, workspace_path
from app.services.workspace_artifact_delivery import binary_fingerprint, publish_private_file, read_utf8_file, store_workspace_artifact
from app.services.workspace_file_provenance import (ensure_current_revision, is_versioned_binary, record_file_revision,
    retain_binary_revision)


class SandboxWorkspace:
    def __init__(self, service):
        self.service, self.db = service, service.db

    def lock(self, user_id, session_id, *, task_id=None, for_tool=False, historical=False, revoked=False, lock=True):
        query = select(SandboxSession).where(SandboxSession.id == session_id, SandboxSession.user_id == user_id)
        row = self.db.scalar((query.with_for_update() if lock else query).execution_options(populate_existing=True))
        if not row or for_tool and (not task_id or row.task_id != task_id):
            raise PluginError("沙箱会话不存在或未授权给当前任务。")
        self.service._project_policy(user_id, row.project_id)
        if (row.revoked_at and not revoked) or (not historical and aware(row.expires_at) <= utcnow()):
            raise PluginError("沙箱任务授权已撤销或到期。")
        return row

    def authorize_inputs(self, row):
        scope = json.loads(row.authorization_json)
        for item in scope["files"]:
            file, _ = self.service._file(row.user_id, row.project_id, item["id"], scope["limits"]["input_bytes"], load=False)
            expected = {key: value for key, value in item.items() if key not in {"path", "revision_id", "workspace_digest"}}
            if file != expected:
                raise PluginError("输入文件版本已变化，请重新授权。")
            if item["revision_id"]:
                latest = self.db.scalar(select(FileRevision.id).where(FileRevision.project_file_id == item["id"])
                    .order_by(FileRevision.revision_number.desc()).limit(1))
                if latest != item["revision_id"]:
                    raise PluginError("输入文件版本已变化，请重新授权。")
        if skill := scope.get("skill"):
            installation, _ = self.service.plugins.require_enabled(row.user_id, skill["key"], row.project_id)
            if installation.release_id != skill["release"]:
                raise PluginError("会话绑定的 Skill 版本已经变化。")
        return scope

    @staticmethod
    def input_snapshots(scope):
        return [{key: item[key] for key in ("id", "name", "bytes", "digest", "revision")}
                for item in scope["files"]]

    def create(self, job, plan, policy):
        cfg = SandboxSessionLimits(**policy["session_limits"]) if "session_limits" in policy else SandboxSessionLimits.configured()
        now = utcnow()
        quota_lock(self.db, "__sandbox_sessions__")
        recent = self.db.scalar(select(func.count()).select_from(SandboxSession).where(
            SandboxSession.user_id == job.user_id, SandboxSession.created_at >= now - timedelta(hours=1)))
        limit = SandboxSubmissionLimits.from_policy(policy).sessions_per_hour
        if recent >= limit:
            raise PluginError(f"每小时最多新建 {limit} 个沙箱会话。")
        active_query = select(func.count()).select_from(SandboxSession).where(SandboxSession.revoked_at.is_(None), SandboxSession.expires_at > now)
        if self.db.scalar(active_query) >= cfg.global_sessions:
            raise PluginError("沙箱会话总容量已满，请稍后重试。")
        active = self.db.scalar(active_query.where(SandboxSession.user_id == job.user_id))
        if active >= cfg.per_user_sessions:
            raise PluginError("活动沙箱会话已达上限，请先撤销闲置会话。")
        scope = {key: plan[key] for key in ("limits", "image", "runtime")}
        scope.update(files=[], skill=None)
        if job.plugin_key != "builtin.python":
            scope["skill"] = {"key": job.plugin_key, "release": job.release_id}
        row = SandboxSession(user_id=job.user_id, project_id=job.project_id, task_id=plan.get("task_id"),
            authorization_json="{}", created_at=now, last_used_at=now, expires_at=now + timedelta(seconds=cfg.lifetime_seconds))
        self.db.add(row)
        self.db.flush()
        files, remaining = {}, plan["limits"]["input_bytes"]
        for index, snapshot in enumerate(plan["files"], 1):
            file = self.db.get(ProjectFile, snapshot["id"], with_for_update=True, populate_existing=True)
            current, data = self.service._file(job.user_id, job.project_id, snapshot["id"], remaining)
            if current != snapshot:
                raise PluginError("授权输入发生变化，请重新预览。")
            revision = ensure_current_revision(db=self.db, project_file=file).id
            if file.parsed_text is not None and file.mime_type in {"text/plain", "text/markdown", "text/csv", "application/json"}:
                data = file.parsed_text.encode("utf-8")
            size, digest = (snapshot["bytes"], snapshot["digest"]) if isinstance(data, Path) else binary_fingerprint(data)
            remaining -= size
            if remaining < 0:
                raise PluginError("工作副本超过输入预算。")
            path = workspace_path(f"{index:02}-{snapshot['name']}")
            scope["files"].append({**snapshot, "path": path, "revision_id": revision, "workspace_digest": digest})
            files[path] = data
        row.authorization_json = json.dumps(scope, ensure_ascii=False)
        self.replace(row, files, plan["limits"]["input_bytes"], advance=False)
        job.session_id = row.id
        return row

    def entries(self, row):
        return {item.path: item for item in self.db.scalars(select(SandboxWorkspaceFile)
            .where(SandboxWorkspaceFile.session_id == row.id).order_by(SandboxWorkspaceFile.path))}

    def file_path(self, row, entry):
        root = Path(settings.upload_dir).resolve()
        path = root / entry.storage_key
        if path.resolve() != path or path.parent != root / "_sandbox_workspace" / row.user_id / row.id:
            raise PluginError("沙箱文件路径无效。")
        if not path.is_file() or binary_fingerprint(path) != (entry.size_bytes, entry.digest):
            raise PluginError("沙箱文件内容校验失败。")
        return path

    def manifest(self, row):
        return {path: item.digest for path, item in self.entries(row).items()}

    def discard(self, row):
        for entry in self.entries(row).values():
            self.db.delete(entry)

    def list_files(self, row):
        self.authorize_inputs(row)
        return list(self.db.scalars(select(SandboxWorkspaceFile.path).where(SandboxWorkspaceFile.session_id == row.id)
            .order_by(SandboxWorkspaceFile.path)))

    def read_file(self, row, path, offset):
        self.authorize_inputs(row)
        entry = self.db.get(SandboxWorkspaceFile, (row.id, workspace_path(path)))
        if entry is None:
            raise PluginError("沙箱工作区文件不存在。")
        value = _text(self.file_path(row, entry).read_bytes())
        if value is None:
            raise PluginError("此接口读取 UTF-8 文件。可通过隔离命令处理二进制文件。")
        page = value[offset:offset + 6000]
        return {"path": path, "content": page, "next_offset": offset + len(page) if offset + len(page) < len(value) else None,
                "version": row.workspace_version}

    def replace(self, row, files, limit, *, advance=True):
        previous = self.entries(row)
        fingerprints = {path: binary_fingerprint(data) if data is not None else (previous[path].size_bytes, previous[path].digest)
                        for path, data in files.items()}
        if len(files) > 256 or sum(size for size, _ in fingerprints.values()) > limit:
            raise PluginError("沙箱工作区超过文件数量或字节限额。")
        for path in files:
            workspace_path(path)
            if any(prefix in files for prefix in _parents(path)):
                raise PluginError("工作区文件与目录路径冲突。")
        changed = False
        for path, candidate in files.items():
            old = previous.pop(path, None)
            size, digest = fingerprints[path]
            if old and old.digest == digest:
                continue
            key = publish_private_file(self.db, settings.upload_dir, ("_sandbox_workspace", row.user_id, row.id), "content.bin", candidate)
            if old is None:
                old = SandboxWorkspaceFile(session_id=row.id, path=path)
                self.db.add(old)
            changed = True
            old.digest, old.storage_key, old.size_bytes = digest, key, size
        for item in previous.values():
            self.db.delete(item)
        if advance and (changed or previous):
            row.workspace_version += 1
        row.last_used_at = utcnow()

    def apply_operation(self, row, payload):
        scope = self.authorize_inputs(row)
        self.require_idle(row)
        path = workspace_path(payload.path)
        files = dict.fromkeys(self.manifest(row))
        if payload.operation == "delete":
            if path not in files:
                raise PluginError("待删除文件不存在。")
            del files[path]
        elif payload.operation == "patch":
            entry = self.db.get(SandboxWorkspaceFile, (row.id, path))
            old = _text(self.file_path(row, entry).read_bytes()) if entry else None
            if old is None or old.count(payload.old_text) != 1:
                raise PluginError("旧文本必须在当前 UTF-8 文件里恰好出现一次。")
            files[path] = old.replace(payload.old_text, payload.content, 1).encode("utf-8")
        else:
            files[path] = payload.content.encode("utf-8")
        self.replace(row, files, scope["limits"]["input_bytes"])
        return {"session_id": row.id, "path": path, "version": row.workspace_version}

    def revoke(self, row):
        if not row.revoked_at:
            row.revoked_at = utcnow()
            self.discard(row)
            self.db.commit()
        return {"session_id": row.id, "status": "revoked"}

    def require_idle(self, row):
        if self.db.scalar(select(SandboxJob.id).where(SandboxJob.session_id == row.id,
            SandboxJob.status.in_(("queued", "running"))).limit(1)):
            raise PluginError("该会话有未完成的命令，请等待任务完成。")

    def changes(self, row, scope, *, diff=False):
        from app.services.sandbox_service import artifact_type

        base = {item["path"]: item for item in scope["files"]}
        entries = self.entries(row)
        for path in sorted(base.keys() | entries.keys()):
            item, entry = base.get(path), entries.get(path)
            if item and entry and entry.digest == item["workspace_digest"]:
                continue
            operation = "create" if item is None else "delete" if entry is None else "modify"
            allowed = item is not None or "/" not in path
            name = item["name"] if item else path
            data = mime = None
            if entry is not None and allowed:
                try:
                    data = self.file_path(row, entry)
                    mime = artifact_type(name, data, replace_original=bool(item))
                except SandboxPolicyError:
                    allowed = False
            change = {"path": path, "operation": operation, "committable": allowed, "bytes": entry.size_bytes if entry else 0}
            if item:
                change["file_id"] = item["id"]
                change["before_sha256"] = item["workspace_digest"]
            if entry is not None:
                change["after_sha256"] = entry.digest
            if diff and allowed and (operation == "delete" or not is_versioned_binary(name)):
                baseline = self.db.get(FileRevision, item["revision_id"]) if item else None
                before = baseline.parsed_text if baseline else ""
                if data and data.stat().st_size > 100_000:
                    with data.open("rb") as source:
                        first = source.read(7_200).decode("utf-8", errors="ignore")[:1800]
                        source.seek(-7_200, 2)
                        last = source.read(7_200).decode("utf-8", errors="ignore")[-1800:]
                    updated = f"{first}\n…\n{last}"
                    change["diff"] = "文件较长，差异仅显示首尾内容。\n" + _excerpt_diff(before, updated, path)
                else:
                    updated = read_utf8_file(data) if data else ""
                    change["diff"] = "".join(unified_diff(before.splitlines(keepends=True), updated.splitlines(keepends=True),
                        fromfile=f"a/{path}", tofile=f"b/{path}"))[:8000] if len(before) <= 100_000 else (
                        "文件较长，差异仅显示首尾内容。\n" + _excerpt_diff(before, updated, path))
            yield change, data, mime

    def preview(self, row):
        if row.revoked_at:
            raise PluginError("沙箱任务授权已撤销。")
        scope = self.authorize_inputs(row)
        return {"session_id": row.id, "version": row.workspace_version, "status": "preview",
                "changes": [change for change, _, _ in self.changes(row, scope, diff=True)]}

    def commit(self, row, version):
        if row.committed_version is not None and row.committed_version == version:
            return {"session_id": row.id, "version": version, "status": "committed", "changes": []}
        if row.revoked_at:
            raise PluginError("沙箱任务授权已撤销。")
        if row.workspace_version != version:
            raise PluginError("Diff 已变化，请重新预览。")
        self.require_idle(row)
        self.db.get(Project, row.project_id, with_for_update=True, populate_existing=True)
        policy = self.db.get(WorkspaceAgentPolicy, row.project_id, with_for_update=True, populate_existing=True)
        if policy and policy.permission_mode == "read_only":
            raise PluginError("当前工作区禁止文件写入。")
        scope = json.loads(row.authorization_json)
        for item in sorted(scope["files"], key=lambda value: value["id"]):
            self.db.get(ProjectFile, item["id"], with_for_update=True, populate_existing=True)
        self.authorize_inputs(row)
        changes = list(self.changes(row, scope))
        if not changes or any(not change["committable"] for change, _, _ in changes):
            raise PluginError("没有可提交的变更，或变更包含不支持覆盖的二进制文件或新文件类型。")
        from app.services.file_parser_service import FileParserService
        from app.models.agent_runtime import AgentRun, AgentRunAuditEvent
        from app.services.tools.credentials import ToolCredentialResolver

        if not ToolCredentialResolver(self.db).is_tool_enabled_for_workspace(project_id=row.project_id,
                tool_key="workspace.files.apply_edit"):
            raise PluginError("当前工作区已禁用正式文件写入。")
        event_run = AgentRun(user_id=row.user_id, project_id=row.project_id, runtime_kind="sandbox_workspace_commit",
            status="succeeded", finished_at=utcnow(), idempotency_key=f"sandbox:{row.id}:{version}")
        self.db.add(event_run)
        self.db.flush()
        baselines = {item["path"]: item for item in scope["files"]}
        audit = []
        for change, data, mime in changes:
            path, operation = change["path"], change["operation"]
            baseline = baselines.get(path)
            if operation == "delete":
                self.db.delete(self.db.get(ProjectFile, change["file_id"]))
                del baselines[path]
                audit.append({"type": "sandbox_file_deleted", "file_id": change["file_id"], "digest": baseline["digest"]})
                continue
            name = baseline["name"] if baseline else path
            binary = is_versioned_binary(name)
            updated = read_utf8_file(data) if not binary else None
            size, digest = change["bytes"], change["after_sha256"]
            if operation == "create":
                file = store_workspace_artifact(self.db, upload_dir=settings.upload_dir,
                    delivery_id=f"sandbox-session:{row.id}:{version}:{path}", user_id=row.user_id, project_id=row.project_id,
                    file_name=name, mime_type=mime, text=updated, data=data)
                base = None
            else:
                file = self.db.get(ProjectFile, change["file_id"])
                base = ensure_current_revision(db=self.db, project_file=file)
                if binary:
                    retain_binary_revision(self.db, file, base, fingerprint=(baseline["bytes"], baseline["digest"]),
                                           upload_dir=settings.upload_dir)
                file.storage_key = publish_private_file(self.db, settings.upload_dir,
                    (row.user_id, "project_documents", row.project_id), name, data)
            if binary and Path(name).suffix.lower() != ".png":
                updated = FileParserService().parse_file(Path(settings.upload_dir).resolve() / file.storage_key)
            file.mime_type, file.file_size = mime, size
            if base is None:
                file.parsed_text = updated
                revision = ensure_current_revision(db=self.db, project_file=file)
                revision.source_run_id = event_run.id
                if binary:
                    revision.binary_digest, revision.binary_storage_key, revision.binary_size = digest, file.storage_key, size
            else:
                revision = record_file_revision(self.db, file, updated, base=base, created_by="sandbox_approved_edit",
                    binary_digest=digest if binary else None, binary_storage_key=file.storage_key if binary else None,
                    binary_size=size if binary else None, source_run_id=event_run.id)
            self.db.flush()
            baselines[path] = {"id": file.id, "name": name, "bytes": size, "digest": digest,
                "path": path, "revision": sha256((updated or "").encode()).hexdigest(),
                "revision_id": revision.id, "workspace_digest": digest}
            audit.append({"type": f"sandbox_file_{operation}", "file_id": file.id, "revision_id": revision.id, "digest": digest})
        self.db.add(AgentRunAuditEvent(run_id=event_run.id, state_version=event_run.state_version, step_sequence=0,
            details_json=json.dumps(audit)))
        scope["files"] = list(baselines.values())
        row.authorization_json = json.dumps(scope, ensure_ascii=False)
        row.committed_version = version
        row.last_used_at = utcnow()
        self.db.commit()
        return {"session_id": row.id, "version": version, "status": "committed", "changes": []}

def _parents(path):
    parts = path.split("/")
    return ["/".join(parts[:index]) for index in range(1, len(parts))]


def _text(data):
    if data is None or b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeError:
        return None


def _excerpt_diff(before, after, path):
    return "".join(unified_diff((before[:1800] + "\n…\n" + before[-1800:]).splitlines(keepends=True),
        (after[:1800] + "\n…\n" + after[-1800:]).splitlines(keepends=True), fromfile=f"a/{path}", tofile=f"b/{path}"))[:8000]
