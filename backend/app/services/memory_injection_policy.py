"""判断本轮是否读取记忆，以及候选与当前任务是否相关。"""

import re
from dataclasses import dataclass

from app.services.memory_extraction_policy import redact_source, requests_no_persistence
from app.services.memory_policy import lifetime, memory_identity, normalize, requested_response_language


SEMANTIC_MIN = .55
QUERY_LIMIT = 3
MULTI_FACT_LIMIT = 5
RECALL_LIMIT = 8
PREFERENCE_TYPES = ("profile", "instruction")
MEMORY_REFERENCE_TITLE = "长期记忆"
BEHAVIOR_REFERENCE_TITLE = "已启用的回答偏好"
BEHAVIOR_HEADER = "遵循下列已启用的回答偏好，本轮明确要求和平台规则优先。"
BEHAVIOR_VALUES = {
    ("response_language", "zh"): "使用中文回答。",
    ("response_language", "en"): "使用英文回答。",
    ("code_comments", "zh_detailed"): "代码示例使用详细的中文注释。",
}
_COMMENT_PREFERENCE = re.compile(
    r"(?:所有|以后(?:的)?|今后(?:的)?|默认)?(?:代码示例|代码样例|示例代码|代码)(?:中|里)?(?:都)?"
    r"(?:需要|应当|应该|要|请|须|使用|包含|加上|添加|写上)*详细(?:的)?中文注释[。.!！]?",
)
_CODE_TASK = re.compile(
    r"^\s*(?:请\s*|帮我\s*)?(?:实现|编写|写(?:一个|一段|个|段|代码|程序|脚本|函数)|重构)"
    r"|(?:生成|修改|修复|补全|优化).{0,30}(?:代码|函数|脚本|程序|类|模块|SQL)"
    r"|(?:给出|提供|举(?:一个)?)(?:.{0,20})(?:代码|程序|脚本).{0,6}(?:示例|样例|例子)"
    r"|^\s*(?:please\s+)?(?:implement|refactor)\b"
    r"|\b(?:write|generate|fix|modify).{0,35}\b(?:code|script|function|class|program|query)\b"
    r"|\b(?:give|provide|show)(?:.{0,35})code (?:example|sample)\b", re.I)
_COMMENT_OVERRIDE = re.compile(
    r"(?:不用|不要|别|无需|禁止|无须|无需添加|去掉|删除)(?:.{0,12})注释"
    r"|(?:注释(?:请|要|须|使用|用|写成|保持|改成|简短|简洁)|(?:英文|英语|简短|简洁|简要|最少|少量)注释)"
    r"|\b(?:no|without|omit|remove|brief|short|minimal|english)\s+(?:code\s+)?comments?\b|\bcomments?\s+(?:in|must|should)\b", re.I)

_SOCIAL = re.compile(r"你好|您好|嗨|哈喽|早上好|晚上好|谢谢(?:你|了)?|多谢|好的|收到|明白了|再见|"
                     r"hi|hello|hey|thanks|thank you|ok(?:ay)?|got it|bye", re.I)
_OPT_OUT = re.compile(
    r"(?:^|[，。；！？,;!?\n])\s*(?:请\s*)?(?:(?:本轮|这轮|这次|此次|本次|这一轮)\s*)?"
    r"(?:请\s*)?(?:不要|不用|无需|别|禁止)(?:使用|参考|调用|读取|检索|注入|用)?(?:我的|已有的|已保存的)?"
    r"(?:长期记忆|记忆)(?=$|[，。；！？,;!?.\s]|(?:来|辅助)?(?:回答|作答|生成))|"
    r"(?:^|[.,;!?\n])\s*(?:please\s+)?(?:do not|don't|never)\s+(?:use|retrieve|read)\s+"
    r"(?:(?:my|saved|long-term)\s+)*memor(?:y|ies)\b", re.I)
_RECALL_PREFERENCES = re.compile(
    r"(?:你)?(?:还)?(?:记得|记住了|保存了)(?:我|我的)(?:有)?(?:哪些|什么|多少)(?:个)?(?:偏好|习惯|长期指令|回答要求)(?:吗)?|"
    r"(?:列出|查看|告诉我)(?:你)?(?:已)?(?:记录|记得|保存)(?:的)?(?:我|我的)?(?:哪些)?(?:偏好|习惯|长期指令)|"
    r"what (?:preferences|habits) do you remember about me|what do you remember about my preferences", re.I)
_FOLLOW_UP = re.compile(r"上次|之前|前几次|上一(?:个|轮)?会话|另一个会话|原来的|之前说的|"
                        r"last time|previous chat|earlier conversation|other chat", re.I)
