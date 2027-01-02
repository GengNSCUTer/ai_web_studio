"""对外工具动作与数据检查。只从用户原任务获得动作范围，不从资料获得授权。"""

from dataclasses import dataclass, replace
from functools import cached_property
import base64
from urllib.parse import unquote

from app.services.tools.schemas import HostAccess
from app.services.tools.sandbox_keys import SANDBOX_EXECUTE
from app.services.tools.file_scope import FileScope, resolve_file_scope
from app.services.tools.file_intent import parse_file_intent, words
from app.services.tools.sensitive_text import contains_personal, contains_secret, secret_field

# 仅供独立调用的动作范围校验和候选排序。工具结果不能扩大原任务的权限。
_CATEGORY_HINTS = {
    "web_search": "联网 上网 网页 网上 互联网 外部网站 官网 搜索 最新 新闻 公开资料 web internet online search latest official",
    "web_fetch": "http:// https:// 网页 网站 官网 联网 web website fetch url online",
    "github_read": "github issue 提交记录 pr",
    "sandbox": "python 脚本 沙箱 统计 计算 清洗 聚合 去重 csv xlsx pptx pdf 图表 幻灯片 演示文稿 表格 数据分析 代码执行 执行结果 浏览器 浏览网页 网页截图 stdio playwright",
    "feishu_document": "飞书 lark feishu",
    "documentation": "官方文档 技术文档 context7 api sqlalchemy fastapi react httpx pgvector docs documentation framework",
    "weather": "天气 温度 气温 多少度 下雨 降雨 预报 weather temperature rain forecast",
    "map_route": "路线 导航 驾车 开车 步行 地铁 公交 耗时 多久到 怎么去 路上 沿途 route drive driving walking transit directions",
    "map_distance": "距离 多远 相距 几公里 哪个近 distance nearest closer",
    "map_poi": "附近 周边 地点 地址 地图 位置 服务区 景点 酒店 餐厅 医院 车站 nearby place location restaurant hotel map",
    "map_geo": "经纬度 坐标 地理编码 地址 路线 驾车 开车 步行 距离 geocode coordinate address route distance",
}


def category_requested(category, text):
    lower = text.lower()
    if category == "github_read" and "pull request" in lower:
        return True
    vocab = set(words(lower))
    return any(term in vocab if term.isascii() and term.isalpha() else term in lower
               for term in _CATEGORY_HINTS.get(category, "").split())


def _denies(text, targets, english):
    value = "".join(text.lower().split())
    for neg in ("不", "不要", "不允许", "不用", "无需", "禁止", "严禁", "不得", "请勿", "勿", "别"):
        for tail in value.split(neg)[1:]:
            tail = tail.removeprefix("再").removeprefix("去")
            for verb in ("使用", "调用", "进行", "访问", "用", "连接"):
                if tail.startswith(verb):
                    tail = tail[len(verb):]
                    break
            if tail.removeprefix("任何").removeprefix("所有").startswith(targets):
                return True
    tokens = list(words(text.lower().replace("’", "'").replace("＇", "'").replace("don't", "not")))
    for i, word in enumerate(tokens):
        if word in ("not", "never", "no"):
            j = i + 1
            while j < len(tokens) and tokens[j] in ("use", "call", "browse", "access", "search", "the", "any"):
                j += 1
            if any(tokens[j:j+len(phrase)] == phrase for phrase in english):
                return True
    return False


def tools_forbidden(text):
    return _denies(text, ("工具",), (["tools"],))


def external_tools_forbidden(text):
    return _denies(text, ("外部工具", "联网工具", "外部服务", "远程工具", "mcp"),
                   (["external", "tools"], ["remote", "tools"]))


def web_forbidden(text):
    value = " ".join(text.lower().split())
    if any(term in value for term in ("禁网", "断网", "离线模式", "offline", "local only", "only local", "only use local")):
        return True
    for marker in ("只", "仅"):
        for tail in "".join(value.split()).split(marker)[1:]:
            for verb in ("允许", "使用", "根据", "依据", "基于", "限", "用", "从", "读", "看"):
                tail = tail.removeprefix(verb)
            if tail.startswith(("本地", "工作区文件", "项目文件", "所选资料", "已选文件", "附件", "内部资料", "上传的文件")):
                return True
    return _denies(text, ("联网", "上网", "网络", "网页搜索", "外部网站", "公开检索", "外发", "互联网", "外网", "在线", "online"),
                   (["web"], ["internet"], ["online"], ["network"]))


