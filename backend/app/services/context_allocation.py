"""按层分配正文预算，消息外壳和最终成本由治理服务渲染、核算。"""
from __future__ import annotations

from functools import lru_cache

from app.services.attachment_context_service import AttachmentContextService
from app.services.evidence_context import EvidenceSection


def _shares(capacity, needs):
    """小需求先满足，整数余量按首选顺序分配。"""
    remaining = max(0, capacity)
    result = {}
    for key in sorted(needs, key=needs.get):
        share, extra = divmod(remaining, len(needs) - len(result))
        if needs[key] > share:
            pending = [item for item in needs if item not in result]
            result.update({item: share + int(i < extra) for i, item in enumerate(pending)})
            break
        result[key] = needs[key]
        remaining -= needs[key]
    return result


def _fit(section, chars, tokens, count):
    text = section["text"]

    def accepts(value):
        return len(value) <= chars and count(value) <= tokens

    if chars <= 0 or tokens <= 0:
        return None
    if accepts(text):
        return section
    evidence = section.get("_evidence_section")
    if isinstance(evidence, EvidenceSection):
        if not evidence.units:
            # 完整状态已由上方 accepts 返回，不能裁出含义相反的半句话。
            return None
        kept = evidence.fit(lambda item: accepts(item.render()))
        if kept.units and accepts(kept.render()):
            return {**section, "text": kept.render(), "_evidence_section": kept}
        return None
    chunks = section.get("_attachment_chunks")
    if chunks:
        # 上游已按文件排版，选择前恢复相关性顺序。保留原始引导语和换行。
        rendered = "\n\n".join(chunk.render() for chunk in chunks).rstrip()
        if not text.rstrip().endswith(rendered):
            return None
        prefix = text.rstrip().removesuffix(rendered)
        ranked = sorted(chunks, key=lambda chunk: -chunk.score)
        selected = AttachmentContextService._select_chunks(
            chunks=ranked, max_chars=chars - len(prefix), max_tokens=tokens - count(prefix),
            count_tokens=count, query=section.get("_attachment_query") or "")
        if not selected or (len(selected) == 1 and len(selected[0].text.strip()) < 16 and selected[0] not in chunks):
            return None
        value = prefix + "\n\n".join(chunk.render() for chunk in selected)
        if accepts(value):
            return {**section, "text": value, "_attachment_chunks": selected}
        return None

    low, high = 0, min(len(text), chars)
    # 从小前缀指数扩展，避免在小 token 预算下多次编码整份文档。
    limit = high
    high = min(limit, max(32, tokens * 2))
    while accepts(text[:high]):
        low = high
        if high == limit:
            break
        high = min(limit, high * 2)
    while low < high:
        mid = (low + high + 1) // 2
        if accepts(text[:mid]):
            low = mid
        else:
            high = mid - 1
    memory = section["layer"] in {"long_term_memory", "memory_behavior"}
    if memory:
        # 只在下一条记忆之前断开，保留上一条的所有续行。
        low = text.rfind("\n- ", 0, low + 3)
        if low < 0 or not any(line.startswith("- ") for line in text[:low].splitlines()):
            return None
    value = text[:low].rstrip()
    if section["layer"] == "attachment_context" and "\n" in text:
        if len(value.partition("\n")[2].strip()) < 16:
            return None
    if (memory or len(value.strip()) >= 16) and accepts(value):
        return {**section, "text": value}
    return None


def allocate(sections, remaining, count_tokens):
    """remaining 接收候选层，返回完整渲染后的剩余字符和 token。"""
    # 原始无条目状态（超时、等待或拒绝）不可与裁完条目的空证据混淆。
    fixed = {}
    for key, item in sections.items():
        evidence = item.get("_evidence_section")
        if isinstance(evidence, EvidenceSection) and not evidence.units and evidence.intro.strip():
            candidate = {**fixed, key: item}
            if min(remaining(candidate)) >= 0:
                fixed = candidate
    pending = {key: value for key, value in sections.items() if key not in fixed}
    count = lru_cache(maxsize=128)(count_tokens)
    allocated = _allocate_pending(pending, lambda kept: remaining({**fixed, **kept}), count)
    return {**fixed, **allocated}


def _allocate_pending(sections, remaining, count):
    sizes = {key: len(item["text"]) for key, item in sections.items()}
    costs = {key: count(item["text"]) for key, item in sections.items()}
    active = list(sections)
    while active:
        # 先用单字符占位计入标题、资料前言、分隔符和消息成本。
        chars, tokens = remaining({key: {"text": "x"} for key in active})
        chars += len(active)
        tokens += len(active) * count("x")
        kept = {}
        for _ in range(4):
            char_limits = _shares(chars, {key: sizes[key] for key in active})
            token_limits = _shares(tokens, {key: costs[key] for key in active})
            kept = {key: value for key in active if (value := _fit(
                sections[key], char_limits[key], token_limits[key], count))}
            dc, dt = remaining(kept)
            if dc >= 0 and dt >= 0:
                break
            # tokenizer 在正文边界可能合并或拆分 token。
            chars += min(0, dc)
            tokens += min(0, dt)
        if dc < 0 or dt < 0 or active[0] not in kept:
            if len(active) > 1:
                # 先回收未能完整保留的大层，避免尾部的小需求随之被挤掉。
                partial = [key for key in active[1:] if kept.get(key) is not sections[key]]
                active.remove(partial[-1] if partial else active[-1])
                continue
            # 首选单独也放不下（如不可拆分的整条记忆），尝试后续层。
            active = list(sections)[list(sections).index(active[0]) + 1:]
            continue
        # 整条记忆、证据边界、字符与 token 密度差异均可能释放配额。
        # 用实际余量再扩展，始终保留其他层已取得的内容。
        growing = [key for key in active if len(kept.get(key, {}).get("text", "")) < sizes[key]]
        # 先均分，第二轮把不可再分的尾差按优先顺序回填。
        passes = [(key, len(growing) - i) for i, key in enumerate(growing)]
        for key, divisor in passes + [(key, 1) for key in growing]:
            if dc <= 0 or dt <= 0:
                break
            old = kept.get(key, {}).get("text", "")
            if len(old) == sizes[key]:
                continue
            extra_chars, extra_tokens = dc // divisor, dt // divisor
            for _ in range(3):
                value = _fit(sections[key], len(old) + extra_chars, count(old) + extra_tokens, count)
                if not value or len(value["text"]) <= len(old):
                    break
                candidate = {**kept, key: value}
                left_chars, left_tokens = remaining(candidate)
                if left_chars >= 0 and left_tokens >= 0:
                    kept, dc, dt = candidate, left_chars, left_tokens
                    break
                extra_chars += min(0, left_chars)
                extra_tokens += min(0, left_tokens)
        return kept
    return {}
