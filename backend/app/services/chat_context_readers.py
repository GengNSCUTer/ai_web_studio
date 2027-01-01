"""聊天上下文的只读补查。每个来源复用自己的授权、证据和最终提示预算。"""

from dataclasses import replace

from sqlalchemy.orm import sessionmaker

from app.services.agent_graph.context_reads import ContextReader
from app.services.knowledge_context_service import KnowledgeContextService
from app.services.knowledge_read_runtime import KnowledgeReview, KnowledgeScopeChanged
from app.services.knowledge_relevance import query_anchors
from app.services.memory_injection_policy import memory_opt_out
from app.services.tools.action_guard import _denies, tools_forbidden, web_forbidden
from app.services.tools.schemas import ExternalSource, redact_sensitive_text


def knowledge_reader(assembly, sessions, user_id):
    ids = KnowledgeContextService._normalize_knowledge_base_ids(assembly.knowledge_base_id, assembly.knowledge_base_ids)

    async def verify(current):
        if current.sources:
            with sessions() as db:
                review = KnowledgeReview(db.get_bind(), user_id, [s.to_public_dict() for s in current.sources],
                    current.bindings, citation_only=False)
            await review.verify()

    async def preview(only):
        current = assembly.knowledge_context_result
        anchors = [assembly.query[start:start + len(term)] for term in query_anchors(assembly.query)
                   if (start := assembly.query.casefold().find(term)) >= 0 and len(term) <= 120]
        sources = [source for source in current.sources if source.metadata.get("knowledge_base_id") in ids]
        try:
            await verify(current)
        except KnowledgeScopeChanged:
            return {"status": "unavailable"}
        covered = set()
        rows = []
        for source in sources[:6]:
            hits = [term for term in anchors if term.casefold() in source.display_text.casefold()]
            covered.update(hits)
            row = {"ref": source.citation_label, "base": ids.index(source.metadata["knowledge_base_id"]) + 1,
                   "matched": hits}
            if only:
                row["excerpt"] = redact_sensitive_text(source.display_text)[:240]
            rows.append(row)
        if only:
            return {"candidates": rows}
        return {"candidates": rows, "not_matched": [term for term in anchors if term not in covered]}

    async def read(text):
        with sessions() as db:
            result = await KnowledgeContextService(db=db, user_id=user_id).build_context(
                knowledge_base_id=None, knowledge_base_ids=ids, query=text)
        return await merge(result)

    async def merge(result, *, retained_ids=False):
        previous = assembly.knowledge_context_result
        sources = {}
        for source in [*previous.sources, *result.sources]:
            meta = source.metadata
            if meta.get("knowledge_base_id") in ids and meta.get("chunk_id"):
                sources.setdefault((meta["knowledge_base_id"], meta["chunk_id"]), source)
        labels = KnowledgeContextService._relabel_sources(list(sources.values()))
        section = KnowledgeContextService._evidence_section(labels, query=assembly.query)
        # 只读取检索时保存的值，原会话在模型规划之前已经关闭。
        limit = min(value for value in (30000, assembly.runtime.budget.max_total_chars,
                    previous.context_char_limit, result.context_char_limit) if value is not None)
        section = section.fit(lambda value: len(value.render()) <= limit)
        retained = [ExternalSource(**unit.public_source()) for unit in section.units]
        old = {source.metadata["chunk_id"] for source in previous.sources}
        added = sum(source.metadata["chunk_id"] not in old for source in retained)
        logs = list(dict.fromkeys([*assembly.retrieval_log_ids, *result.retrieval_log_ids]))
        # 同一片段若在两次读取之间发生变化，旧正文只能使用原有绑定参加实时复核。
        merged = replace(previous, sources=retained, evidence_section=section, context_char_limit=limit,
            context_text=section.render() if retained else None, retrieval_log_ids=logs,
            bindings={**result.bindings, **previous.bindings}, notices=[*previous.notices, *result.notices],
            diagnostics={**previous.diagnostics, "knowledge_chunks_injected": len(retained),
                "knowledge_context_chars": len(section.render()) if retained else 0,
                "knowledge_retrieval_log_ids": ",".join(logs),
                "knowledge_supplemental_reads":
                previous.diagnostics.get("knowledge_supplemental_reads", 0) + 1,
                "knowledge_retrieval_error": int(bool(previous.diagnostics.get("knowledge_retrieval_error")
                    or result.diagnostics.get("knowledge_retrieval_error")))},
            details={**previous.details, "knowledge_sources": [source.to_public_dict() for source in retained],
                     "knowledge_retrieval_log_ids": logs,
                     "knowledge_known_source_labels": [source.citation_label for source in labels]})
        try:
            await verify(merged)
        except KnowledgeScopeChanged:
            if retained_ids:
                raise
            return 0
        assembly.retrieval_log_ids = logs
        assembly.knowledge_context_result = merged
        if retained_ids:
            return {source.metadata["chunk_id"] for source in retained}
        return added

    from app.services.agent_team.knowledge import LocalKnowledge
    from app.services.agent_team.resources import TeamReader
    return TeamReader("补查本轮已选知识库。引用留给回答阶段核验。", read, preview=preview,
                      local=LocalKnowledge(tuple(ids)), merge=lambda result: merge(result, retained_ids=True))


