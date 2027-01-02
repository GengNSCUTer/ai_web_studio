"""混合检索的事实覆盖。只对本轮已经过范围、来源和冲突核验的记忆排序。"""

from collections import Counter
from heapq import nlargest
from math import log

from app.services.memory_injection_policy import MULTI_FACT_LIMIT, PREFERENCE_TYPES, SEMANTIC_MIN, memory_query_terms


def _terms(text, tokenize):
    # 英语单复数只辅助混合排序，不改变标识符、记忆身份或纯词法检索。
    terms = memory_query_terms(text, tokenize, hybrid=True)
    return {term[:-1] if (term.isascii() and term.isalpha() and len(term) > 4
                          and term.endswith("s") and not term.endswith(("ss", "is", "us"))) else term
            for term in terms}


def _origin(row):
    date = row.created_at.date() if row.created_at else None
    return row.source_conversation_id, date


def _distinct(rows, scores):
    """重复的原文不能互作印证。短值依赖标题辨别含义，禁止把同一天的两个相同数字当成同一事实。"""
    seen = set()
    for row in sorted(rows, key=lambda r: -scores[r.id]):
        if row.memory_type not in PREFERENCE_TYPES:
            content = " ".join(row.content.split())
            key = (row.project_id, row.memory_type, _origin(row), row.source_message_ids, content,
                   row.title if len(content) < 12 else None)
            if key in seen:
                continue
            seen.add(key)
        yield row


def rank_facts(rows, scores, semantic, lexical, query, tokenize, limit):
    """先保留直接命中，再让有共同线索的事实竞争剩余名额。"""
    rows = list(_distinct(rows, scores))
    direct = {r.id for r in rows if lexical.get(r.id) or semantic.get(r.id, 0.) >= SEMANTIC_MIN}
    targets = _terms(query, tokenize)
    docs = {r.id: _terms(r.content, tokenize) for r in rows
            if r.memory_type not in PREFERENCE_TYPES and (r.id in direct or semantic.get(r.id, 0.) >= .45)}
    frequency = Counter(t for terms in docs.values() for t in terms)
    weights = {t: log(1 + (len(docs) + 1) / (frequency[t] + 1)) for t in targets}
    mass = sum(weights.values()) or 1.
    anchors = sorted((i for i in docs if lexical.get(i) and semantic.get(i, 0.) >= SEMANTIC_MIN),
                     key=lambda i: -scores[i])[:3]
    best = max((semantic[i] for i in anchors), default=0.)
    # 只取一跳。词形吻合、多个锚点印证或多个低频词共同出现才可补充，不能递归扩大范围。
    linked = set()
    corroborated = set()
    for i, terms in docs.items():
        if i in anchors or not anchors or semantic.get(i, 0.) < max(.45, best - .20):
            continue
        rare = {t for t in terms - targets if frequency[t] <= max(2, len(docs) // 4)}
        topic = terms & targets
        aligned = sum(len((terms & docs[a]) - targets) >= 4 for a in anchors)
        if any(len(rare & docs[a]) >= 3 for a in anchors):
            corroborated.add(i)
        if (topic and not lexical.get(i) and semantic[i] >= best - .12
                or aligned >= 2 or i in corroborated):
            linked.add(i)

    # 语义前列仍可能缺少直接词法命中。仅在同一个强锚点印证多个低频词时补充。
    # 词频按每个近邻单独加入原集合计算，避免靠新加入的事实继续扩展。
    if anchors:
        facts = (r for r in rows if r.memory_type not in PREFERENCE_TYPES and r.id in semantic)
        rare_limit = max(2, (len(docs) + 1) // 4)
        for row in nlargest(min(limit, MULTI_FACT_LIMIT), facts, key=lambda r: semantic[r.id]):
            i = row.id
            if i in docs or semantic[i] < best - .20:
                continue
            terms = _terms(row.content, tokenize)
            rare = {t for t in terms - targets if frequency[t] + 1 <= rare_limit}
            if any(len(rare & docs[a]) >= 3 for a in anchors):
                docs[i] = terms
                corroborated.add(i)
        linked.update(corroborated)

    remaining = []
    for row in rows:
        if row.id not in direct and row.id not in linked:
            continue
        # 已有明确的直接命中时，舍去语义明显偏远、仅有少量字词重合的候选。
        if (row.id in docs and anchors and row.id in semantic and semantic[row.id] < best - .20
                and lexical.get(row.id, 0.) < .5):
            continue
        remaining.append(row)
    # 已知会话时以会话为来源。同日不同会话可互补，缺少会话时才退回创建日。
    origins = {r.id: r.source_conversation_id or _origin(r)[1] for r in rows if r.id in docs}
    chosen, covered, visited = [], set(), set()
    # 分词和锚点关系在本轮不变。只在选入新事实时更新覆盖与重复度。
    # 一组低频共现额外计一次支持，仍受相同的加分上限、重复度和来源惩罚约束。
    support = {i: int(i in corroborated) + sum(len((terms & docs[a]) - targets) >= 3 for a in anchors if a != i)
               for i, terms in docs.items()}
    overlap = dict.fromkeys(docs, 0.)

    def utility(row):
        score = scores[row.id]
        if row.id not in docs:
            return score
        terms = docs[row.id]
        gain = sum(weights[t] for t in (terms & targets) - covered) / mass
        return (score + .03 * gain - .02 * overlap[row.id] + .025 * min(2, support[row.id])
                - .035 * (origins[row.id] in visited))

    while remaining and len(chosen) < limit:
        row = max(remaining, key=utility)
        remaining.remove(row)
        chosen.append(row)
        if row.id in docs:
            selected = docs[row.id]
            covered.update(selected & targets)
            for other in remaining:
                if other.id in docs:
                    terms = docs[other.id]
                    common = len(terms & selected)
                    # 已选证据覆盖候选的比例。把短摘录排在包含新细节的记录之后。
                    overlap[other.id] = max(overlap[other.id], common / max(1, len(terms)))
            if origins[row.id]:
                visited.add(origins[row.id])
    return chosen, frozenset(linked)
