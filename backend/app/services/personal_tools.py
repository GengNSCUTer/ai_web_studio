"""个人任务的工具边界。会话与审批由 bridge 判定，资源每次按任务重新核验。"""

import asyncio
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.knowledge import KnowledgeBase, KnowledgeChunk, KnowledgeDocument
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.user_memory import UserMemory
from app.models.user_setting import UserSetting
from app.schemas.plugins import SandboxExecutionRequest
from app.repositories.knowledge_repo import KnowledgeChunkRepository
from app.repositories.setting_repo import UserSettingRepository
from app.services.document_delivery_service import DocumentDeliveryService
from app.services.file_parser_service import FileParserService
from app.services.knowledge_read_runtime import FrozenReadSettings
from app.services.knowledge_retrieval_pipeline import KnowledgeRetrievalPipeline
from app.services.memory_source_service import source_issues
from app.services.personal_tasks import legacy_execution
from app.services.setting_service import SettingService
from app.services.sandbox_service import SandboxService, TERMINAL
from app.services.tools.credentials import ToolCredentialResolver
from app.services.tools.executor import ToolExecutor
from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider as Files
from app.services.tools.public_research import public_url
from app.services.tools.schemas import PlannedToolCall, redact_sensitive_text
from app.services.workspace_artifact_delivery import publish_private_file
from app.services.workspace_file_provenance import ensure_current_revision, record_file_revision


def result(status="ok", message="", **data):
    return dict(status=status, message=message, data=data)


def require(condition, message="操作或参数不在任务授权范围内"):
    if not condition:
        raise ValueError(message)


def clean(value):
    return redact_sensitive_text(Files._redact_text(value or ""))


def validate_resources(db, *, user_id, project_id, file_ids, urls, report_file_id):
    require(all(public_url(url) for url in urls), "仅允许无凭据的公开 HTTP(S) 地址")
    if project_id:
        require(db.scalar(select(Project.id).filter_by(user_id=user_id, id=project_id)), "工作区不可用")
    ids = set(file_ids)
    if report_file_id:
        ids.add(report_file_id)
    if not ids:
        return
    require(project_id, "请先选择工作区")
    rows = db.execute(select(ProjectFile.id, ProjectFile.file_name).filter_by(
        user_id=user_id, project_id=project_id).where(ProjectFile.id.in_(ids))).all()
    require(len(rows) == len(ids) and not any(Files.is_sensitive_file_name(n) for _, n in rows),
            "文件不属于当前工作区、已删除或涉及敏感内容")
    if report_file_id:
        require(Path(dict(rows)[report_file_id]).suffix.lower() == ".md", "报告目标必须为已有 Markdown 文件")


def check_enabled(db, task, key):
    resolver = ToolCredentialResolver(db)
    require(resolver.is_tool_enabled_for_workspace(project_id=task.project_id, tool_key=key),
            "工作区已禁用该工具")
    if key == "workspace.files.apply_edit":
        require(resolver.get_workspace_permission_mode(project_id=task.project_id) != "read_only", "工作区只读")


def matches_original(db, task, file, text):
    """只有精确匹配原件的文本能作为全文。"""
    original = DocumentDeliveryService(db).resolve_download_path(
        user_id=task.user_id, project_id=task.project_id, file_id=file.id)
    raw = text.encode("utf-8")
    try:
        return bool(original and original[1].stat().st_size == len(raw) and original[1].read_bytes() == raw)
    except OSError:
        return False