def build_readers(assembly, db, user_id):
    query = assembly.query
    if assembly.tool_run_mode != "auto" or assembly.history_mode == "current_turn_only" or tools_forbidden(query):
        return {}
    readers = {}
    sessions = sessionmaker(bind=db.get_bind(), autoflush=False)
    from app.services.tools.selector import ToolCandidateSelector
    from app.services.chat_tool_runtime import current_tool_persistence
    persistence = current_tool_persistence.get()
    knowledge_only = (ToolCandidateSelector._knowledge_only(query) or getattr(assembly, "skill_context", None)
                      or getattr(persistence, "team_mode", False))
    actions = ("检索", "补查", "补充检索", "继续检索", "再次检索", "搜索", "查找")
    if not knowledge_only and getattr(persistence, "question_history_project_id", None):
        from app.services.question_history import question_reader
        if reader := question_reader(assembly, sessions, user_id, persistence, actions):
            readers["questions"] = reader
    if _denies(query, actions, (["search"],)):
        return readers
    if ((assembly.knowledge_base_id or assembly.knowledge_base_ids) and assembly.knowledge_context_result is not None
            and not web_forbidden(query) and not _denies(query, ("知识库", "资料库"), (["knowledge", "base"],))):
        readers["knowledge"] = knowledge_reader(assembly, sessions, user_id)
    if knowledge_only:
        return readers
    bundle = getattr(assembly, "memory_bundle", None)
    if (bundle and bundle.diagnostics.get("read_decision") == "relevant"
            and assembly.memory_read_settings.memory_enabled and assembly.memory_read_settings.memory_max_chars > 0
            and not memory_opt_out(query)
            and not _denies(query, ("记忆", "长期记忆"), (["memory"], ["memories"]))):
        readers["memory"] = memory_reader(assembly, sessions, user_id)
    if getattr(assembly, "method_terms", None) and (method := method_reader(assembly, db, sessions, user_id)):
        readers["skill"] = method
    return readers


def memory_reader(assembly, sessions, user_id):
    from app.services.memory_retrieval_service import supplement_memory

    async def read(text):
        with sessions() as db:
            return supplement_memory(db, assembly.memory_bundle, user_id=user_id, project_id=assembly.project_id,
                query=assembly.query, focus=text, max_chars=assembly.memory_read_settings.memory_max_chars)

    return ContextReader("按原问题片段在已启用的相关记忆中本地补查事实。仅在回答阶段使用。", read)


def method_reader(assembly, db, sessions, user_id):
    from app.services.skill_catalog import SkillCatalog, SkillCatalogError

    catalog = SkillCatalog()
    scope = dict(user_id=user_id, project_id=assembly.project_id)
    terms = assembly.method_terms
    options = {}
    for key, term in terms.items():
        if 2 <= len(term) <= 300 and term.casefold() in assembly.query.casefold():
            options.setdefault(term.casefold(), []).append(key)
    choices = {}
    for term, keys in options.items():
        if len(keys) != 1:
            continue
        try:
            skill = catalog.resolve_for_execution(db=db, skill_key=keys[0], **scope)
        except SkillCatalogError:
            continue
        choices[term] = (skill.skill_key, skill.manifest_digest)
    if not choices:
        return None

    async def read(text):
        key, digest = choices[text.casefold()]
        with sessions() as session:
            try:
                method = catalog.resolve_for_execution(db=session, skill_key=key, **scope)
            except SkillCatalogError:
                return 0
        current = assembly.reference_methods
        if method.manifest_digest != digest or any(item.skill_key == key for item in current):
            return 0
        method = replace(method, activation_mode="automatic")
        if (any(item.output_contract and method.output_contract and item.output_contract != method.output_contract
                for item in current) or sum(len(item.final_answer_instructions) for item in [*current, method])
                > min(8000, assembly.runtime.budget.max_total_chars // 4)):
            return 0
        current.append(method)
        return 1

    return ContextReader("仅在回答时参考已点名的方法，不能授权或执行。focus 从以下原文名称选一个：" +
                         "、".join(choices)[:400], read, lambda value: value.casefold() in choices,
                         version=lambda value: choices[value.casefold()][1])


def method_guard(assembly, db, user_id, previous):
    """生成前和发布前重新解析已采用的说明，停用或升级后不能继续使用旧版。"""
    if not assembly.reference_methods:
        return previous
    from fastapi import HTTPException
    from app.services.skill_catalog import SkillCatalog, SkillCatalogError

    sessions = sessionmaker(bind=db.get_bind(), autoflush=False)
    methods, project_id = tuple(assembly.reference_methods), assembly.project_id

    async def verify():
        if previous:
            await previous()
        with sessions() as session:
            catalog = SkillCatalog()
            for method in methods:
                try:
                    live = catalog.resolve_for_execution(db=session, skill_key=method.skill_key,
                        user_id=user_id, project_id=project_id)
                except SkillCatalogError:
                    raise HTTPException(409, "参考方法已停用") from None
                if replace(live, activation_mode="automatic") != method:
                    raise HTTPException(409, "参考方法已变更")
    return verify