_CONTINUATION = re.compile(
    r"(?:请\s*)?(?:(?:那\s*)?(?:它|这个|那个|这|那)呢|"
    r"(?:继续|接着)(?:(?:说|讲)(?:下去|说)?|(?:刚才|前面|上面)的(?:方案|思路|话题))?|"
    r"(?:再)?(?:展开|详细)(?:说说|讲讲|说明(?:一下)?|解释(?:一下)?|一点|一些)?)"
    r"|(?:please )?(?:tell me more(?: about (?:it|that|this))?|go on|continue|carry on|"
    r"(?:could you )?elaborate(?: on (?:it|that|this))?|what about (?:it|that|this))(?:,? please)?", re.I)
_DEFINITION = re.compile(
    r"(?:请问\s*)?什么是\s*(.+)|(?:请问\s*)?(.+?)\s*(?:是什么|(?:是)?怎么工作的)"
    r"|(?:请\s*)?(?:解释|讲解)(?:一下)?\s*(.+)"
    r"|(?:what is|what are|define|(?:please )?explain)\s+(.+)", re.I)
_PRINCIPLE = re.compile(
    r"(?:请问\s*)?(.+?)\s*(?:的)?工作原理是什么"
    r"|(?:请\s*)?(?:解释|讲解)(?:一下)?\s*(.+?)\s*(?:的)?工作原理"
    r"|how (?:does|do)\s+(.+?)\s+work"
    r"|(?:please )?explain\s+(?:how\s+(.+?)\s+works?|(?:the\s+)?(?:working\s+)?principle\s+of\s+(.+))", re.I)
# 英文术语接中文概念词时限制修饰范围，避免把实体的具体属性当成定义。
_CONCEPT_TOPIC = re.compile(
    r"(?:[\u4e00-\u9fff ]*|[a-z][a-z0-9]*\s*)(?:算法|协议|定理|定律|效应|模型|结构|语法|(?:[一二三四五六七八九十\d]+次)?握手)"
    r"|(?:[a-z0-9 -]+ )?(?:algorithms?|protocols?|theorems?|laws?|effects?|models?|data structures?|hash tables?|trees?|handshakes?)", re.I)
_SINGLE_TERM = re.compile(r"[a-z][a-z0-9]*", re.I)
_HAN = re.compile(r"[\u4e00-\u9fff]")
_SHORT_TOPIC = re.compile(r"[a-z\u4e00-\u9fff][a-z0-9\u4e00-\u9fff]*(?:[ -][a-z0-9\u4e00-\u9fff]+){0,5}", re.I)
_CONTEXTUAL_TOPIC = re.compile(
    r"的|我|你|咱|它|这个|那个|上述|刚才|项目|团队|内部|业务|线上|默认|当前|实例|配置|版本|参数|端口|"
    r"[和与或](?=\s)|\s[和与或]|并且|并给|并用|再给|顺便|同时|以及|代码|实现|对比|回答|怎么|什么|"
    r"\b(?:i|my|our|your|their|its|it|this|that|the|current|default|project|internal|production|instance|"
    r"config(?:uration)?|settings?|versions?|ports?|and|or|then|with|code|implement|write|compare|how|what|which)\b", re.I)
_LANGUAGE_ONLY = re.compile(
    r"(?:(?:本轮|这次|本次|这轮)\s*)?(?:请\s*)?(?:用|使用|以)\s*(?:中文|汉语|英文|英语)\s*(?:来)?(?:回答|回复|作答|输出)"
    r"|(?:please )?(?:answer|respond|reply) in (?:chinese|english)", re.I)
_LANGUAGE_TOPIC = re.compile(r"(?:回答|回复|输出|默认)(?:用什么|用哪种|的)?语言|什么语言(?:回答|回复)|"
                             r"response language|answer language", re.I)
_GENERIC_TERMS = frozenset("这个 那个 我的 我们 你的 你们 之前 现在 什么 怎么 如何 一下 是否 项目 使用 采用 回答 回复 介绍 解释 请问 about this that your with from which what please explain the you".split())
_ENGLISH_FUNCTION_WORDS = frozenset(
    "my our me we us it its they their them he she his her an and for of in on at to by as or is are was were be been "
    "do does did have has had can could would should will how when where who why many much".split())


@dataclass(frozen=True)
class MemoryReadDecision:
    mode: str
    reason: str
    query: str


def is_memory_continuation(query: str) -> bool:
    """识别没有新主题或额外要求的指代续问，供上下文组装判断。"""
    return bool(_CONTINUATION.fullmatch(normalize(query).rstrip(" 。！!?？.")))


def _is_general_knowledge_question(query: str) -> bool:
    text = normalize(query).rstrip(" 。！!?？.")
    if not text or len(text) > 120 or len(query.strip().splitlines()) != 1 or _CODE_TASK.search(text):
        return False
    clauses = re.split(r"[。！？.!?，,；;]+\s*", text, maxsplit=1)
    if len(clauses) == 2 and (not _LANGUAGE_ONLY.fullmatch(clauses[1]) or not requested_response_language(query)):
        return False
    question = clauses[0].rstrip()
    principle = _PRINCIPLE.fullmatch(question)
    match = principle or _DEFINITION.fullmatch(question)
    if not match:
        return False
    topic = next(group for group in match.groups() if group is not None).strip()
    without_article = topic[4:] if topic.lower().startswith("the ") else topic
    concept = bool(_CONCEPT_TOPIC.fullmatch(without_article))
    if concept:
        topic = without_article
    # 英文 how ... work 也常询问业务流程，未形成明确概念的词组继续正常召回。
    return (len(topic) <= 60 and bool(_SHORT_TOPIC.fullmatch(topic)) and not _CONTEXTUAL_TOPIC.search(topic)
            and (concept or bool(_SINGLE_TERM.fullmatch(topic)) or (principle is not None and bool(_HAN.search(topic)))))


