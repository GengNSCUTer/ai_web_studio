"""授权、版本固定和产物交付。Web 不接触容器控制接口。"""

from base64 import b64decode
from datetime import timedelta
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from sqlalchemy import func, select

from app.core.config import settings
from app.models.plugin import SandboxJob, SandboxWorkerState
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceAgentPolicy
from app.models.user import User
from app.services.chat_agent_wait import wake_chat_agent
from app.services.file_parser_service import owned_upload_path
from app.services.plugin_service import PluginError, PluginService
from app.services.runtime_lease import aware, utcnow
from app.services.sandbox_policy import MIME_TYPES, SandboxPolicyError, artifact_name, validate_code
from app.services.workspace_artifact_delivery import private_export_path

BACKEND = "opensandbox"
TERMINAL = {"succeeded", "failed", "cancelled"}


def sandbox_availability(db):
    state = db.scalar(select(SandboxWorkerState).where(
        SandboxWorkerState.heartbeat_at >= utcnow() - timedelta(seconds=30), SandboxWorkerState.status == "ready",
        SandboxWorkerState.detail == BACKEND, SandboxWorkerState.runtime_policy_json.is_not(None))
        .order_by(SandboxWorkerState.heartbeat_at.desc()).limit(1))
    policy = json.loads(state.runtime_policy_json) if state else {}
    return {"available": bool(policy), "backend": BACKEND, "python_available": bool(policy),
            "policy": policy, "reason": None if policy else "OpenSandbox Worker 未就绪。"}



def artifact_type(name, data):
    suffix = Path(artifact_name(name)).suffix.lower()
    if suffix in {".docx", ".pptx", ".xlsx"}:
        expected = {".docx": "word/document.xml", ".pptx": "ppt/presentation.xml", ".xlsx": "xl/workbook.xml"}[suffix]
        try:
            with ZipFile(BytesIO(data)) as archive:
                files = archive.infolist()
                if (len(files) > 10_000 or sum(item.file_size for item in files) > 128 * 1024 * 1024
                        or not {expected, "[Content_Types].xml"}.issubset(archive.namelist())
                        or any("vbaproject" in item.filename.lower() for item in files)):
                    raise SandboxPolicyError("Office 产物结构或大小不符合要求。")
        except BadZipFile as exc:
            raise SandboxPolicyError("Office 产物格式无效。") from exc
    elif suffix == ".pdf":
        if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
            raise SandboxPolicyError("PDF 产物格式无效。")
    elif suffix == ".png":
        if not data.startswith(b"\x89PNG\r\n\x1a\n") or not data.endswith(b"IEND\xaeB`\x82"):
            raise SandboxPolicyError("PNG 产物格式无效。")
    else:
        try:
            result = data.decode("utf-8")
            if "\x00" in result:
                raise ValueError("NUL")
            if suffix == ".json":
                json.loads(result)
        except (UnicodeError, ValueError) as exc:
            raise SandboxPolicyError("文本产物格式无效。") from exc
    return MIME_TYPES[suffix]


