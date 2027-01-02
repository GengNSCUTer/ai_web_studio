from __future__ import annotations

from dataclasses import dataclass, field
import time

from app.services.tools.catalog import ToolCatalog
from app.services.tools.file_intent import parse_file_intent, words
from app.services.tools.schemas import ToolDefinition
from app.services.tools.semantic_retrieval import ToolSemanticRetriever
from app.services.tools.file_edit_intent import edit_requested, preview_requested, approval_requested
from app.services.tools.action_guard import (
    FileActions, ToolActionGuard, artifact_requested, category_requested, external_tools_forbidden,
    tools_forbidden, web_forbidden,
)


@dataclass(frozen=True)
class ToolCandidate:
    definition: ToolDefinition
    score: float
    reasons: list[str] = field(default_factory=list)


class ToolCandidateSelector:
    """根据当前问题和有限追问线索筛选候选；不构造参数，也不授予权限。"""

    max_candidates = 6
    SEMANTIC_MIN = 0.35
    # 旧普通规划的补充排序信号。Auto 可按标识发现未命中的已授权工具。
    _HINTS = {
        "web_search": "今天 现在 查询 资料 总统 版本 政策 价格 实时".split(),
        "web_fetch": "阅读网页 读取网页 打开链接 链接内容".split(),
        "documentation": "库文档 next.js redis".split(),
        "weather": "台风 空气质量 冷不冷 热不热 明天 后天".split(),
        "map_route": "怎么走 要多久 途中".split(),
        "map_distance": "多少公里 更近 分别离".split(),
        "map_poi": "在哪 哪里 学校".split(),
        "map_geo": "行政区 区划".split(),
        "workspace_file": "工作区 项目文件 文件 文档 资料 附件 报告 代码 读取 查找 修改 编辑 替换 重构 diff 上传 读一下 读一读 翻一翻".split(),
        "agent_artifact": "导出 下载 docx markdown 产物 artifact".split(),
        "skill_resource": ("skill 资源", "skill 参考资料", "skill.md", "references/", "assets/"),
    }

    @classmethod
    def _category_hint(cls, category: str, query: str) -> bool:
        text = query.casefold()
        if any(hint in text for hint in cls._HINTS.get(category, ())):
            return True
        if category == "agent_artifact":
            return ("历史" in text or "之前" in text) and any(item in text for item in ("报告", "草稿", "结果"))
        return category_requested(category, query)

    @staticmethod
    def _skip(query):
        return tools_forbidden(query) or " ".join(query.casefold().strip("！!。. \t\r\n").split()) in {
            "谢谢", "谢谢你", "好的", "收到", "thanks", "thanks that is all", "thanks, that is all", "thank you", "ok"
        }

    def __init__(self, catalog: ToolCatalog | None = None, *, max_candidates: int | None = None,
                 semantic_retriever: ToolSemanticRetriever | None = None) -> None:
        self.catalog = catalog or ToolCatalog()
        self.semantic_retriever = semantic_retriever
        if max_candidates is not None:
            if isinstance(max_candidates, bool) or not isinstance(max_candidates, int) or max_candidates < 1:
                raise ValueError("候选工具数量必须是正整数。")
            self.max_candidates = max_candidates

    @staticmethod
    def _knowledge_only(query: str) -> bool:
        """知识库证据由上游提供，混合文件和产物任务保留本地能力。"""
        text = query.casefold()
        english = " " + " ".join(words(text)) + " "
        only_kb = any(term in english for term in (
            " only use the selected knowledge base ", " only use the knowledge base "))
        if not (only_kb or external_tools_forbidden(query) or any(marker in query for marker in (
                "仅知识库", "仅用知识库", "只用知识库", "只根据知识库", "仅根据知识库", "只查知识库", "仅查知识库"))):
            return False
        knowledge = only_kb or any(term in text for term in ("知识库", "论文库", "资料库", "已选择的资料"))
        intent = parse_file_intent(query)
        # 明确排除工作区文件时，禁令中的“工作区”不代表用户要求混合查阅。
        workspace = not intent.forbid_files and any(term in text for term in ("工作区", "项目文件", "workspace"))
        return (knowledge and not workspace and not intent.references and not artifact_requested(query)
                and not any(term in text for term in ("附件", "产物", "artifact", "attachment"))
                and not (only_kb and not intent.forbid_files and any(t in english for t in (" file ", " files "))))

    def _eligible(self, query: str, allowed_tool_keys: set[str] | None) -> list[ToolDefinition]:
        """公开目录先检查原请求和权限。Auto 另由执行器检查动作范围与参数。"""
        if tools_forbidden(query):
            return []
        forbid_files = parse_file_intent(query).forbid_files
        forbid_external = external_tools_forbidden(query)
        forbid_web = web_forbidden(query)
        preview = preview_requested(query)
        edit = edit_requested(query)
        actions = FileActions.for_request(query)
        sandbox = category_requested("sandbox", query)
        eligible = []
        for tool in self.catalog.list_definitions():
            if not tool.enabled_by_default or not self.catalog.visible_for_planning(tool.tool_key):
                continue
            if allowed_tool_keys is not None and tool.tool_key not in allowed_tool_keys:
                continue
            if forbid_external and (ToolActionGuard.is_network_tool(tool) or tool.external_network_side_effect):
                continue
            if forbid_web and (tool.external_network_side_effect or tool.category in {
                    "web_search", "web_fetch", "documentation", "github_read", "feishu_document"}):
                continue
            if (forbid_files and tool.category == "workspace_file") or (preview and not tool.read_only):
                continue
            if tool.private_artifact_output:
                if not actions.private_download:
                    continue
            elif tool.tool_key == "workspace.files.apply_edit":
                if not actions.workspace_edit:
                    continue
            elif not tool.read_only or tool.quality_contract.get("semantic_profile") in {"approval_draft", "file_revision"}:
                if not (edit or (tool.adapter_type == "sandbox" and sandbox)):
                    continue
            eligible.append(tool)
        return eligible

    def _rankable(self, query, allowed_tool_keys):
        definitions = self._eligible(query, allowed_tool_keys)
        if allowed_tool_keys is not None:
            return definitions
        # 未指定范围的普通规划不主动召回私有连接器。Auto 由动作检查限定可见范围。
        return [tool for tool in definitions
                if tool.category not in {"github_read", "feishu_document", "skill_resource"}
                or self._category_hint(tool.category, query)]

    @staticmethod
    def requested_keys(focus, visible):
        """显式发现只接受当前可见的完整标识，未知名称不能扩大范围。"""
        return list(dict.fromkeys(key.strip() for key in focus.split(",") if key.strip() in visible))

    @staticmethod
    def focused_tools(eligible, ranked, focus, remembered):
        """只在原请求已授权的范围内查找能力描述，补足普通召回的词表和粗排缺口。"""
        from app.services.tools.search_index import search_terms

        terms = set(search_terms(focus))
        order = {tool.tool_key: i for i, tool in enumerate(ranked)}
        matches = []
        best = (0, False)
        for tool in eligible:
            summary = " ".join((tool.tool_key, tool.display_name, tool.category, tool.description,
                                *tool.when_to_use))
            overlap = len(terms.intersection(search_terms(summary)))
            # 仅有类别通用词的命中不应挤掉完整描述。同分优先已有专用规则支持的候选。
            score = (overlap, tool.tool_key in order)
            if not overlap or score < best:
                continue
            if score > best:
                matches.clear()
                best = score
            matches.append(tool)
        seen = set(remembered)
        matches.sort(key=lambda tool: (tool.tool_key in seen, order.get(tool.tool_key, len(order))))
        return matches

    @classmethod
    def disclose(cls, eligible, ranked, *, focus):
        """只负责授权范围内的排序。最终披露规模由本轮消息和原生定义的实际开销决定。"""
        visible = {item.tool_key: item for item in eligible}
        requested = cls.requested_keys(focus, visible)
        keys = dict.fromkeys([*requested, *(tool.tool_key for tool in ranked if tool.tool_key in visible)])
        return ([visible[key] for key in keys],
                [ToolCatalog.discovery_summary(visible[key]) for key in sorted(visible.keys() - keys.keys())])

    async def select_async(self, *, query: str, enabled: bool,
                           allowed_tool_keys: set[str] | None = None,
                           recent_messages: list[object] | None = None,
                           auto: bool = False) -> tuple[list[ToolDefinition], dict]:
        """先硬过滤和有界粗召回，再精排；仅最终候选的Schema交给Planner。"""
        start = time.perf_counter()
        def rule_fallback(diagnostics):
            tools, trace = self.select(query=query, enabled=enabled, allowed_tool_keys=allowed_tool_keys,
                                       recent_messages=recent_messages, auto=auto)
            trace['retrieval'] = diagnostics
            return tools, trace
        if not enabled or self._skip(query):
            tools, trace = rule_fallback(dict(mode='skipped', elapsed_ms=0))
            trace['retrieval']['fallback_reason'] = trace['reason']
            return tools, trace
        if self._knowledge_only(query):
            return [], self._trace(query=query, candidates=[], reason="knowledge_context_only",
                                   allowed_tool_keys=allowed_tool_keys)
        definitions = self._rankable(query, allowed_tool_keys)
        if not definitions:
            tools, trace = rule_fallback(dict(mode='skipped', elapsed_ms=0))
            trace['retrieval']['fallback_reason'] = trace['reason']
            return tools, trace
        if self.semantic_retriever is None:
            return rule_fallback(dict(mode='rules', fallback_reason='semantic_not_configured', elapsed_ms=0))
        file_hint = self._file_hint(query=query, recent_messages=recent_messages or [])
        semantic_query = query
        if file_hint == 'recent_user_file_followup':
            for message in reversed((recent_messages or [])[-8:]):
                role = message.get('role') if isinstance(message, dict) else getattr(message, 'role', None)
                content = message.get('content') if isinstance(message, dict) else getattr(message, 'content', '')
                if role == 'user' and str(content).strip() != query.strip():
                    semantic_query = f'{str(content)[:600]}\n{query}'
                    break
        categories = {name for name in {tool.category for tool in definitions} if self._category_hint(name, query)}
        if file_hint:
            categories.add('workspace_file')
        semantic, diagnostics = await self.semantic_retriever.scores(query=semantic_query, definitions=definitions,
                                                                   categories=sorted(categories))
        if not semantic:
            return rule_fallback(diagnostics)
        # 即使索引有历史条目，也必须与本次硬过滤的集合求交，不让旧权限复活。
        by_key = {tool.tool_key: tool for tool in definitions}
        coarse_keys = diagnostics.get('coarse_tool_keys')
        if coarse_keys is None:
            coarse_keys = sorted(semantic, key=lambda key: (-semantic[key], key))[:30]
        coarse_keys = list(dict.fromkeys(key for key in coarse_keys if key in by_key))[:30]
        diagnostics['coarse_tool_keys'] = coarse_keys
        if not auto and allowed_tool_keys is not None and len(definitions) <= self.max_candidates:
            # 明确审核的小Skill保留全部已过滤能力；语义排序不能丢掉后续读取。
            tools, trace = self.select(query=query, enabled=enabled, allowed_tool_keys=allowed_tool_keys,
                recent_messages=recent_messages)
            return tools, {**trace, "retrieval": {**diagnostics, "explicit_skill_bounded":True}}
        pool = [by_key[key] for key in coarse_keys]
        scored = [self._score_tool(tool=tool, query=query, file_hint=file_hint,
                                  skill_scope=not auto and allowed_tool_keys is not None) for tool in pool]
        lexical = sorted((c for c in scored if c.score > 0), key=lambda c: (-c.score, c.definition.tool_key))
        rule_ranks = {c.definition.tool_key: rank for rank, c in enumerate(lexical, 1)}
        semantic_order = sorted((key for key, value in semantic.items() if value >= self.SEMANTIC_MIN),
                                key=lambda key: (-semantic[key], key))
        semantic_ranks = {key: rank for rank, key in enumerate(semantic_order, 1)}
        fused = []
        for candidate in scored:
            key = candidate.definition.tool_key
            # 文件名、明确类别和 Skill 是强规则；零散词命中不能压过真正语义命中。
            rule_weight = 2.0 if candidate.score >= 1.4 else 0.35
            score = (rule_weight/(60+rule_ranks[key]) if key in rule_ranks else 0)
            score += 1/(60+semantic_ranks[key]) if key in semantic_ranks else 0
            if score:
                fused.append(ToolCandidate(candidate.definition, score,
                    candidate.reasons + ([f'semantic_rank:{semantic_ranks[key]}'] if key in semantic_ranks else [])))
        fused.sort(key=lambda c: (-c.score, c.definition.tool_key))
        selected = fused if auto else fused[:self.max_candidates]
        if not selected:
            return rule_fallback({**diagnostics, 'fallback_reason': 'semantic_below_threshold'})
        result_trace = self._trace(query=query, candidates=selected, reason='ranked_by_rule_and_semantic_rrf',
                                   allowed_tool_keys=allowed_tool_keys)
        result_trace.update(selector='tool_candidate_selector_v4', retrieval=diagnostics,
                            stages={'catalog_count': len(self.catalog.list_definitions()),
                                    'eligible_count': len(definitions), 'coarse_count': len(pool),
                                    'reranked_count': len(scored), 'planner_count': len(selected)},
                            elapsed_ms=round((time.perf_counter()-start)*1000, 1))
        for item in result_trace['candidates']:
            item['semantic_score'] = round(semantic.get(item['tool_key'], 0), 4)
        return [candidate.definition for candidate in selected], result_trace

    def select(
        self,
        *,
        query: str,
        enabled: bool,
        allowed_tool_keys: set[str] | None = None,
        recent_messages: list[object] | None = None,
        auto: bool = False,
    ) -> tuple[list[ToolDefinition], dict]:
        definitions = self._rankable(query, allowed_tool_keys)
        if not enabled:
            return [], self._trace(
                query=query,
                candidates=[],
                reason="external_tools_disabled",
                allowed_tool_keys=allowed_tool_keys,
            )
        if self._skip(query):
            return [], self._trace(query=query, candidates=[], reason="user_requested_no_tools",
                                   allowed_tool_keys=allowed_tool_keys)
        if self._knowledge_only(query):
            return [], self._trace(query=query, candidates=[], reason="knowledge_context_only",
                                   allowed_tool_keys=allowed_tool_keys)
        if not definitions:
            return [], self._trace(
                query=query,
                candidates=[],
                reason="empty_allowed_catalog" if allowed_tool_keys is not None else "empty_catalog",
                allowed_tool_keys=allowed_tool_keys,
            )

        file_hint = self._file_hint(query=query, recent_messages=recent_messages or [])
        scored = [self._score_tool(tool=tool, query=query, file_hint=file_hint,
                                   skill_scope=not auto and allowed_tool_keys is not None) for tool in definitions]
        scored.sort(key=lambda candidate: (-candidate.score, candidate.definition.tool_key))

        # 不预留供应商席位。零分的能力仅通过目录按需发现。
        selected = [candidate for candidate in scored if candidate.score > 0]
        if not auto:
            selected = selected[:self.max_candidates]

        return [candidate.definition for candidate in selected], self._trace(
            query=query,
            candidates=selected,
            reason=(
                "ranked_within_explicit_skill_allowlist"
                if allowed_tool_keys is not None
                else "ranked_by_query_and_tool_metadata"
            ),
            allowed_tool_keys=allowed_tool_keys,
        )

    @classmethod
    def _file_hint(cls, *, query: str, recent_messages: list[object]) -> str | None:
        """仅用同会话最近用户消息补充明确追问，不扫描工具/助手输出。"""
        text = query[:2400]
        intent = parse_file_intent(text)
        if intent.forbid_files:
            return None
        if intent.references:
            return "current_file_name"
        if cls._category_hint("workspace_file", text):
            return "current_file_intent"
        if len(text) > 240 or not (
            any(term in text for term in "它 这份 那份 这个 那个 里面 其中 继续 上面 刚才 上述 这篇 那篇".split())
            or {"it", "that", "previous", "above"}.intersection(words(text))
        ):
            return None
        if any(cls._category_hint(name, text) for name in (
            "weather", "map_route", "map_distance", "map_poi", "map_geo"
        )) or (not web_forbidden(text) and cls._category_hint("web_search", text)):
            return None
        for message in reversed(recent_messages[-8:]):
            role = message.get("role") if isinstance(message, dict) else getattr(message, "role", None)
            content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
            if role != "user":
                continue
            previous = str(content or "")[:600].strip()
            if previous == query.strip():
                continue
            # 只查看最近一个不同的用户问题，不越过已经切换的话题。
            previous_intent = parse_file_intent(previous)
            if not previous_intent.forbid_files and (
                previous_intent.references or cls._category_hint("workspace_file", previous)
            ):
                return "recent_user_file_followup"
            break
        return None

    def _score_tool(self, *, tool: ToolDefinition, query: str, file_hint: str | None = None,
                    skill_scope: bool = False) -> ToolCandidate:
        score = 0.0
        reasons: list[str] = []
        if tool.adapter_type == "workspace_file":
            hints = tool.adapter.get("candidate_query_terms", [])
            if hints and not any(term.casefold() in query.casefold() for term in hints):
                # 专用处理能力应有相应的输入线索；下一轮发现文件类型后可从新焦点召回。
                return ToolCandidate(definition=tool, score=0.0, reasons=["specific_input_hint_absent"])
        if preview_requested(query) and tool.read_only and tool.quality_contract.get("semantic_profile") == "approval_draft":
            score += 2.0
            reasons.append("explicit_edit_preview")
        if approval_requested(query) and tool.tool_key == "workspace.files.apply_edit":
            # 明确申请审批时给实际审批能力保留位置，避免被同类别的一般只读能力挤出。
            score += 3.0
            reasons.append("explicit_file_approval_request")
        if skill_scope:
            score += .2
            reasons.append("explicit_skill_capability")
        # 编辑预览虽不落正文、标为 read_only，也不应被普通文件追问一并召回。
        # 使用已有结果合同类型判断，避免只对某个工具名称写特例。
        if tool.category == "workspace_file" and tool.quality_contract.get("semantic_profile") in {"approval_draft", "file_revision"} \
                and not edit_requested(query):
            return ToolCandidate(definition=tool, score=0.0, reasons=["file_edit_intent_absent"])

        if tool.host_access is not None:
            from app.services.tools.search_index import search_terms

            if tool.tool_key.casefold() in query.casefold():
                score += 3.0
                reasons.append("named_extension")
            else:
                description = " ".join((tool.display_name, tool.description, *tool.when_to_use))
                overlap = set(search_terms(query)).intersection(search_terms(description))
                if overlap:
                    score += min(1.5, len(overlap) * .3)
                    reasons.append("extension_description")
        category_match = self._category_hint(tool.category, query)
        if tool.category in {"web_search", "web_fetch", "documentation"}:
            if not skill_scope and not category_match:
                # 通用“读取/资料”等元数据不能挤掉文件任务的真正候选。
                return ToolCandidate(definition=tool, score=0.0, reasons=["public_lookup_intent_absent"])
            if skill_scope:
                # 用户已选 Skill 时保留其证据步骤，库定位后仍能继续查正文。
                score += 0.2
                reasons.append("explicit_skill_capability")
        if category_match:
            score += 1.4
            reasons.append(f"category_match:{tool.category}")
        if file_hint and tool.category == "workspace_file" and tool.read_only:
            score += 1.8
            reasons.append(f"file_hint:{file_hint}")
            # 明确文件名时优先搜索/读取，列表问题优先列表；其他文件工具仍按元数据匹配。
            if tool.tool_key in {"workspace.files.search", "workspace.files.read"}:
                score += 0.2
            if tool.tool_key == "workspace.files.list" and any(word in query for word in ("列出", "列一下", "有哪些", "都有什么")):
                score += 0.4

        haystack = " ".join(
            [
                tool.tool_key,
                tool.provider,
                tool.category,
                tool.display_name,
                tool.description,
                " ".join(tool.when_to_use),
            ]
        ).lower()
        query_terms = set(query.casefold().translate(str.maketrans("，,。；;?？", " " * 7)).split())
        stopwords = {"in", "it", "is", "to", "of", "the", "and", "or", "do", "me", "an", "this", "that", "will", "how", "from"}
        vocabulary = set(words(haystack))
        metadata_hits = sum(1 for term in query_terms - stopwords if len(term) >= 2 and (
            term in vocabulary if term.isascii() and term.isalpha() else term in haystack))
        if metadata_hits:
            score += min(metadata_hits * 0.25, 1.0)
            reasons.append(f"metadata_hits:{metadata_hits}")

        # 工具来自 MCP 或已启用，只证明可用，不给语义相关性加分。
        if tool.tool_key == "amap.maps.text_search" and any(term in query for term in ("服务区", "地点", "地址", "哪里", "在哪", "路上")):
            score += 0.25
            reasons.append("text_search_preferred_for_keyword_poi")
        if tool.tool_key == "amap.maps.around_search" and not any(term in query for term in ("附近", "周边", "周围", "半径")):
            score -= 0.2
            reasons.append("around_search_needs_center_location")
        # 只读和风险等级是权限属性，不能单独证明语义相关性。
        if tool.read_only:
            reasons.append("read_only")
        if tool.risk_level == "high":
            score -= 0.35
            reasons.append("high_risk_penalty")

        return ToolCandidate(definition=tool, score=round(score, 3), reasons=reasons)

    @staticmethod
    def _trace(
        *,
        query: str,
        candidates: list[ToolCandidate],
        reason: str,
        allowed_tool_keys: set[str] | None = None,
    ) -> dict:
        return {
            "type": "tool_candidate_selection",
            "selector": "tool_candidate_selector_v2",
            "reason": reason,
            "query_preview": query[:240],
            "selected_count": len(candidates),
            "scope": "explicit_skill" if allowed_tool_keys is not None else "catalog",
            "allowed_tool_keys": sorted(allowed_tool_keys) if allowed_tool_keys is not None else None,
            "candidates": [
                {
                    "tool_key": candidate.definition.tool_key,
                    "display_name": candidate.definition.display_name,
                    "category": candidate.definition.category,
                    "provider": candidate.definition.provider,
                    "source_type": candidate.definition.source_type,
                    "risk_level": candidate.definition.risk_level,
                    "read_only": candidate.definition.read_only,
                    "score": candidate.score,
                    "reasons": candidate.reasons,
                }
                for candidate in candidates
            ],
        }
