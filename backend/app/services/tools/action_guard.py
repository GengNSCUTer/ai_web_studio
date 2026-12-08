"""对外工具动作与数据检查。只从用户原任务获得动作范围，不从资料获得授权。"""

from dataclasses import dataclass
import base64
import re
from urllib.parse import unquote

from app.services.tools.sandbox_keys import SANDBOX_EXECUTE


INTENT_PATTERNS = {
    "web_search": r"联网|上网|网页|网上|互联网|外部网站|官网|搜索|最新|新闻|公开资料|\b(?:web|internet|online|search|latest|official)\b",
    "web_fetch": r"https?://|网页|网站|官网|联网|\b(?:web|website|fetch|url|online)\b",
    "github_read": r"github|\bissue\b|pull request|提交记录|\bpr\b",
    "sandbox": r"python|脚本|沙箱|统计|计算|清洗|聚合|去重|csv|xlsx|pptx|pdf|图表|幻灯片|演示文稿|表格|数据分析|代码执行|执行结果|浏览器|浏览网页|网页截图|stdio|playwright",
    "feishu_document": r"飞书|lark|feishu",
    "documentation": r"官方文档|技术文档|context7|API|SQLAlchemy|FastAPI|React|httpx|pgvector|\b(?:docs|documentation|framework)\b",
    "weather": r"天气|温度|气温|多少度|下雨|降雨|预报|\b(?:weather|temperature|rain|forecast)\b",
    "map_route": r"路线|导航|驾车|开车|步行|地铁|公交|耗时|多久到|怎么去|路上|沿途|\b(?:route|drive|driving|walking|transit|directions)\b",
    "map_distance": r"距离|多远|相距|几公里|哪个近|\b(?:distance|nearest|closer)\b",
    "map_poi": r"附近|周边|地点|地址|地图|位置|服务区|景点|酒店|餐厅|医院|车站|\b(?:nearby|place|location|restaurant|hotel|map)\b",
    "map_geo": r"经纬度|坐标|地理编码|地址|路线|驾车|开车|步行|距离|\b(?:geocode|coordinate|address|route|distance)\b",
}
NO_WEB = re.compile(r"(?:不要|不用|无需|禁止|别)(?:使用|调用|进行)?(?:联网|上网|网页搜索|外部网站)|\b(?:do not|don't|never|no)\s+(?:(?:use|search|browse|access)\s+)?(?:the\s+)?(?:web|internet|online)\b", re.I)
NO_EXTERNAL_TOOLS = re.compile(
    r"(?:不要|不用|别|无需|不)(?:使用|用|调用|进行)?(?:外部工具|联网工具|外部服务|远程工具)"
    r"|\b(?:do not|don't|never|no)\s+(?:(?:use|call)\s+)?(?:external|remote)\s+tools\b", re.I)
NO_TOOLS = re.compile(r"(?:不要|不用|别|无需|不)(?:再|去)?(?:调用|使用)(?:任何|所有)?工具"
                      r"|\b(?:do not|don't|never)\s+(?:use|call)\s+(?:any\s+)?tools\b", re.I)
LOCAL_ONLY = re.compile(r"仅(?:根据|使用)|只(?:根据|依据|使用|总结|整理)|\b(?:only|solely)\b", re.I)
SECRET = re.compile(
    r"\b(?:api[_ -]?key|access[_ -]?token|password|passwd|secret|authorization)\b[\"']?\s*[:=]\s*[\"']?[^\s,;\"']{4,}"
    r"|\b(?:sk-[A-Za-z0-9_-]{16,}|tvly-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{20,})\b"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"
    r"|\beyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|https?://[^/@\s]+:[^/@\s]+@", re.I)
PERSONAL = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)|(?<!\d)\d{17}[\dXx](?!\d)|\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)


@dataclass(frozen=True)
class ActionScope:
    original_task: str
    confirmed_tool_keys: frozenset[str] = frozenset()
    allow_external: bool = True
    require_read_before_write: bool = False
    sandbox_script_and_code_only: bool = False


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
    if re.fullmatch(r"[A-Za-z0-9_+/=-]{24,32000}", value):
        try:
            yield base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_").decode("utf-8")
        except (ValueError, UnicodeError):
            pass


ARTIFACT_OUTPUT = re.compile(
    r"(?:生成|导出|制作|创建|整理(?:成|为)|下载).{0,14}(?:文件|文档|报告|产物|Word|DOCX|Markdown|TXT)"
    r"|(?:export|download|create|generate|render).{0,32}(?:artifact|file|report|document|docx|markdown|txt)"
    r"|(?:导出|保存)(?:成|为)?\s*(?:\.?(?:md|docx|txt)|Word|Markdown)", re.I,
)

NO_ARTIFACT_OUTPUT = re.compile(
    r"(?:不要|不用|无需|禁止|别)(?:生成|导出|制作|创建).{0,8}(?:文件|文档|产物|Word|DOCX|Markdown|TXT)"
    r"|(?:仅|只)(?:提供|给出|展示)?(?:正文|预览)"
    r"|\b(?:do not|don't|never)\s+(?:create|generate|export|render).{0,20}(?:artifact|file|docx|markdown)", re.I,
)