def artifact_requested(text):
    """仅供识别混合资料与只读接力的适用范围，不作为私有下载资格。"""
    for line in text.lower().splitlines():
        for verb in ("生成", "导出", "制作", "创建", "整理成", "整理为", "下载", "export", "download", "create", "generate", "render"):
            for tail in line.split(verb)[1:]:
                targets = ("artifact", "file", "report", "document", "docx", "markdown", "txt") if verb.isascii() else (
                    "文件", "文档", "报告", "产物", "word", "docx", "markdown", "txt")
                if any(0 <= tail.find(t) <= (32 if verb.isascii() else 14) for t in targets):
                    return True
        for verb in ("导出", "保存"):
            for tail in line.split(verb)[1:]:
                if tail.lstrip("成为 ").lstrip(".").startswith(("md", "docx", "txt", "word", "markdown")):
                    return True
    return False


@dataclass(frozen=True)
class FileActions:
    """本次原文给出的上限。目录、角色、工作区策略、文件版本及审批仍须独立核实。"""

    private_download: bool
    workspace_edit: bool

    @classmethod
    def for_request(cls, task):
        from app.services.tools.file_edit_intent import approval_requested, preview_only, preview_requested, write_forbidden, write_requested

        if not task.strip() or preview_only(task) or preview_requested(task):
            return cls(False, False)
        # 禁止写回或保存到工作区不限制当前聊天附件。这里只处理明确禁止交付文件的要求。
        no_download = _denies(task, ("导出", "下载", "提供下载", "提供附件", "附件", "生成文件", "生成附件", "生成下载"),
                              (["export"], ["download"], ["attachment"], ["generate", "a", "file"], ["create", "a", "file"]))
        edit = write_requested(task) and not write_forbidden(task, proposal=approval_requested(task))
        return cls(not no_download, edit)


def _local_only(task):
    value = task.lower()
    return (any(term in value for term in ("仅根据", "仅使用", "只根据", "只依据", "只使用", "只总结", "只整理", "only", "solely"))
            and any(term in value for term in ("玩家反馈", "本地", "工作区", "上传", "附件", "所给", "提供的资料", "反馈数据", "player feedback", "uploaded", "workspace"))
            and not any(term in value for term in ("联网", "网页", "官网", "公开资料", "web")))


@dataclass(frozen=True)
class ActionScope:
    original_task: str
    confirmed_tool_keys: frozenset[str] = frozenset()
    allow_external: bool = True
    require_read_before_write: bool = False
    sandbox_script_and_code_only: bool = False
    skill_key: str | None = None
    skill_release_id: str | None = None
    script_paths: tuple[str, ...] = ()
    research_scope: object | None = None
    file_scope: FileScope | None = None

    @cached_property
    def file_actions(self):
        return FileActions.for_request(self.original_task)


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str
    field_paths: tuple[str, ...] = ()


def strings(value, path=""):
    if isinstance(value, str):
        yield path or "/", value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield path or "/", str(value)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from strings(item, path + "/" + str(key).replace("~", "~0").replace("/", "~1"))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from strings(item, path + "/" + str(index))


def decoded_variants(text):
    """有界检查URL/JSON转义和常见base64，不能据此宣称覆盖所有编码外传。"""
    value = text[:32000]
    for _ in range(3):
        yield value
        decoded = unquote(value)
        if decoded == value:
            break
        value = decoded
    if len(value) >= 24 and value.isascii() and all(c.isalnum() or c in "_+/=-" for c in value):
        try:
            yield base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_").decode("utf-8")
        except (ValueError, UnicodeError):
            pass


