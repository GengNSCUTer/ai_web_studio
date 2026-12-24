"""授权、版本固定和产物交付。Web 不接触容器控制接口。"""

from base64 import b64decode
from datetime import timedelta
from hashlib import sha256
from io import BytesIO, TextIOWrapper
from os import SEEK_END
import json
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from sqlalchemy import func, select

from app.core.config import settings
from app.models.plugin import SandboxJob, SandboxSession, SandboxWorkerState
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceAgentPolicy
from app.models.user import User
from app.services.chat_agent_wait import wake_chat_agent
from app.services.file_parser_service import owned_upload_path
from app.services.plugin_service import PluginError, PluginService
from app.services.runtime_lease import aware, utcnow
from app.services.sandbox_policy import MIME_TYPES, SandboxPolicyError, SandboxSubmissionLimits, artifact_name, browser_url, runtime_command, validate_code
from app.services.tools.sandbox_keys import SANDBOX_EXECUTE
from app.services.sandbox_workspace import SandboxWorkspace
from app.services.workspace_artifact_delivery import binary_fingerprint, private_export_path

BACKEND = "opensandbox"
PREVIEW_TTL = timedelta(minutes=10)
TERMINAL = {"succeeded", "failed", "cancelled"}


def sandbox_availability(db):
    state = db.scalar(select(SandboxWorkerState).where(
        SandboxWorkerState.heartbeat_at >= utcnow() - timedelta(seconds=30), SandboxWorkerState.status == "ready",
        SandboxWorkerState.detail == BACKEND, SandboxWorkerState.runtime_policy_json.is_not(None))
        .order_by(SandboxWorkerState.heartbeat_at.desc()).limit(1))
    policy = json.loads(state.runtime_policy_json) if state else {}
    return {"available": bool(policy), "backend": BACKEND, "python_available": bool(policy),
            "runtimes": list(policy.get("images", {"office": None})) if policy else [],
            "policy": policy, "reason": None if policy else "OpenSandbox Worker 未就绪。"}



def artifact_type(name, data, *, replace_original=False):
    suffix = Path(artifact_name(name)).suffix.lower()
    with data.open("rb") if isinstance(data, Path) else BytesIO(data) as source:
        _check_artifact_content(source, suffix, replace_original=replace_original)
    return MIME_TYPES[suffix]


def _check_artifact_content(source, suffix, *, replace_original):
    if suffix in {".docx", ".pptx", ".xlsx"}:
        expected = {".docx": "word/document.xml", ".pptx": "ppt/presentation.xml", ".xlsx": "xl/workbook.xml"}[suffix]
        try:
            with ZipFile(source) as archive:
                files = archive.infolist()
                if (len(files) > 10_000 or sum(item.file_size for item in files) > 128 * 1024 * 1024
                        or not {expected, "[Content_Types].xml"}.issubset(archive.namelist())
                        or len(set(archive.namelist())) != len(files)
                        or any("vbaproject" in item.filename.lower() for item in files)):
                    raise SandboxPolicyError("Office 产物结构或大小不符合要求。")
                if replace_original:
                    for item in files:
                        path = item.filename.lower()
                        if any(part in path for part in ("/activex/", "/externallinks/")) or ("/embeddings/" in path and path.endswith(".bin")):
                            raise SandboxPolicyError("Office 覆盖文件含活动组件或外部工作簿引用。")
                        if path.endswith(".rels"):
                            for relation in ElementTree.fromstring(archive.read(item)):
                                if relation.get("TargetMode") == "External" and not relation.get("Type", "").endswith("/hyperlink"):
                                    raise SandboxPolicyError("Office 覆盖文件含外链资源。")
        except (BadZipFile, ElementTree.ParseError) as exc:
            raise SandboxPolicyError("Office 产物格式无效。") from exc
    elif suffix in {".pdf", ".png"}:
        header = source.read(8)
        end = source.seek(0, SEEK_END)
        source.seek(max(0, end - 1024))
        tail = source.read(1024)
        if suffix == ".pdf" and (not header.startswith(b"%PDF-") or b"%%EOF" not in tail):
            raise SandboxPolicyError("PDF 产物格式无效。")
        if suffix == ".png" and (header != b"\x89PNG\r\n\x1a\n" or not tail.endswith(b"IEND\xaeB`\x82")):
            raise SandboxPolicyError("PNG 产物格式无效。")
    else:
        try:
            with TextIOWrapper(source, encoding="utf-8") as text:
                if suffix == ".json":
                    json.load(text)
                elif any("\x00" in block for block in iter(lambda: text.read(64 * 1024), "")):
                    raise ValueError("NUL")
        except (UnicodeError, ValueError) as exc:
            raise SandboxPolicyError("文本产物格式无效。") from exc


