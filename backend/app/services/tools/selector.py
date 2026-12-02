from __future__ import annotations

import re
from dataclasses import dataclass, field
import time

from app.services.tools.catalog import ToolCatalog
from app.services.tools.schemas import ToolDefinition
from app.services.tools.semantic_retrieval import ToolSemanticRetriever
from app.services.tools.file_edit_intent import edit_requested, preview_requested, approval_requested
from app.services.tools.action_guard import ARTIFACT_OUTPUT, INTENT_PATTERNS, NO_EXTERNAL_TOOLS, NO_TOOLS


@dataclass(frozen=True)
class ToolCandidate:
    definition: ToolDefinition
    score: float
    reasons: list[str] = field(default_factory=list)


class ToolCandidateSelector:
    """根据当前问题和有限追问线索筛选候选；不构造参数，也不授予权限。"""

    max_candidates = 6
    # 文件名只是召回线索，不能直接作为已授权路径或文件 ID。
    FILE_NAME_PATTERN = re.compile(
        r"[^\s/\\<>\"'`，。；！？:：]{1,100}\.(?:md|txt|pdf|docx?|xlsx?|csv|jsonl?|ya?ml|"
        r"toml|xml|html?|py|java|js|jsx|ts|tsx|log)(?=$|[\s，。；！？,;!?：:）)\]】\"'`])",
        re.I,
    )
    FILE_ORAL_PATTERN = re.compile(r"(?:上传|附件|读一下|读一读|翻一翻)")
    FILE_LIST_PATTERN = re.compile(r"(?:列出|列一下|有哪些|都有什么).{0,16}(?:文件|文档|附件)")
    FILE_EDIT_PATTERN = re.compile(r"(?:修改|编辑|替换|重构|diff|补丁|写入|改成|更改)|\b(?:edit|modify|replace|rewrite|patch|write)\b", re.I)
    FOLLOWUP_PATTERN = re.compile(r"(?:它|这份|那份|这个|那个|里面|其中|继续|上面|刚才|上述|这篇|那篇)|\b(?:it|that|previous|above)\b", re.I)
    FILE_EXCLUSION_PATTERN = re.compile(
        r"(?:不要|不用|别|无需|不)(?:使用|用|读取|读|查看|搜索|访问|检查)?(?:本地|工作区|项目)?(?:文件|文档)"
        # 只能跨越明确的连接词，不能把“只读文件，不联网”跨标点/否定匹配成仅联网。
        r"|(?:只|仅)(?:(?:允许|使用|进行|通过|根据|依据|基于|访问|搜索|查询|从|在|用)\s*){0,2}(?:联网|网上|网页|官网)"
        r"|\b(?:do not|don't|never|no)\s+(?:(?:access|read|use|search)\s+)?(?:local|workspace)\s+files\b", re.I
    )
    WEB_EXCLUSION_PATTERN = re.compile(r"(?:不要|不用|别|无需|不)(?:使用|用|进行)?(?:联网|上网|网页搜索|网络搜索)|\b(?:do not|don't|never|no)\s+(?:(?:use|search|browse|access)\s+)?(?:the\s+)?(?:web|internet|online)\b", re.I)
    EXTERNAL_TOOL_EXCLUSION_PATTERN = NO_EXTERNAL_TOOLS
    KNOWLEDGE_ONLY_PATTERN = re.compile(r"(?:知识库|论文库|资料库|已选择的.{0,12}(?:库|资料))", re.I)
    NO_TOOL_PATTERN = NO_TOOLS
    SMALLTALK_PATTERN = re.compile(r"\s*(?:谢谢(?:你)?|好的|收到|thanks(?:,? that is all)?|thank you|ok)[！!。.\s]*", re.I)
    SEMANTIC_MIN = 0.35

    CATEGORY_PATTERNS: dict[str, re.Pattern[str]] = {
        "web_search": re.compile(r"(最新|今天|现在|新闻|官网|搜索|查询|资料|总统|版本|政策|价格|实时)"),
        "web_fetch": re.compile(r"https?://|网页正文|阅读网页|读取网页|打开链接|链接内容", re.I),
        "documentation": re.compile(r"(官方文档|技术文档|库文档|API文档|context7|sqlalchemy|fastapi|react|next\.js|redis|pgvector)", re.I),
        "weather": re.compile(r"(天气|气温|温度|下雨|降雨|台风|空气质量|冷不冷|热不热|明天|后天)"),
        "map_route": re.compile(r"(路线|怎么去|怎么走|导航|驾车|开车|步行|地铁|公交|多久到|开车多久|要多久|耗时|预计耗时|路上|沿途|途中)"),
        "map_distance": re.compile(r"(多远|相距|距离|几公里|多少公里|哪个近|更近|分别离|离.+远)"),
        "map_poi": re.compile(r"(附近|周边|位置|地址|在哪|哪里|地图|服务区|景点|酒店|餐厅|医院|学校|车站)"),
        "map_geo": re.compile(r"(经纬度|坐标|地理编码|行政区|区划|地址解析)"),
        "workspace_file": re.compile(r"(工作区|项目文件|文件|文档|资料|附件|报告|代码|读取|查找|修改|编辑|替换|重构|diff)"),
        "agent_artifact": re.compile(r"导出|下载|docx|markdown|产物|历史.{0,8}(?:报告|草稿|结果)|之前.{0,8}(?:报告|草稿)|artifact", re.I),
        "sandbox": re.compile(INTENT_PATTERNS["sandbox"], re.I),
        "github_read": re.compile(INTENT_PATTERNS["github_read"], re.I),
        "feishu_document": re.compile(INTENT_PATTERNS["feishu_document"], re.I),
        "skill_resource": re.compile(r"Skill (?:资源|参考资料)|SKILL\.md|references/|assets/", re.I),
    }

    def __init__(self, catalog: ToolCatalog | None = None, *, max_candidates: int | None = None,
                 semantic_retriever: ToolSemanticRetriever | None = None) -> None:
        self.catalog = catalog or ToolCatalog()
        self.semantic_retriever = semantic_retriever
        if max_candidates is not None:
            if isinstance(max_candidates, bool) or not isinstance(max_candidates, int) or max_candidates < 1:
                raise ValueError("候选工具数量必须是正整数。")
            self.max_candidates = max_candidates

    @classmethod
    def _edit_intent(cls, query: str) -> bool:
        return edit_requested(query)

    @classmethod
    def _knowledge_only(cls, query: str) -> bool:
        """仅知识库证据请求不再走Tool目录；混合工作区/产物任务保留本地能力。"""
        return bool(cls.KNOWLEDGE_ONLY_PATTERN.search(query) and cls.EXTERNAL_TOOL_EXCLUSION_PATTERN.search(query)
                    and not cls.FILE_NAME_PATTERN.search(query) and not ARTIFACT_OUTPUT.search(query)
                    and not re.search(r'工作区|附件|项目文件|产物|artifact|workspace', query, re.I))

    def _eligible(self, query: str, allowed_tool_keys: set[str] | None) -> list[ToolDefinition]:
        """两路召回共用前置范围，语义排名不能复活被排除的工具。"""
        return [tool for tool in self.catalog.list_definitions()
            if tool.enabled_by_default and (allowed_tool_keys is None or tool.tool_key in allowed_tool_keys)
            and not (tool.category in {'web_search', 'web_fetch', 'documentation', 'github_read', 'feishu_document'}
                     and (self.WEB_EXCLUSION_PATTERN.search(query) or self.EXTERNAL_TOOL_EXCLUSION_PATTERN.search(query)))
            and not (self.EXTERNAL_TOOL_EXCLUSION_PATTERN.search(query)
                     and tool.adapter_type not in {'workspace_file', 'agent_artifact', 'sandbox', 'skill_resource'})
            and not (allowed_tool_keys is None and tool.category in {'github_read', 'feishu_document', 'skill_resource'}
                     and not self.CATEGORY_PATTERNS[tool.category].search(query))
            and not (tool.category == 'workspace_file' and self.FILE_EXCLUSION_PATTERN.search(query))
            and not (preview_requested(query) and not tool.read_only)
            and not ((not tool.read_only or tool.quality_contract.get('semantic_profile') in {'approval_draft', 'file_revision'})
                     and not (self._edit_intent(query)
                         or (tool.tool_key == "agent.artifacts.render" and (
                             ARTIFACT_OUTPUT.search(query) or (allowed_tool_keys and tool.tool_key in allowed_tool_keys)))
                         or (tool.adapter_type == 'sandbox'
                         and self.CATEGORY_PATTERNS['sandbox'].search(query))))]

    async def select_async(self, *, query: str, enabled: bool,
                           allowed_tool_keys: set[str] | None = None,
                           recent_messages: list[object] | None = None) -> tuple[list[ToolDefinition], dict]:
        """先硬过滤和有界粗召回，再精排；仅最终候选的Schema交给Planner。"""
        start = time.perf_counter()
        def rule_fallback(diagnostics):
            tools, trace = self.select(query=query, enabled=enabled, allowed_tool_keys=allowed_tool_keys,
                                       recent_messages=recent_messages)
            trace['retrieval'] = diagnostics
            return tools, trace
        if not enabled or self.NO_TOOL_PATTERN.search(query) or self.SMALLTALK_PATTERN.fullmatch(query):
            tools, trace = rule_fallback(dict(mode='skipped', elapsed_ms=0))
            trace['retrieval']['fallback_reason'] = trace['reason']
            return tools, trace
        if self._knowledge_only(query):
            return [], self._trace(query=query, candidates=[], reason="knowledge_context_only",
                                   allowed_tool_keys=allowed_tool_keys)
        definitions = self._eligible(query, allowed_tool_keys)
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
        categories = {name for name, pattern in self.CATEGORY_PATTERNS.items() if pattern.search(query)}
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
        web = by_key.get('web.tavily.search')
        if web and web.tool_key not in coarse_keys:
            coarse_keys = coarse_keys[:29] + [web.tool_key]
        diagnostics['coarse_tool_keys'] = coarse_keys
        if allowed_tool_keys is not None and len(definitions) <= self.max_candidates:
            # 明确审核的小Skill保留全部已过滤能力；语义排序不能丢掉后续读取。
            tools, trace = self.select(query=query, enabled=enabled, allowed_tool_keys=allowed_tool_keys,
                recent_messages=recent_messages)
            return tools, {**trace, "retrieval": {**diagnostics, "explicit_skill_bounded":True}}
        pool = [by_key[key] for key in coarse_keys]
        scored = [self._score_tool(tool=tool, query=query, file_hint=file_hint,
                                  skill_scope=allowed_tool_keys is not None) for tool in pool]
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
        capacity = self.max_candidates - int(web is not None)
        selected = []
        # 不为类别多样性强塞无关工具：搜索→读取、库定位→查正文可以同类共存。
        for candidate in fused:
            tool = candidate.definition
            if len(selected) >= capacity:
                break
            if tool.tool_key == 'web.tavily.search' or (
                web and allowed_tool_keys is None and tool.category == 'web_search'
            ):
                continue
            selected.append(candidate)
        if web:
            selected.append(ToolCandidate(web, 0.0, ['web_search_fallback']))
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
    ) -> tuple[list[ToolDefinition], dict]:
        definitions = self._eligible(query, allowed_tool_keys)
        if not enabled:
            return [], self._trace(
                query=query,
                candidates=[],
                reason="external_tools_disabled",
                allowed_tool_keys=allowed_tool_keys,
            )
        if self.NO_TOOL_PATTERN.search(query) or self.SMALLTALK_PATTERN.fullmatch(query):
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
                                   skill_scope=allowed_tool_keys is not None) for tool in definitions]
        scored.sort(key=lambda candidate: (-candidate.score, candidate.definition.tool_key))

        # 先固定专业工具容量，再保留联网兜底；满额后不得先添加再截断。
        web_fallback = self.catalog.get_or_none("web.tavily.search")
        reserve_web_slot = bool(
            web_fallback
            and any(tool.tool_key == web_fallback.tool_key for tool in definitions)
        )
        # 普通任务保留一个搜索兜底，避免新增搜索服务挤占专业工具候选。
        # 用户显式选 Skill 时，由该 Skill 的范围决定是否提供多个搜索工具。
        def is_reserved_search(candidate: ToolCandidate) -> bool:
            return candidate.definition.tool_key == "web.tavily.search" or bool(
                reserve_web_slot and allowed_tool_keys is None
                and candidate.definition.category == "web_search"
            )

        specialized_budget = max(0, self.max_candidates - int(reserve_web_slot))
        selected: list[ToolCandidate] = []
        seen: set[str] = set()
        seen_categories: set[str] = set()
        for candidate in scored:
            if len(selected) >= specialized_budget:
                break
            if candidate.score <= 0 or is_reserved_search(candidate):
                continue
            if candidate.definition.category in seen_categories:
                continue
            selected.append(candidate)
            seen.add(candidate.definition.tool_key)
            seen_categories.add(candidate.definition.category)
        for candidate in scored:
            if len(selected) >= specialized_budget:
                break
            if (
                candidate.score <= 0
                or candidate.definition.tool_key in seen
                or is_reserved_search(candidate)
            ):
                continue
            selected.append(candidate)
            seen.add(candidate.definition.tool_key)

        # 兜底只进入候选，不代表一定调用；Planner 可以返回无需工具。
        if reserve_web_slot and web_fallback:
            web_score = next(
                (candidate.score for candidate in scored if candidate.definition.tool_key == web_fallback.tool_key),
                0.35,
            )
            selected.append(
                ToolCandidate(
                    definition=web_fallback,
                    score=max(web_score, 0.35),
                    reasons=["web_search_fallback"],
                )
            )
            seen.add(web_fallback.tool_key)

        # 无联网工具的目录只暴露一个低风险只读兜底。
        if not selected:
            fallback = next(
                (tool for tool in definitions if tool.read_only and tool.risk_level != "high"),
                None,
            )
            selected = (
                [ToolCandidate(definition=fallback, score=0.2, reasons=["generic_enabled_tool"])]
                if fallback
                else []
            )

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
        if cls.FILE_EXCLUSION_PATTERN.search(text):
            return None
        if cls.FILE_NAME_PATTERN.search(text):
            return "current_file_name"
        if cls.CATEGORY_PATTERNS["workspace_file"].search(text) or cls.FILE_ORAL_PATTERN.search(text):
            return "current_file_intent"
        if len(text) > 240 or not cls.FOLLOWUP_PATTERN.search(text):
            return None
        # 当前问题有明确的新领域时，不让旧文件话题污染召回。
        # “别联网”是禁止项，不能被当成切换到联网话题而丢失文件追问线索。
        topic_text = cls.WEB_EXCLUSION_PATTERN.sub("", text)
        if any(cls.CATEGORY_PATTERNS[name].search(topic_text) for name in (
            "weather", "map_route", "map_distance", "map_poi", "map_geo"
        )) or re.search(r"(?:联网|网上|网页|官网|新闻)", topic_text):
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
            if not cls.FILE_EXCLUSION_PATTERN.search(previous) and (
                cls.FILE_NAME_PATTERN.search(previous)
                or cls.CATEGORY_PATTERNS["workspace_file"].search(previous)
                or cls.FILE_ORAL_PATTERN.search(previous)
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
        if tool.private_artifact_output and ARTIFACT_OUTPUT.search(query):
            score += 3.0
            reasons.append("explicit_artifact_output")
        if skill_scope:
            score += .2
            reasons.append("explicit_skill_capability")
        # 编辑预览虽不落正文、标为 read_only，也不应被普通文件追问一并召回。
        # 使用已有结果合同类型判断，避免只对某个工具名称写特例。
        if tool.category == "workspace_file" and tool.quality_contract.get("semantic_profile") in {"approval_draft", "file_revision"} \
                and not self._edit_intent(query):
            return ToolCandidate(definition=tool, score=0.0, reasons=["file_edit_intent_absent"])

        category_pattern = self.CATEGORY_PATTERNS.get(tool.category)
        if tool.category in {"web_search", "web_fetch", "documentation"}:
            if not skill_scope and category_pattern and not category_pattern.search(query):
                # 通用“读取/资料”等元数据不能挤掉文件任务的真正候选。
                return ToolCandidate(definition=tool, score=0.0, reasons=["public_lookup_intent_absent"])
            if skill_scope:
                # 用户已选 Skill 时保留其证据步骤，库定位后仍能继续查正文。
                score += 0.2
                reasons.append("explicit_skill_capability")
        if category_pattern and category_pattern.search(query) and not (
            tool.category == "workspace_file" and self.FILE_EXCLUSION_PATTERN.search(query)
        ):
            score += 1.4
            reasons.append(f"category_match:{tool.category}")
        if file_hint and tool.category == "workspace_file" and tool.read_only:
            score += 1.8
            reasons.append(f"file_hint:{file_hint}")
            # 明确文件名时优先搜索/读取，列表问题优先列表；其他文件工具仍按元数据匹配。
            if tool.tool_key in {"workspace.files.search", "workspace.files.read"}:
                score += 0.2
            if tool.tool_key == "workspace.files.list" and self.FILE_LIST_PATTERN.search(query):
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
        query_terms = [term for term in re.split(r"\s+|，|,|。|；|;|\?|？", query.lower()) if len(term) >= 2]
        stopwords = {'in', 'it', 'is', 'to', 'of', 'the', 'and', 'or', 'do', 'me', 'a', 'an', 'this', 'that', 'will', 'how', 'from'}
        metadata_hits = sum(1 for term in set(query_terms) if term not in stopwords and (
            bool(re.search(r'\b'+re.escape(term)+r'\b', haystack)) if re.fullmatch(r'[a-z]+', term) else term in haystack))
        if metadata_hits:
            score += min(metadata_hits * 0.25, 1.0)
            reasons.append(f"metadata_hits:{metadata_hits}")

        # 工具来自 MCP 或已启用，只证明可用，不给语义相关性加分。
        if tool.tool_key == "amap.maps.text_search" and re.search(r"(服务区|地点|地址|哪里|在哪|路上)", query):
            score += 0.25
            reasons.append("text_search_preferred_for_keyword_poi")
        if tool.tool_key == "amap.maps.around_search" and not re.search(r"(附近|周边|周围|半径)", query):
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