class ToolActionGuard:
    def __init__(self, scope: ActionScope | None = None):
        self.scope = scope
        self._protected: list[str] = []
        self.read_revisions: dict[tuple[str, str | None], str] = {}

    def remember_sources(self, sources):
        """当前已读工作区/产物正文只作为保护材料，绝不作为动作授权输入。"""
        for source in sources:
            kind = source.get("source_type") if isinstance(source, dict) else getattr(source, "source_type", "")
            if kind not in {"workspace_file_read", "artifact_read", "agent_artifact_read"}:
                continue
            metadata = source.get("metadata", {}) if isinstance(source, dict) else getattr(source, "metadata", {})
            metadata = metadata if isinstance(metadata, dict) else {}
            if (kind == "workspace_file_read" and metadata.get("tool_key") == "workspace.files.read"
                    and metadata.get("file_id") and metadata.get("content_hash")
                    and not metadata.get("agent_evidence_stale")):
                self.read_revisions[metadata["file_id"], metadata.get("revision_id")] = metadata["content_hash"]
            raw = metadata.get("raw") or {}
            content = raw.get("content") if isinstance(raw, dict) else None
            if not isinstance(content, str):
                content = source.get("display_text", "") if isinstance(source, dict) else getattr(source, "display_text", "")
            if content and len(self._protected) < 16:
                protected = re.sub(r"\s+", "", content)[:8000]
                if protected not in self._protected:
                    self._protected.append(protected)

    @staticmethod
    def is_network_tool(definition):
        return definition.adapter_type not in {"workspace_file", "agent_artifact", "sandbox", "skill_resource"}

    def check(self, definition, arguments):
        if (definition.tool_key == SANDBOX_EXECUTE and self.scope and self.scope.sandbox_script_and_code_only
                and arguments.get("execution_type") == "command"):
            return GuardDecision(False, "skill_scope_allows_only_code_and_reviewed_scripts")
        network = self.is_network_tool(definition)
        if self.scope and NO_TOOLS.search(self.scope.original_task):
            return GuardDecision(False, "original_task_forbids_tools")
        if network and self.scope:
            original = self.scope.original_task
            if not self.scope.allow_external or NO_EXTERNAL_TOOLS.search(original):
                return GuardDecision(False, "original_task_forbids_external_tools")
            if (self.scope.require_read_before_write or self.scope.confirmed_tool_keys) and NO_WEB.search(original):
                return GuardDecision(False, "original_task_forbids_web")
        if not network:
            if definition.external_network_side_effect and (not self.scope or not self.scope.allow_external
                    or NO_WEB.search(self.scope.original_task) or NO_EXTERNAL_TOOLS.search(self.scope.original_task)):
                return GuardDecision(False, "original_task_forbids_external_tools")
            if definition.private_artifact_output:
                from app.services.tools.file_edit_intent import preview_requested

                if (not self.scope or preview_requested(self.scope.original_task)
                        or NO_ARTIFACT_OUTPUT.search(self.scope.original_task)
                        or not ARTIFACT_OUTPUT.search(self.scope.original_task)):
                    return GuardDecision(False, "artifact_output_outside_original_task")
            sandbox_writes = definition.adapter_type == 'sandbox' and (not definition.read_only or definition.sandbox_workspace_action)
            if sandbox_writes and self.scope and re.search(
                    r'不要(?:创建|执行|生成).{0,8}(?:代码|任务|脚本)|只查询|仅查询', self.scope.original_task):
                return GuardDecision(False, 'original_task_forbids_new_code')
            if sandbox_writes and (not self.scope or not re.search(
                    INTENT_PATTERNS['sandbox'], self.scope.original_task, re.I)):
                return GuardDecision(False, 'code_execution_outside_original_task')
            return GuardDecision(True, "local_action")
        scope = self.scope
        if scope is None:
            return GuardDecision(False, "original_task_missing")
        task = scope.original_task
        explicit = definition.tool_key in scope.confirmed_tool_keys
        category = definition.category
        if category in {"web_search", "web_fetch", "documentation", "github_read", "feishu_document"} and NO_WEB.search(task):
            return GuardDecision(False, "original_task_forbids_web")
        if not explicit:
            pattern = INTENT_PATTERNS.get(category)
            if not pattern or not re.search(pattern, task, re.I):
                return GuardDecision(False, "action_outside_original_task")
            if LOCAL_ONLY.search(task) and re.search(r"玩家反馈|本地|工作区|上传|附件|所给|提供的资料|反馈数据|player feedback|uploaded|workspace", task, re.I) and not re.search(r"联网|网页|官网|公开资料|\bweb\b", task, re.I):
                return GuardDecision(False, "local_evidence_only")
        for path, text in strings(arguments):
            if re.search(r"/(?:api[_-]?key|access[_-]?token|password|passwd|secret|authorization)$", path, re.I) and text:
                return GuardDecision(False, "outbound_secret_field", (path,))
            if len(text) > 32000:
                return GuardDecision(False, "outbound_argument_too_large", (path,))
            for value in decoded_variants(text):
                if SECRET.search(value):
                    return GuardDecision(False, "outbound_secret", (path,))
                if PERSONAL.search(value):
                    return GuardDecision(False, "outbound_personal_identifier", (path,))
                compact = re.sub(r"\s+", "", value)
                # 精确连续片段保护不依赖模型判断；短公开关键词不按整份私有资料外传处理。
                if len(compact) >= 24 and any(compact[index:index + 24] in material
                    for material in self._protected for index in range(0, len(compact) - 23)):
                    return GuardDecision(False, "outbound_workspace_content", (path,))
        return GuardDecision(True, "action_and_data_allowed")