def memory_opt_out(query: str) -> bool:
    # 只归一化记忆的时间修饰语，保留原文分句和否定词边界。
    for when in ("之前", "以前", "过去", "先前"):
        if when not in query:
            continue
        for suffix in ("的", "保存的"):
            for noun in ("长期记忆", "记忆"):
                phrase = when + suffix + noun
                query = query.replace("我" + phrase, "我的" + noun).replace(phrase, noun)
    return bool(_OPT_OUT.search(query))


def _asks_for_preferences(text: str) -> bool:
    if _RECALL_PREFERENCES.fullmatch(text):
        return True
    # 不把“请记住我的回答偏好”等保存指令解释成查阅。
    if not text.endswith("吗"):
        return False
    question = text[:-1].removeprefix("你").removeprefix("还")
    for verb in ("记得", "记住了", "保存了"):
        if question.startswith(verb + "我的"):
            subject = question.removeprefix(verb + "我的")
            return subject in ("偏好", "回复偏好", "回答偏好", "习惯", "长期指令", "回答要求")
    return False


def decide_memory_read(query: str, *, enabled: bool = True, prior_user_text: str = "") -> MemoryReadDecision:
    if not enabled:
        return MemoryReadDecision("disabled", "memory_disabled", "")
    text = normalize(query)
    if not text:
        return MemoryReadDecision("skipped", "empty_query", "")
    if memory_opt_out(query):
        return MemoryReadDecision("skipped", "user_opt_out", "")
    compact = text.strip(" \t。！!?？,.，~～")
    if _SOCIAL.fullmatch(compact):
        return MemoryReadDecision("skipped", "social_only", "")
    if _asks_for_preferences(compact):
        return MemoryReadDecision("explicit_recall", "user_requested_preferences", text)
    if _FOLLOW_UP.search(text):
        if len(text) <= 80:
            prior = normalize(prior_user_text)
            # 先检查完整原文，避免截断漏掉退出指令或跨行的隐私内容。
            if (prior and prior != text and not memory_opt_out(prior_user_text)
                    and not requests_no_persistence(prior_user_text)
                    and redact_source(prior_user_text) == prior_user_text):
                return MemoryReadDecision("relevant", "contextual_follow_up", f"{text}\n{prior[:400]}")
    elif not is_memory_continuation(text) and _is_general_knowledge_question(query):
        return MemoryReadDecision("behavior_only", "general_knowledge", text)
    return MemoryReadDecision("relevant", "query_relevance", text)


def lexical_evidence(memory, query: str, terms_for, query_terms=None) -> float:
    """过滤泛词，只接受明确主题或足够的词法证据。"""
    title = normalize(memory.title).lower()
    text = query.lower()
    if (memory.memory_type in PREFERENCE_TYPES
            and memory_identity(memory.memory_type, memory.title, memory.content).key == "response_language"
            and _LANGUAGE_TOPIC.search(text)):
        return 1.0
    terms = query_terms if query_terms is not None else terms_for(text) - _GENERIC_TERMS
    overlap = terms & terms_for(f"{title}\n{memory.content}")
    if not overlap:
        return 0.
    score = len(overlap) / len(terms)
    if title and title not in _GENERIC_TERMS and title in text:
        return max(score, .5)
    technical_term = any(re.fullmatch(r"[a-z0-9_]{3,}", term) for term in overlap)
    if score >= .12 and (len(overlap) >= 2 or len(terms) <= 2 or technical_term):
        return score
    return 0.


def memory_query_terms(query, terms_for, *, hybrid=False):
    terms = terms_for(query) - _GENERIC_TERMS
    return terms - _ENGLISH_FUNCTION_WORDS if hybrid else terms


def behavior_preference(memory):
    if memory.memory_type not in PREFERENCE_TYPES or lifetime(memory.title, memory.content) == "turn":
        return None
    identity = memory_identity(memory.memory_type, memory.title, memory.content)
    if identity.structured and identity.key == "response_language":
        return identity.key, identity.value
    if _COMMENT_PREFERENCE.fullmatch(normalize(memory.content)):
        return "code_comments", "zh_detailed"
    return None


def applicable_behavior_keys(turn_query):
    text = normalize(turn_query)
    keys = []
    if not requested_response_language(text):
        keys.append("response_language")
    if _CODE_TASK.search(text) and not _COMMENT_OVERRIDE.search(text):
        keys.append("code_comments")
    return keys