def project_tool(db, task, run, action, args):
    ids = set(task.file_ids)
    if task.report_file_id:
        ids.add(task.report_file_id)
    query = select(ProjectFile).filter_by(user_id=task.user_id, project_id=task.project_id)
    if action == "list_files":
        require(not args)
        check_enabled(db, task, "workspace.files.list")
        return result(files=[dict(id=f.id, name=clean(f.file_name)) for f in
                             db.scalars(query.where(ProjectFile.id.in_(ids)).order_by(ProjectFile.id))])
    check_enabled(db, task, "workspace.files.read")
    writing = action == "update_report"
    if writing:
        check_enabled(db, task, "workspace.files.apply_edit")
        require(set(args) == {"content", "expected_revision_id"} and task.report_file_id)
        fid = task.report_file_id
        content = args["content"]
        require(isinstance(content, str) and content.strip() and "\x00" not in content and len(content) <= 96000)
    else:
        require(set(args) == {"file_id"} and isinstance(args["file_id"], str) and args["file_id"] in ids)
        fid = args["file_id"]
    file = db.scalar(query.filter_by(id=fid).with_for_update().execution_options(populate_existing=True))
    require(file and not Files.is_sensitive_file_name(file.file_name), "文件不可用")
    current = ensure_current_revision(db=db, project_file=file)
    if not writing:
        text = clean(file.parsed_text)
        require(text.strip() or fid == task.report_file_id, "输入文件没有可读正文")
        truncated = len(text) > 64000
        if truncated or text != (file.parsed_text or ""):
            coverage = "excerpt"
        else:
            coverage = "complete" if matches_original(db, task, file, text) else "unknown"
        return result(file_id=fid, name=clean(file.file_name), content=text[:64000],
                      coverage=coverage, truncated=truncated, revision_id=current.id)
    require(Path(file.file_name).suffix.lower() == ".md" and current.id == args["expected_revision_id"],
            "目标报告已变化，请重新读取")
    require(any(r["group"] == "studio_project" and r["action"] == "read_file"
                and r["arguments"].get("file_id") == fid and r["result"]["status"] == "ok"
                and r["result"]["data"].get("revision_id") == current.id
                and not r["result"]["data"].get("truncated") for r in run.calls.values()),
            "必须先完整读取目标报告的当前版本")
    old = file.parsed_text or ""
    require(len(old) <= 64000 and old == clean(old), "报告原文过长或涉及脱敏，已阻止覆盖")
    require(len(content) <= 64000, "报告超过可完整回读的长度限制")
    original = DocumentDeliveryService(db).resolve_download_path(user_id=task.user_id,
                                                                 project_id=task.project_id, file_id=fid)
    require(original and original[1].stat().st_size == len(old.encode("utf-8"))
            and original[1].read_bytes() == old.encode("utf-8"), "报告原件与读取版本不一致，已阻止覆盖")
    raw = content.encode("utf-8")
    if content == old:
        return result(file_id=fid, revision_id=current.id, content_hash=current.content_hash, unchanged=True,
                      download_url=f"/api/backend/projects/{task.project_id}/files/{fid}/download")
    storage = publish_private_file(db, Path(settings.upload_dir).resolve(),
                                   (task.user_id, "project_documents", task.project_id), file.file_name, raw)
    file.file_size, file.storage_key, file.mime_type = len(raw), storage, "text/markdown"
    rev = record_file_revision(db, file, content, base=current, created_by="personal_assistant",
                               binary_digest=sha256(raw).hexdigest(), binary_storage_key=storage,
                               binary_size=len(raw))
    db.flush()
    download = DocumentDeliveryService(db).resolve_download_path(user_id=task.user_id, project_id=task.project_id,
                                                                 file_id=fid)
    if not download or download[1].read_bytes() != raw or FileParserService().parse_file(download[1]) != content:
        raise RuntimeError("交付文件回读校验失败")
    return result(file_id=fid, revision_id=rev.id, content_hash=rev.content_hash,
                  download_url=f"/api/backend/projects/{task.project_id}/files/{fid}/download")


def index_hits(db, task, kb, q):
    # 检索管线会将引擎交给数据库线程，不能借用任务回执的连接或事务。
    engine = db.get_bind().engine
    with Session(bind=engine) as config_db:
        config = FrozenReadSettings(SettingService(UserSettingRepository(config_db)), task.user_id)
    with Session(bind=engine) as inner:
        pipeline = KnowledgeRetrievalPipeline(chunk_repo=KnowledgeChunkRepository(inner), setting_service=config)
        hits = pipeline.retrieve(user_id=task.user_id, knowledge_base=kb, query=q, top_k=8)
        return [hit.chunk.id for hit in hits]