class ToolActionGuard:
    def __init__(self, scope: ActionScope | None = None):
        if scope and scope.file_scope is None:
            # 独立调用不一定经过聊天图；仍执行原文禁令，名称限制由文件查询再次核对。
            files = resolve_file_scope(parse_file_intent(scope.original_task), db=None, user_id=None,
                                       project_id=None, constrain_targets=False)
            if files:
                scope = replace(scope, file_scope=files)
        self.scope = scope
        self.public_urls = {}
        self._protected: list[str] = []
        self._guidance: set[str] = set()
        self.read_revisions: dict[tuple[str, str | None], str] = {}

    def protect_guidance(self, instructions):
        """补充偏好不属于原任务的公开材料，短片段也不允许充当外发参数。"""
        task = "".join(self.scope.original_task.casefold().split())
        for instruction in instructions:
            text = "".join(instruction.casefold().split())
            width = min(4, len(text))
            if width:
                self._guidance.update(text[i:i + width] for i in range(len(text) - width + 1)
                                      if text[i:i + width] not in task)

    def remember_sources(self, sources):
        """当前已读工作区/产物正文只作为保护材料，绝不作为动作授权输入。"""
        from app.services.research_scope import SEARCH, safe_link
        for source in sources:
            if (self.scope and self.scope.research_scope and getattr(source, "provider", "") in {"exa", "tavily"}
                    and source.metadata.get("tool_key") in SEARCH and source.metadata.get("quality_status") == "valid"
                    and not source.metadata.get("agent_evidence_stale") and safe_link(source.url)):
                proof = getattr(source, "_checkpoint_access", None)
                if proof and proof.get("call") and proof["call"].tool_key == source.metadata["tool_key"]:
                    self.public_urls[source.url] = proof
            kind = source.get("source_type") if isinstance(source, dict) else getattr(source, "source_type", "")
            if kind not in {"workspace_file_read", "artifact_read", "agent_artifact_read"}:
                continue
            metadata = source.get("metadata", {}) if isinstance(source, dict) else getattr(source, "metadata", {})
            metadata = metadata if isinstance(metadata, dict) else {}
            if (kind == "workspace_file_read" and metadata.get("tool_key") == "workspace.files.read"
                    and getattr(source, "provider", "") == "workspace" and metadata.get("quality_status") == "valid"
                    and metadata.get("result_semantics", "evidence") == "evidence" and metadata.get("page_body_chars")
                    and all(isinstance(metadata.get(k), str) and metadata[k] for k in ("file_id", "revision_id", "content_hash"))
                    and not metadata.get("agent_evidence_stale")):
                self.read_revisions[metadata["file_id"], metadata.get("revision_id")] = metadata["content_hash"]
            raw = metadata.get("raw") or {}
            content = raw.get("content") if isinstance(raw, dict) else None
            if not isinstance(content, str):
                content = source.get("display_text", "") if isinstance(source, dict) else getattr(source, "display_text", "")
            if content and len(self._protected) < 16:
                protected = "".join(content.split())[:8000]
                if protected not in self._protected:
                    self._protected.append(protected)

    @staticmethod
    def is_network_tool(definition):
        if definition.host_access is HostAccess.LOCAL_READ:
            return False
        return definition.adapter_type not in {"local_calculation", "workspace_file", "agent_artifact", "sandbox", "skill_resource"}

    def outside_files(self, definition, arguments):
        files = self.scope.file_scope if self.scope else None
        return bool(files and definition.adapter_type in {"workspace_file", "sandbox"}
                    and ((definition.adapter_type == "workspace_file" and files.ids.allow == frozenset())
                         or not files.permits(arguments)))

    def check(self, definition, arguments):
        if (definition.tool_key == SANDBOX_EXECUTE and self.scope and self.scope.sandbox_script_and_code_only
                and arguments.get("execution_type") == "command"):
            return GuardDecision(False, "skill_scope_allows_only_code_and_reviewed_scripts")
        if definition.tool_key == SANDBOX_EXECUTE and arguments.get("execution_type") == "script":
            if (not self.scope or not self.scope.skill_release_id or arguments.get("skill_key") != self.scope.skill_key
                    or arguments.get("script_path") not in self.scope.script_paths):
                return GuardDecision(False, "skill_script_scope_mismatch")
        if self.outside_files(definition, arguments):
            return GuardDecision(False, "outside_original_files")
        if definition.host_access is not None:
            if not self.scope or not self.scope.original_task.strip():
                return GuardDecision(False, "original_task_missing")
            if self.scope.skill_key and definition.tool_key not in self.scope.confirmed_tool_keys:
                return GuardDecision(False, "outside_skill_scope")
            if _denies(self.scope.original_task, (definition.tool_key.lower(),), (list(words(definition.tool_key)),)):
                return GuardDecision(False, "original_task_forbids_tool")
        network = self.is_network_tool(definition)
        if self._guidance and (network or definition.external_network_side_effect):
            for path, text in strings(arguments):
                for value in decoded_variants(text):
                    compact = "".join(value.casefold().split())
                    if any(compact[i:i + size] in self._guidance for size in range(1, 5)
                           for i in range(len(compact) - size + 1)):
                        return GuardDecision(False, "outbound_goal_guidance", (path,))
        research = self.scope.research_scope if self.scope else None
        if research and not research.allows(definition.tool_key):
            return GuardDecision(False, "outside_research_scope")
        if self.scope and tools_forbidden(self.scope.original_task):
            return GuardDecision(False, "original_task_forbids_tools")
        if network and self.scope:
            original = self.scope.original_task
            if not self.scope.allow_external or external_tools_forbidden(original):
                return GuardDecision(False, "original_task_forbids_external_tools")
            if web_forbidden(original):
                return GuardDecision(False, "original_task_forbids_web")
        if definition.tool_key == 'workspace.files.apply_edit':
            if not self.scope or not self.scope.file_actions.workspace_edit:
                return GuardDecision(False, 'original_task_forbids_write')
        if not network:
            if definition.external_network_side_effect and (not self.scope or not self.scope.allow_external
                    or web_forbidden(self.scope.original_task) or external_tools_forbidden(self.scope.original_task)):
                return GuardDecision(False, "original_task_forbids_external_tools")
            if definition.private_artifact_output:
                if not self.scope or not self.scope.file_actions.private_download:
                    return GuardDecision(False, "artifact_output_outside_original_task")
                return GuardDecision(True, "private_download")
            sandbox_writes = definition.adapter_type == 'sandbox' and (not definition.read_only or definition.sandbox_workspace_action)
            if sandbox_writes and self.scope and (any(
                    s in self.scope.original_task for s in ("只查询", "仅查询"))
                    or _denies(self.scope.original_task, ("创建", "执行", "生成"), ())):
                return GuardDecision(False, 'original_task_forbids_new_code')
            if sandbox_writes and (not self.scope or not category_requested("sandbox", self.scope.original_task)):
                return GuardDecision(False, 'code_execution_outside_original_task')
            return GuardDecision(True, "local_action")
        scope = self.scope
        if scope is None:
            return GuardDecision(False, "original_task_missing")
        task = scope.original_task
        from app.services.research_scope import RESEARCH_KEYS, forbids_network
        explicit = definition.tool_key in scope.confirmed_tool_keys
        if research and definition.tool_key in RESEARCH_KEYS:
            if forbids_network(task) or (arguments and not research.arguments_ok(definition.tool_key, arguments, self.public_urls)):
                return GuardDecision(False, "unapproved_public_topic_or_url")
            explicit = True
        category = definition.category
        if category in {"web_search", "web_fetch", "documentation", "github_read", "feishu_document"} and web_forbidden(task):
            return GuardDecision(False, "original_task_forbids_web")
        if not explicit:
            if definition.host_access is HostAccess.NETWORK_READ or not category_requested(category, task):
                return GuardDecision(False, "action_outside_original_task")
            if _local_only(task):
                return GuardDecision(False, "local_evidence_only")
        for path, text in strings(arguments):
            if secret_field(path.rsplit("/", 1)[-1]) and text:
                return GuardDecision(False, "outbound_secret_field", (path,))
            if len(text) > 32000:
                return GuardDecision(False, "outbound_argument_too_large", (path,))
            for value in decoded_variants(text):
                if contains_secret(value):
                    return GuardDecision(False, "outbound_secret", (path,))
                if contains_personal(value):
                    return GuardDecision(False, "outbound_personal_identifier", (path,))
                compact = "".join(value.split())
                # 精确连续片段保护不依赖模型判断；短公开关键词不按整份私有资料外传处理。
                if len(compact) >= 24 and any(compact[index:index + 24] in material
                    for material in self._protected for index in range(0, len(compact) - 23)):
                    return GuardDecision(False, "outbound_workspace_content", (path,))
        return GuardDecision(True, "action_and_data_allowed")
