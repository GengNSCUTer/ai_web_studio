"""线上引用标签审计；不判断证据是否在语义上支持结论。"""

from app.services.evidence_markup import backtick_runs, citation_spans, fenced_lines


def is_smalltalk_query(query):
    greeting = (query or "").lstrip().casefold()
    end = len(greeting)
    while end and (greeting[end - 1].isspace() or greeting[end - 1] in "！!。.,，"):
        end -= 1
    return greeting[:end] in {"你好", "您好", "谢谢", "多谢", "再见", "hi", "hello", "thanks", "thank you"}


def _is_refusal(text):
    """只有完整的资料不足声明才能豁免引用，额外结论仍需接受审计。"""
    if text.endswith(("。", ".", "!", "！")):
        text = text[:-1]
    if text.startswith("抱歉"):
        text = text[2:].lstrip("，,。 \t\r\n")
    for prefix in ("现有", "当前", "提供的", "所给"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if not text.startswith(("资料", "证据", "信息")):
        return False
    statement, comma, detail = text[2:].replace("，", ",").partition(",")
    if statement not in ("不足", "不充分", "缺失", "未提供"):
        return False
    if not comma:
        return True
    detail = detail.lstrip()
    if not detail.startswith(("无法", "不能")):
        return False
    action = detail[2:].removeprefix("据此")
    if not action.startswith(("回答", "确定", "核实")):
        return False
    subject = action[2:]
    for prefix in ("该", "这个", "上述"):
        if subject.startswith(prefix):
            subject = subject[len(prefix):]
            break
    return subject in ("", "问题", "结论", "事实")


def without_markdown_code(text):
    """忽略代码示例，行内代码只在同一段落内用等长反引号闭合。"""
    parts, paragraph = [], []
    for line, opened_at, _ in fenced_lines(text):
        if opened_at is None and line.strip(" \t\r\n"):
            paragraph.append(line)
        else:
            parts.append(_without_inline_code("".join(paragraph)))
            paragraph.clear()
            parts.append(line if opened_at is None else "\n")
    parts.append(_without_inline_code("".join(paragraph)))
    return "".join(parts).rstrip("\n")


def _without_inline_code(paragraph):
    """按完整反引号串匹配，不能把双反引号的一部分当作单反引号。"""
    runs = list(backtick_runs(paragraph))
    following, latest = {}, {}
    for index in range(len(runs) - 1, -1, -1):
        size = runs[index][1] - runs[index][0]
        following[index] = latest.get(size)
        latest[size] = index
    kept, cursor, index = [], 0, 0
    while index < len(runs):
        start = runs[index][0]
        backslashes, position = 0, start - 1
        while position >= 0 and paragraph[position] == "\\":
            backslashes += 1
            position -= 1
        closing = following[index]
        if backslashes % 2 or closing is None:
            index += 1
            continue
        kept.append(paragraph[cursor:start])
        cursor = runs[closing][1]
        index = closing + 1
    kept.append(paragraph[cursor:])
    return "".join(kept)


def citation_labels(text):
    return list(dict.fromkeys(label for _, _, label in citation_spans(without_markdown_code(text), answer=True)))


def audit_answer_citations(answer, *, sources, generation_status="done", smalltalk=False, known_labels=()):
    """对每次终态强制审计标签，生成状态与引用质量分开保存。"""
    available = {source["citation_label"] for source in sources
        if source.get("used_in_prompt") is True and (source.get("metadata") or {}).get("citation_scope") == "final_prompt"
        and (source.get("metadata") or {}).get("citation_body_chars", 0) > 0 and source.get("citation_label")}
    known = {source["citation_label"] for source in sources if source.get("citation_label")} | set(known_labels)
    labels = citation_labels(answer)
    unknown = [label for label in labels if label not in known]
    excluded = [label for label in labels if label in known and label not in available]
    prose = without_markdown_code(answer).strip()
    refusal = _is_refusal(prose)
    missing = bool(available and prose and not labels and not refusal and not smalltalk)
    reasons = (["unknown_citation"] if unknown else []) + (["source_not_in_final_prompt"] if excluded else [])
    if missing:
        reasons.append("missing_citation")
    if known and not available and prose and not refusal and not smalltalk and not labels:
        reasons.append("no_injected_evidence")
    if generation_status != "done":
        status = "incomplete"
        reasons.append("generation_incomplete")
    elif reasons:
        status = "needs_review"
    elif not labels and (not available or not prose or refusal or smalltalk):
        status = "not_applicable"
    else:
        status = "passed"
    return {"version": 1, "status": status, "support_checked": False,
        "cited_labels": labels, "available_labels": sorted(available),
        "unknown_labels": unknown, "excluded_labels": excluded, "missing_citation": missing,
        "reasons": reasons}