def search(db, task, group, args):
    q = args.get("query")
    require(isinstance(q, str) and 0 < len(q.strip()) <= 512)
    if group == "studio_knowledge":
        base = args.get("knowledge_base_id")
        require(task.project_id and set(args) <= {"query", "knowledge_base_id"})
        if base is None:
            bases = db.scalars(select(KnowledgeBase).filter_by(user_id=task.user_id, project_id=task.project_id)
                               .order_by(KnowledgeBase.name).limit(100))
            return result(knowledge_bases=[dict(id=b.id, name=clean(b.name)) for b in bases],
                          message="请指定当前工作区的 knowledge_base_id 进行检索")
        require(isinstance(base, str))
        kb = db.scalar(select(KnowledgeBase).filter_by(user_id=task.user_id, id=base, project_id=task.project_id))
        require(kb, "该知识库未绑定当前工作区")
        query = (select(KnowledgeChunk, KnowledgeDocument.file_name)
                 .join(KnowledgeDocument, KnowledgeDocument.id == KnowledgeChunk.document_id)
                 .where(KnowledgeChunk.user_id == task.user_id, KnowledgeChunk.knowledge_base_id == base,
                        KnowledgeChunk.index_generation == kb.active_index_generation,
                        KnowledgeDocument.user_id == task.user_id, KnowledgeDocument.knowledge_base_id == base,
                        KnowledgeDocument.index_status == "indexed"))
        try:
            ids = index_hits(db, task, kb, q)
        except Exception:
            # 配置缺失、检索通道不可用时仅在同一授权范围和当前已发布版本内降级。
            rows = db.execute(query.where(KnowledgeChunk.content.icontains(q, autoescape=True))
                              .order_by(KnowledgeChunk.id).limit(8))
            mode = "keyword_fallback"
        else:
            rows = sorted(db.execute(query.where(KnowledgeChunk.id.in_(ids))), key=lambda r: ids.index(r[0].id))
            mode = "index"
        return result(mode=mode, matches=[dict(chunk_id=c.id, title=clean(name), content=clean(c.content)[:2400])
                                          for c, name in rows])
    require(set(args) == {"query"})
    require(db.scalar(select(UserSetting.memory_enabled).filter_by(user_id=task.user_id)) is not False,
            "记忆已关闭")
    query = (select(UserMemory).filter_by(user_id=task.user_id, is_enabled=True, status="active",
                                          sensitivity="normal", risk_level="safe", needs_explicit_choice=False)
             .where(or_(UserMemory.project_id.is_(None), UserMemory.project_id == task.project_id),
                    or_(UserMemory.expires_at.is_(None), UserMemory.expires_at > datetime.now(timezone.utc)),
                    or_(UserMemory.title.icontains(q, autoescape=True), UserMemory.content.icontains(q, autoescape=True)))
             .order_by(UserMemory.updated_at.desc()).limit(8))
    memories = list(db.scalars(query))
    invalid = source_issues(db, memories)
    return result(matches=[dict(title=clean(m.title), content=clean(m.content)[:1200])
                           for m in memories if m.id not in invalid])


def fetch(db, task, args, cid):
    require(set(args) == {"url"} and args["url"] in task.urls and public_url(args["url"]))
    url = args["url"]
    # 只给凭据解析器读取会话，避免执行器在网络请求前提交调用方事务。
    executor = ToolExecutor(user_id=task.user_id, project_id=task.project_id,
                            credential_resolver=ToolCredentialResolver(db), original_task=task.goal + "\n读取网页 " + url)
    executor.legacy_url = url  # 旧入口仅沿用已批准的单一 URL，不能自主检索。
    definition = executor.catalog.get("web.exa.fetch")
    call = PlannedToolCall(cid, definition.tool_key, definition.provider, definition.category,
                           definition.display_name, 1.0, "读取用户指定网页", {"urls": [url]})
    response, _ = asyncio.run(executor.execute(call))
    sources = [s for s in response.sources if s.url == url and s.display_text.strip()]
    if response.status != "success" or not sources:
        return result("error", "网页读取失败，请检查网页、工具权限和凭据")
    source = sources[0]
    meta = source.metadata or {}
    text = clean(source.display_text)
    # Exa 映射器没有截短节选，仍不能证明覆盖全文。
    truncated = meta.get("truncated")
    if len(text) > 24000 or any(meta.get(k) for k in ("evidence_pretruncated", "citation_body_truncated")):
        truncated = True
    if truncated is True or text != source.display_text or meta.get("full_text") is False:
        coverage = "excerpt"
    elif meta.get("full_text") is True and meta.get("truncated", False) is False:
        coverage, truncated = "complete", False
    else:
        coverage = "excerpt" if meta.get("source") == "mcp" else "unknown"
    return result(url=url, content=text[:24000], coverage=coverage,
                  truncated=truncated if isinstance(truncated, bool) else None)