class SandboxService:
    def __init__(self, db):
        self.db = db
        self.plugins = PluginService(db)
        self.workspace = SandboxWorkspace(self)

    def _file(self, user_id, project_id, file_id, limit, *, load=True):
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
        digest, size = sha256(), 0
        with path.open("rb") as source:
            while chunk := source.read(64 * 1024):
                size += len(chunk)
                if size > limit:
                    raise PluginError("输入文件超过沙箱预算。")
                digest.update(chunk)
        return {"id": row.id, "name": artifact_name(row.file_name), "bytes": size, "digest": digest.hexdigest(),
                "revision": sha256((row.parsed_text or "").encode("utf-8")).hexdigest()}, path if load else None

    def _project_policy(self, user_id, project_id):
        self.plugins.check_project(user_id, project_id)
        policy = self.db.get(WorkspaceAgentPolicy, project_id, populate_existing=True)
        if policy and policy.permission_mode == "read_only":
            raise PluginError("当前工作区只读，不能授权隔离代码执行。")

    def check_execution_policy(self, user_id, project_id, tool_key, execution_kind=None):
        from app.services.tools.credentials import ToolCredentialResolver

        self._project_policy(user_id, project_id)
        if not ToolCredentialResolver(self.db).is_tool_enabled_for_workspace(project_id=project_id, tool_key=tool_key, execution_kind=execution_kind):
            raise PluginError("当前工作区已禁用该隔离工具。")

    def _script(self, user_id, project_id, plugin_key, script_path):
        installation, manifest = self.plugins.require_enabled(user_id, plugin_key, project_id)
        publication = self.plugins.publication(user_id, manifest)
        files = json.loads(publication.manifest_json).get("bundle", {}) if publication else {}
        code = files.get(script_path) if script_path.startswith("scripts/") and script_path.endswith(".py") else None
        if not code:
            raise PluginError("找不到当前已审核、已启用版本中的 Python 脚本。")
        runtime = json.loads(publication.manifest_json).get("skill_metadata", {}).get("runtime", "office")
        return installation.release_id, validate_code(code), files, runtime

    def submit_execution(self, user_id, payload, *, tool_key=SANDBOX_EXECUTE, task_id=None,
                         for_tool=False, independent_approval=False, flush_only=False, personal_call_id=None, expected_release=None):
        from app.services.tools.business_receipt import link_business_receipt, lock_business_receipt

        execution = payload.execution
        kind = execution.kind
        receipt = lock_business_receipt(self.db, tool_key)
        self.db.scalar(select(User.id).where(User.id == user_id).with_for_update())
        self.check_execution_policy(user_id, payload.project_id, tool_key, kind)
        runtime = sandbox_availability(self.db)
        if not runtime["available"]:
            raise PluginError(runtime["reason"])
        bundle, session, scope = {}, None, None
        release, skill_key, script_path = "builtin", None, None
        plan = {"kind": kind, "tool_key": tool_key}
        runtime_name = payload.runtime or "office"
        if kind == "browser":
            runtime_name = "browser"
        elif kind == "command" and not payload.runtime and execution.program != "python":
            runtime_name = "coding"
        if payload.session_id:
            session = self.workspace.lock(user_id, payload.session_id, task_id=task_id, for_tool=for_tool)
            if session.project_id != payload.project_id:
                raise PluginError("沙箱会话不属于当前工作区。")
            scope = self.workspace.authorize_inputs(session)
            if "file_ids" in payload.model_fields_set and set(payload.file_ids) != {item["id"] for item in scope["files"]}:
                raise PluginError("指定会话时，file_ids 必须与该会话已授权的文件范围一致。")
            runtime_name = scope["runtime"]
        if kind == "code":
            plan["code"] = validate_code(execution.code)
            if execution.kernel_mode:
                plan["kernel_mode"] = execution.kernel_mode
        elif kind in {"script", "mcp"}:
            if kind == "script":
                skill_key, script_path = execution.skill_key, execution.script_path
                plan["script_arguments"] = execution.script_arguments
            else:
                if not scope or runtime_name != "coding" or not scope.get("skill"):
                    raise PluginError("stdio MCP 需要固定到已审核 Skill 的 Coding 会话。")
                skill_key = scope["skill"]["key"]
                _, manifest = self.plugins.require_enabled(user_id, skill_key, payload.project_id)
                publication = self.plugins.publication(user_id, manifest)
                metadata = json.loads(publication.manifest_json).get("skill_metadata", {}) if publication else {}
                server = metadata.get("stdio_mcp") or {}
                script_path = server.get("server")
                if not script_path or execution.tool not in server.get("tools", ()):
                    raise PluginError("该 stdio MCP 工具未列入已审核版本的权限清单。")
                plan["mcp"] = {"server": script_path, "tool": execution.tool, "arguments": execution.arguments}
            release, code, bundle, skill_runtime = self._script(user_id, payload.project_id, skill_key, script_path)
            if kind == "script" and for_tool and release != expected_release:
                raise PluginError("脚本版本不再匹配当前已授权技能。")
            runtime_name = runtime_name if scope else payload.runtime or skill_runtime
            if runtime_name != skill_runtime:
                raise PluginError("任务选择的运行环境与已审核 Skill 不一致。")
            if scope and {"key": skill_key, "release": release} != scope["skill"]:
                raise PluginError("任务授权只允许已确认的 Skill 版本。")
            plan.update(script_path=script_path, code=code)
        policy = runtime["policy"]
        if kind == "browser":
            if runtime_name != "browser":
                raise PluginError("浏览器操作需要 Browser 会话。")
            browser = execution.plan.model_dump(exclude={"session_id"})
            hosts = policy.get("browser_hosts", [])
            browser_url(browser["url"], hosts)
            if browser.get("submit_url"):
                browser_url(browser["submit_url"], hosts)
            if browser.get("download"):
                artifact_name(browser["download"])
            browser["hosts"] = sorted({urlsplit(browser[key]).hostname
                                       for key in ("url", "submit_url") if browser.get(key)})
            plan["browser"] = browser
        image = policy.get("images", {"office": policy["image"]}).get(runtime_name)
        if not image:
            raise PluginError("所选运行环境未部署。")
        limits = policy["limits"]
        files, remaining = [], limits["input_bytes"]
        for value in bundle.values():
            remaining -= len(value.encode("utf-8")) if isinstance(value, str) else len(b64decode(value["base64"], validate=True))
        if remaining < 0:
            raise PluginError("Skill 包超过沙箱输入预算。")
        if scope:
            files = self.workspace.input_snapshots(scope)
            if sum(item["bytes"] for item in files) > remaining:
                raise PluginError("授权资料和 Skill 包合计超过输入预算。")
        else:
            for file_id in dict.fromkeys(payload.file_ids):
                item, _ = self._file(user_id, payload.project_id, file_id, remaining, load=False)
                files.append(item)
                remaining -= item["bytes"]
        if scope and (scope["image"] != image or scope["limits"] != limits):
            raise PluginError("运行环境配置已变化，请重新发起授权。")
        # 仅复用同一个任务内、授权范围完全相同的会话。显式 session_id 沿用原会话的文件范围。
        if not session and task_id and payload.task_session:
            sessions = self.db.scalars(select(SandboxSession).where(
                SandboxSession.user_id == user_id, SandboxSession.project_id == payload.project_id,
                SandboxSession.task_id == task_id, SandboxSession.revoked_at.is_(None),
                SandboxSession.expires_at > utcnow()).order_by(SandboxSession.last_used_at.desc(), SandboxSession.id).with_for_update())
            for candidate in sessions:
                prior = json.loads(candidate.authorization_json)
                expected_skill = {"key": skill_key, "release": release} if skill_key else None
                if (prior["runtime"], prior["image"], prior["limits"], prior["skill"]) != (runtime_name, image, limits, expected_skill):
                    continue
                snapshots = self.workspace.input_snapshots(prior)
                if snapshots == files:
                    self.workspace.authorize_inputs(candidate)
                    session = candidate
                    break
        plan.update(files=files, limits=limits, image=image, runtime=runtime_name)
        if kind == "command":
            plan["invocation"] = runtime_command(runtime_name, execution.program, execution.arguments)
            plan["command"] = execution.model_dump(exclude={"kind"})
        if payload.task_session and not session:
            plan.update(task_session=True, task_id=task_id)
        if personal_call_id is not None:
            if not task_id or not independent_approval or session or payload.task_session:
                raise PluginError("个人审批必须绑定独立作业。")
            plan["personal"] = {"run_id": task_id, "call_id": personal_call_id,
                                "revisions": self._input_revisions(user_id, payload.project_id, files)}
        approved_session = session is not None and not independent_approval and kind not in {"browser", "mcp"}
        submission_kind = "session_command" if approved_session else "approval"
        self._check_submission_quota(user_id, submission_kind, policy)
        row = SandboxJob(user_id=user_id, project_id=payload.project_id, plugin_key=skill_key or "builtin.python",
            release_id=release, script_key=script_path or ("python" if kind == "code" else kind),
            plan_json=json.dumps(plan, ensure_ascii=False),
            status="queued" if approved_session else "awaiting_approval", submission_kind=submission_kind,
            execution_backend=BACKEND, session_id=session.id if session else None)
        self.db.add(row)
        self.db.flush()
        link_business_receipt(receipt, "sandbox", row.id)
        if flush_only:
            self.db.flush()
        else:
            self.db.commit()
        return self.public(row)

    def _check_submission_quota(self, user_id, submission_kind, policy):
        limits = SandboxSubmissionLimits.from_policy(policy)
        count = self.db.scalar(select(func.count()).select_from(SandboxJob).where(
            SandboxJob.user_id == user_id, SandboxJob.submission_kind == submission_kind,
            SandboxJob.created_at >= utcnow() - timedelta(hours=1)))
        if submission_kind == "approval" and count >= limits.approvals_per_hour:
            raise PluginError(f"每小时最多创建 {limits.approvals_per_hour} 个沙箱审批请求。")
        if submission_kind == "session_command" and count >= limits.commands_per_hour:
            raise PluginError(f"每小时最多提交 {limits.commands_per_hour} 个已授权会话命令。")

    def _input_revisions(self, user_id, project_id, files):
        from app.services.workspace_file_provenance import ensure_current_revision

        revisions = {}
        for entry in sorted(files, key=lambda item: item["id"]):
            file = self.db.scalar(select(ProjectFile).filter_by(id=entry["id"], user_id=user_id,
                project_id=project_id).with_for_update().execution_options(populate_existing=True))
            if not file:
                raise PluginError("输入文件不存在。")
            revisions[file.id] = ensure_current_revision(db=self.db, project_file=file).id
        return revisions

    @staticmethod
    def personal_preview(row, run_id, call_id):
        plan = json.loads(row.plan_json)
        owner = plan.get("personal") or {}
        if (owner.get("run_id"), owner.get("call_id")) != (run_id, call_id):
            raise PluginError("预览不属于本次审批。")
        return dict(job_id=row.id, project_id=row.project_id, plugin_key=row.plugin_key,
                    release_id=row.release_id, script_key=row.script_key,
                    expires_at=(aware(row.created_at) + PREVIEW_TTL).isoformat(),
                    files=[dict(f, revision_id=owner["revisions"][f["id"]]) for f in plan["files"]],
                    **{k: plan[k] for k in ("kind", "code", "image", "runtime", "limits")})

    def check_job_execution_policy(self, row, plan):
        self.check_execution_policy(row.user_id, row.project_id, plan["tool_key"], plan.get("kind"))

    def authorize_execution(self, row, *, copy_inputs=False):
        plan = json.loads(row.plan_json)
        self.check_job_execution_policy(row, plan)
        if row.execution_backend != BACKEND:
            raise PluginError("该任务来自已退役的沙箱，请重新预览授权。")
        snapshots = plan["files"]
        if "personal" in plan:
            from app.models.personal import PersonalRun, PersonalTask
            from app.services.personal_tasks import legacy_execution, owner_id
            from app.services.tools.credentials import ToolCredentialResolver

            if not legacy_execution() or row.user_id != owner_id():
                raise PluginError("个人任务执行已停用。")
            if row.status == "queued" and copy_inputs:
                # 领取方已锁作业，此处仅读取任务状态，避免与取消任务时的加锁顺序相反。
                active = self.db.scalar(select(PersonalTask.id).join(PersonalRun).where(
                    PersonalTask.user_id == row.user_id, PersonalTask.project_id == row.project_id,
                    PersonalTask.status == "active", PersonalRun.id == plan["personal"]["run_id"],
                    PersonalRun.user_id == row.user_id, PersonalRun.status == "tool"))
                if not active:
                    raise PluginError("个人任务已停止，不能派发沙箱作业。")
            if snapshots and not ToolCredentialResolver(self.db).is_tool_enabled_for_workspace(
                    project_id=row.project_id, tool_key="workspace.files.read"):
                raise PluginError("工作区已关闭文件读取。")
            if plan["personal"]["revisions"] != self._input_revisions(row.user_id, row.project_id, snapshots):
                raise PluginError("输入文件修订已变化，请重新预览。")
        if row.session_id:
            session = self.workspace.lock(row.user_id, row.session_id, lock=False)
            scope = self.workspace.authorize_inputs(session)
            snapshots = self.workspace.input_snapshots(scope)
        bundle = {}
        if row.plugin_key != "builtin.python":
            release, code, bundle, _ = self._script(row.user_id, row.project_id, row.plugin_key, row.script_key)
            if release != row.release_id or code != plan["code"]:
                raise PluginError("Skill 版本已变化，请重新预览授权。")
        copies, remaining = [], plan["limits"]["input_bytes"]
        for i, snapshot in enumerate(snapshots, 1):
            if row.session_id and not copy_inputs:
                break
            current, data = self._file(row.user_id, row.project_id, snapshot["id"], remaining, load=copy_inputs)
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

    def authorize_result(self, row):
        self.plugins.check_project(row.user_id, row.project_id)
        if row.session_id:
            session = self.db.get(SandboxSession, row.session_id, populate_existing=True)
            if (not session or (session.user_id, session.project_id) != (row.user_id, row.project_id)
                    or session.revoked_at):
                raise PluginError("沙箱任务授权已撤销或结果不可用。")

    def authorize_observation(self, row):
        if row.status == "succeeded":
            self.authorize_result(row)
        elif row.status not in TERMINAL:
            self.authorize_execution(row)

    def get(self, user_id, job_id, *, lock=False):
        query = select(SandboxJob).where(SandboxJob.id == job_id, SandboxJob.user_id == user_id)
        row = self.db.scalar(query.with_for_update() if lock else query)
        if not row:
            raise PluginError("任务不存在。")
        self.plugins.check_project(user_id, row.project_id)
        return row

    def metrics(self, user_id, project_id):
        self.plugins.check_project(user_id, project_id)
        rows = self.db.execute(select(SandboxJob.status, func.count(), func.min(SandboxJob.created_at))
            .where(SandboxJob.user_id == user_id, SandboxJob.project_id == project_id,
                   SandboxJob.created_at >= utcnow() - timedelta(hours=24)).group_by(SandboxJob.status)).all()
        queue = next((aware(created) for status, _, created in rows if status == "queued"), None)
        return {"recent_jobs": {status: count for status, count, _ in rows},
                "oldest_queued_seconds": max(0, (utcnow() - queue).total_seconds()) if queue else None,
                "runtime_ready": sandbox_availability(self.db)["available"]}

    def confirm(self, user_id, job_id, *, flush_only=False, personal_approval=None):
        row = self.get(user_id, job_id, lock=True)
        if "personal" in json.loads(row.plan_json) or personal_approval is not None:
            if not personal_approval:
                raise PluginError("请在个人助手收件箱确认该作业。")
            run_id, call_id, preview = personal_approval
            if self.personal_preview(row, run_id, call_id) != preview or row.status != "awaiting_approval":
                raise PluginError("审批预览已失效。")
        if row.status != "awaiting_approval":
            return self.public(row)
        if utcnow() - aware(row.created_at) >= PREVIEW_TTL:
            raise PluginError("授权预览已过期。")
        self.authorize_execution(row)
        runtime = sandbox_availability(self.db)
        if not runtime["available"]:
            raise PluginError(runtime["reason"])
        plan = json.loads(row.plan_json)
        if not self.matches_policy(plan, runtime["policy"]):
            raise PluginError("沙箱镜像或资源配置已变化，请重新预览授权。")
        if plan.get("task_session"):
            self.db.scalar(select(User.id).where(User.id == user_id).with_for_update())
            self.workspace.create(row, plan, runtime["policy"])
        row.status = "queued"
        if flush_only:
            self.db.flush()
        else:
            self.db.commit()
        return self.public(row)

    @staticmethod
    def matches_policy(plan, policy):
        return (plan["image"] == policy.get("images", {"office": policy["image"]}).get(plan.get("runtime", "office"))
                and plan["limits"] == policy["limits"]
                and set(plan.get("browser", {}).get("hosts", ())).issubset(policy.get("browser_hosts", ())))

    def cancel(self, user_id, job_id):
        row = self.get(user_id, job_id, lock=True)
        if row.status not in TERMINAL:
            self.cancel_locked(row)
            wake_chat_agent(self.db, user_id, "sandbox", row.id)
            self.db.commit()
        return self.public(row)

    def cancel_locked(self, row):
        """由本次业务事务持有行锁，在提交时一并撤销执行租约。"""
        if row.status not in TERMINAL:
            row.status, row.error = "cancelled", "用户取消，迟到产物不予交付。"
            row.lease_version += 1
            if row.session_id and row.remote_sandbox_id:
                from app.models.plugin import SandboxSession

                session = self.db.get(SandboxSession, row.session_id, with_for_update=True, populate_existing=True)
                if session and session.remote_id == row.remote_sandbox_id:
                    session.remote_id = None
            row.lease_owner = row.lease_expires_at = None

    def public(self, row):
        plan = json.loads(row.plan_json)
        result = json.loads(row.result_json) if row.result_json else None
        if result and row.status == "succeeded":
            try:
                self.authorize_result(row)
            except PluginError:
                result = None
        preview = next((plan[key] for key in ("browser", "mcp", "command") if key in plan), None)
        if result:
            result["artifacts"] = [
                {**{key: item[key] for key in ("name", "bytes", "mime_type") if key in item},
                 "download_url": f"/api/backend/plugins/sandbox/jobs/{row.id}/artifacts/{index}"}
                for index, item in enumerate(result.get("artifacts", []))]
        return {"id": row.id, "project_id": row.project_id, "plugin_key": row.plugin_key, "script_key": row.script_key,
                "session_id": row.session_id, "task_session": bool(plan.get("task_session")), "runtime_name": plan.get("runtime", "office"),
                "script_arguments": plan.get("script_arguments", []),
                "status": row.status, "error": row.error, "code": json.dumps(preview, ensure_ascii=False, indent=2) if preview is not None else plan.get("code"),
                "limits": plan.get("limits", {}),
                "files": [{key: item[key] for key in ("id", "name", "bytes")} for item in plan.get("files", [])],
                "runtime": {key: value for key, value in sandbox_availability(self.db).items() if key != "policy"}, "result": result,
                "notice": "输入为批准的文件副本。下载直接交付，保存到工作区单独确认。"}

    def artifact(self, row, index):
        artifacts = json.loads(row.result_json or "{}").get("artifacts", [])
        if row.status != "succeeded" or not 0 <= index < len(artifacts):
            raise PluginError("已完成产物不存在。")
        self.authorize_result(row)
        item = artifacts[index]
        if "storage_key" not in item:
            return item["name"], "text/plain", item["content"].encode("utf-8")
        stored = private_export_path(settings.upload_dir, item["storage_key"])
        if not stored.is_file() or (stored.parts[-4], stored.parts[-2]) != (row.user_id, row.id):
            raise PluginError("隔离文件引用已失效。")
        if binary_fingerprint(stored) != (item["bytes"], item["digest"]):
            raise PluginError("隔离文件完整性校验失败。")
        return item["name"], item["mime_type"], stored