class SandboxService:
    def __init__(self, db):
        self.db = db
        self.plugins = PluginService(db)

    def _file(self, user_id, project_id, file_id, limit):
        from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider

        row = self.db.get(ProjectFile, file_id, populate_existing=True)
        if not row or (row.user_id, row.project_id) != (user_id, project_id):
            raise PluginError("授权文件不属于当前工作区或已被移除。")
        if WorkspaceFileToolProvider.is_sensitive_file_name(row.file_name):
            raise PluginError("敏感文件不能交给沙箱执行。")
        root = Path(settings.upload_dir).resolve()
        path = owned_upload_path(user_id, root / row.storage_key)
        if not path:
            candidate = root / row.storage_key
            if (candidate.resolve() != candidate or candidate.parent != root / user_id / "project_documents" / project_id
                    or not candidate.is_file()):
                raise PluginError("授权文件原件不可用。")
            path = candidate
        if limit < 0:
            raise PluginError("输入文件超过沙箱预算。")
        with path.open("rb") as source:
            data = source.read(limit + 1)
        if len(data) > limit:
            raise PluginError("输入文件超过沙箱预算。")
        return {"id": row.id, "name": artifact_name(row.file_name), "bytes": len(data), "digest": sha256(data).hexdigest(),
                "revision": sha256((row.parsed_text or "").encode("utf-8")).hexdigest()}, data

    def _project_policy(self, user_id, project_id):
        self.plugins.check_project(user_id, project_id)
        policy = self.db.get(WorkspaceAgentPolicy, project_id, populate_existing=True)
        if policy and policy.permission_mode == "read_only":
            raise PluginError("当前工作区只读，不能授权隔离代码执行。")

    def _script(self, user_id, project_id, plugin_key, script_path):
        installation, manifest = self.plugins.require_enabled(user_id, plugin_key, project_id)
        publication = self.plugins.publication(user_id, manifest)
        files = json.loads(publication.manifest_json).get("bundle", {}) if publication else {}
        code = files.get(script_path) if script_path.startswith("scripts/") and script_path.endswith(".py") else None
        if not code:
            raise PluginError("找不到当前已审核、已启用版本中的 Python 脚本。")
        return installation.release_id, validate_code(code), files

    def preview_code(self, user_id, payload):
        from app.services.tools.business_receipt import link_business_receipt, lock_business_receipt
        receipt = lock_business_receipt(self.db, "sandbox.python.execute")
        self.db.scalar(select(User).where(User.id == user_id).with_for_update())
        self._project_policy(user_id, payload.project_id)
        runtime = sandbox_availability(self.db)
        if not runtime["available"]:
            raise PluginError(runtime["reason"])
        count = self.db.scalar(select(func.count()).select_from(SandboxJob).where(
            SandboxJob.user_id == user_id, SandboxJob.created_at >= utcnow() - timedelta(hours=1)))
        if count >= 20:
            raise PluginError("每小时最多创建 20 个执行预览。")
        bundle = {}
        if payload.skill_key:
            release, code, bundle = self._script(user_id, payload.project_id, payload.skill_key, payload.script_path)
        else:
            release, code = "builtin", validate_code(payload.code)
        policy = runtime["policy"]
        limits = policy["limits"]
        files, remaining = [], limits["input_bytes"]
        for value in bundle.values():
            remaining -= len(value.encode("utf-8")) if isinstance(value, str) else len(b64decode(value["base64"], validate=True))
        if remaining < 0:
            raise PluginError("Skill 包超过沙箱输入预算。")
        for file_id in dict.fromkeys(payload.file_ids):
            item, _ = self._file(user_id, payload.project_id, file_id, remaining)
            files.append(item)
            remaining -= item["bytes"]
        plan = {"code": code, "files": files, "limits": limits, "image": policy["image"]}
        row = SandboxJob(user_id=user_id, project_id=payload.project_id, plugin_key=payload.skill_key or "builtin.python",
            release_id=release, script_key=payload.script_path or "python", plan_json=json.dumps(plan, ensure_ascii=False),
            status="awaiting_approval", execution_backend=BACKEND)
        self.db.add(row)
        self.db.flush()
        link_business_receipt(receipt, "sandbox", row.id)
        self.db.commit()
        return self.public(row)

    def authorize(self, row, *, copy_inputs=False):
        self._project_policy(row.user_id, row.project_id)
        if row.execution_backend != BACKEND:
            raise PluginError("该任务来自已退役的沙箱，请重新预览授权。")
        plan = json.loads(row.plan_json)
        bundle = {}
        if row.plugin_key != "builtin.python":
            release, code, bundle = self._script(row.user_id, row.project_id, row.plugin_key, row.script_key)
            if release != row.release_id or code != plan["code"]:
                raise PluginError("Skill 版本已变化，请重新预览授权。")
        copies, remaining = [], plan["limits"]["input_bytes"]
        for i, snapshot in enumerate(plan["files"], 1):
            current, data = self._file(row.user_id, row.project_id, snapshot["id"], remaining)
            if snapshot != current:
                raise PluginError("授权文件内容或版本已变化，请重新预览。")
            remaining -= current["bytes"]
            if copy_inputs:
                copies.append((f"{i:02d}-{current['name']}", data))
        if copy_inputs:
            for path, value in bundle.items():
                data = value.encode("utf-8") if isinstance(value, str) else b64decode(value["base64"], validate=True)
                remaining -= len(data)
                if remaining < 0:
                    raise PluginError("授权资料和 Skill 包合计超过输入预算。")
                copies.append((f"skill/{path}", data))
        return copies

    def get(self, user_id, job_id, *, lock=False):
        query = select(SandboxJob).where(SandboxJob.id == job_id, SandboxJob.user_id == user_id)
        row = self.db.scalar(query.with_for_update() if lock else query)
        if not row:
            raise PluginError("任务不存在。")
        self.plugins.check_project(user_id, row.project_id)
        return row

    def confirm(self, user_id, job_id):
        row = self.get(user_id, job_id, lock=True)
        if row.status != "awaiting_approval":
            return self.public(row)
        if utcnow() - aware(row.created_at) > timedelta(minutes=10):
            raise PluginError("授权预览已过期。")
        self.authorize(row)
        runtime = sandbox_availability(self.db)
        if not runtime["available"]:
            raise PluginError(runtime["reason"])
        plan = json.loads(row.plan_json)
        if any(plan[key] != runtime["policy"][key] for key in ("image", "limits")):
            raise PluginError("沙箱镜像或资源配置已变化，请重新预览授权。")
        row.status = "queued"
        self.db.commit()
        return self.public(row)

    def cancel(self, user_id, job_id):
        row = self.get(user_id, job_id, lock=True)
        if row.status not in TERMINAL:
            row.status, row.error = "cancelled", "用户取消，迟到产物不予交付。"
            row.lease_version += 1
            wake_chat_agent(self.db, user_id, "sandbox", row.id)
            self.db.commit()
        return self.public(row)

    def public(self, row):
        plan = json.loads(row.plan_json)
        result = json.loads(row.result_json) if row.result_json else None
        if result:
            result["artifacts"] = [
                {**{key: item[key] for key in ("name", "bytes", "mime_type") if key in item},
                 "download_url": f"/api/backend/plugins/sandbox/jobs/{row.id}/artifacts/{index}"}
                for index, item in enumerate(result.get("artifacts", []))]
        return {"id": row.id, "project_id": row.project_id, "plugin_key": row.plugin_key, "script_key": row.script_key,
                "status": row.status, "error": row.error, "code": plan.get("code"), "limits": plan.get("limits", {}),
                "files": [{key: item[key] for key in ("id", "name", "bytes")} for item in plan.get("files", [])],
                "runtime": {key: value for key, value in sandbox_availability(self.db).items() if key != "policy"}, "result": result,
                "notice": "输入为批准的文件副本。下载直接交付，保存到工作区单独确认。"}

    def artifact(self, row, index):
        artifacts = json.loads(row.result_json or "{}").get("artifacts", [])
        if row.status != "succeeded" or not 0 <= index < len(artifacts):
            raise PluginError("已完成产物不存在。")
        item = artifacts[index]
        if "storage_key" not in item:
            return item["name"], "text/plain", item["content"].encode("utf-8")
        self.authorize(row)
        stored = private_export_path(settings.upload_dir, item["storage_key"])
        if not stored.is_file() or (stored.parts[-4], stored.parts[-2]) != (row.user_id, row.id):
            raise PluginError("隔离文件引用已失效。")
        with stored.open("rb") as file:
            data = file.read(item["bytes"] + 1)
        if len(data) != item["bytes"] or sha256(data).hexdigest() != item["digest"]:
            raise PluginError("隔离文件完整性校验失败。")
        return item["name"], item["mime_type"], data