def sandbox(db, task, run, action, args, *, call_id, preview_only=False):
    require(task.project_id)
    service = SandboxService(db)
    uid = task.user_id
    if action == "status":
        job = args.get("job_id")
        require(set(args) == {"job_id"} and isinstance(job, str) and job)
        require(any(r["group"] == "studio_sandbox" and r["action"] in ("run_code", "run_script")
                    and r["result"]["data"].get("job_id") == job for r in run.calls.values()))
        row = service.get(uid, job)
        require(row.project_id == task.project_id)
        service.authorize_observation(row)
        if row.status not in TERMINAL:
            return result("waiting", job_id=job)
        if row.status != "succeeded":
            return result("error", "沙箱未成功完成", job_id=job)
        output = service.public(row)["result"] or {}
        return result(job_id=job, stdout=clean(output.get("stdout"))[:16000], stderr=clean(output.get("stderr"))[:4000],
                      artifacts=output.get("artifacts", []))
    files = args.get("file_ids", [])
    require(isinstance(files, list) and all(isinstance(f, str) and f in task.file_ids for f in files))
    if files:
        check_enabled(db, task, "workspace.files.read")
    if action == "run_code":
        require(set(args) - {"file_ids"} == {"code"})
        execution = dict(kind="code", code=args["code"])
    else:
        require(set(args) - {"file_ids"} == {"skill_key", "release", "script_path"})
        execution = dict(kind="script", skill_key=args["skill_key"], script_path=args["script_path"])
    payload = SandboxExecutionRequest(project_id=task.project_id, execution=execution, file_ids=files)
    preview = service.submit_execution(uid, payload, task_id=run.id, independent_approval=True,
                                       flush_only=True, personal_call_id=call_id)
    row = service.get(uid, preview["id"])
    if action == "run_script" and row.release_id != args["release"]:
        raise ValueError("脚本版本已变化")
    frozen = service.personal_preview(row, run.id, call_id)
    if preview_only:
        return frozen
    service.confirm(uid, row.id, flush_only=True, personal_approval=(run.id, call_id, frozen))
    return result("waiting", job_id=preview["id"])


def execute_tool(db, *, task, run, group, action, arguments, call_id):
    try:
        require(legacy_execution(), "旧执行服务已停用")
        require(run.task_id == task.id and run.user_id == task.user_id)
        validate_resources(db, user_id=task.user_id, project_id=task.project_id, file_ids=task.file_ids,
                           urls=task.urls, report_file_id=task.report_file_id)
        if (group == "studio_project" and action in ("list_files", "read_file")
                or (group, action) == ("studio_document", "update_report")):
            with db.begin_nested():
                return project_tool(db, task, run, action, arguments)
        if group in ("studio_knowledge", "studio_memory") and action == "search":
            return search(db, task, group, arguments)
        if (group, action) == ("studio_web", "fetch"):
            return fetch(db, task, arguments, call_id)
        if group == "studio_sandbox" and action in ("run_code", "run_script", "status"):
            with db.begin_nested():
                return sandbox(db, task, run, action, arguments, call_id=call_id)
    except ValueError as error:
        return result("denied", str(error) if type(error) is ValueError else "工具参数无效")
    return result("denied", "未开放此操作")
