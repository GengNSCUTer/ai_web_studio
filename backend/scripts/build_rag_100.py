"""独立资料库验收共用的题型配额、材料抽样和原文核验。"""

import re

QUOTAS = {"fact": 20, "mechanism": 20, "synthesis": 20, "comparison": 12,
          "procedure": 10, "numeric_condition": 8, "limitation": 5, "no_answer": 5}
TYPES = {"fact": "事实定位：明确实体/定义/组成，非作者年份目录",
         "mechanism": "机制解释：为什么/怎样起作用，明确因果",
         "synthesis": "多证据综合：至少两个不同块共同支持，不能只是同一句重复",
         "comparison": "比较辨析：区别/适用边界，两个对象都要有证据，可跨文档",
         "procedure": "步骤与应用：依照原文的流程/命令/场景，不添加书外方案",
         "numeric_condition": "数值与条件：原文的实验设置/阈值/公式/复杂度/限制条件，禁止编造",
         "limitation": "局限与纠错：纠正错误前提或解释原文适用边界，不能把相关工作缺点归给本方法",
         "no_answer": "无答案：本库没有所问的特定项目/未来实际数据，应该说明资料不足"}


def validate_cases(cases, slots, source):
    """机械校验逐字证据与不同块数量；语义支持需单独判断。"""
    if len(cases) != len(slots):
        raise ValueError("题目数量与固定槽位不符")
    indexed = {c.get("slot"): c for c in cases}
    if set(indexed) != {s["slot"] for s in slots}:
        raise ValueError("题目槽位缺失或重复")
    result = []
    for slot in slots:
        c = indexed[slot["slot"]]
        if c.get("question_type") != slot["question_type"] or not re.search(r"[\u4e00-\u9fff]", c.get("query", "")):
            raise ValueError("题型不符或不是中文问题")
        claims = c.get("expected_answer_claims")
        if not isinstance(claims, list) or not claims or not all(isinstance(v, str) and v.strip() for v in claims):
            raise ValueError(f"{slot['slot']}缺少答案要点")
        selectors = []
        seen = set()
        for e in c.get("evidence", []):
            if isinstance(e.get("source_index"), int) and isinstance(e.get("quote_index"), int):
                material = slot["materials"][e["source_index"]] if 0 <= e["source_index"] < len(slot["materials"]) else None
                if material and 0 <= e["quote_index"] < len(material["quotes"]):
                    e = dict(document_file=material["document_file"],chunk_index=material["chunk_index"],
                             quote=material["quotes"][e["quote_index"]])
            key = (e.get("document_file"), e.get("chunk_index"))
            quote = e.get("quote", "")
            if key in source and isinstance(quote, str) and len(quote) >= 12 and quote not in source[key]:
                # PDF 换行空白允许归一匹配，但最终保存实际原文，不能修补词语或数字。
                compact = re.sub(r"\s+", "", quote)
                match = re.search(r"\s*".join(re.escape(c) for c in compact), source[key]) if compact else None
                if match:
                    quote = match.group(0)
            if key not in source or not isinstance(quote, str) or len(quote) < 12 or quote not in source[key]:
                raise ValueError(f"引文不符：{key} quote={str(quote)[:160]}，请逐字复制该块，不跨块拼接")
            if key not in seen:
                selectors.append(dict(document_file=key[0], chunk_index=key[1], contains=quote))
                seen.add(key)
        if len(seen) < (2 if c["question_type"] == "synthesis" else 1):
            raise ValueError(f"{slot['slot']}的{c['question_type']}需足够不同块，实际evidence={c.get('evidence')}")
        result.append(dict(case_id=slot["slot"], query=c["query"].strip(), answerable=True,
            question_type=c["question_type"], expected_answer_claims=claims,
            expected_chunk_selectors=selectors, tags=[c["question_type"], "source-first-100"],
            difficulty="hard" if c["question_type"] in {"synthesis", "comparison"} else "medium"))
    if len({c["query"] for c in result}) != len(result):
        raise ValueError("批内问题重复")
    return result


def make_batches(corpus, documents):
    """固定分布并均匀取正文窗口，按顺序轮换来源，不以检索得分选择段落。"""
    remaining = {k: v for k, v in QUOTAS.items() if k != "no_answer"}
    slots = []
    while any(remaining.values()):
        for kind in remaining:
            if remaining[kind]:
                slots.append(dict(slot=f"{corpus}_{len(slots)+1:03}", question_type=kind))
                remaining[kind] -= 1
    names = sorted(documents)
    if not names:
        raise ValueError("抽样资料不能为空")
    count = (len(slots) + 4) // 5
    main = [names[i % len(names)] for i in range(count)]
    batches = []
    for index, primary in enumerate(main):
        secondary = names[count + index % (len(names) - count)] if len(names) > count else names[(index + 1) % len(names)]
        materials = []
        for name in dict.fromkeys([primary, secondary]):
            chunks = documents[name]
            # 优先正文中段，过滤过短页和明显目录/参考文献块，不改动实际文本。
            usable = [(i, t) for i, t in chunks.items() if len(t) >= 180 and t.count("···") < 5
                      and not re.match(r"^\s*(References|参考文献)\b", t, re.I)]
            usable = usable[:max(1, int(len(usable)*.75))] if corpus == "paper" else usable
            visits = [i for i, n in enumerate(main) if n == name]
            nth = visits.index(index) if index in visits else index % 3
            repeat = len(visits) if index in visits else 3
            window = 6 if name == primary else 4
            start = int(max(0, len(usable)-window) * nth / max(1, repeat-1))
            materials += [dict(document_file=name, chunk_index=i, text=t) for i, t in usable[start:start+window]]
        batches.append(dict(batch=index, slots=slots[index*5:index*5+5], materials=materials))
        for i, material in enumerate(materials):
            material["source_index"] = i
            # 提前列出真实原文短段，由模型选择编号；防止模型手抄 OCR/换行时改字。
            material["quotes"] = [material["text"][j:j+110] for j in range(0,len(material["text"]),90)
                                   if len(material["text"][j:j+110]) >= 12]
        for slot in batches[-1]["slots"]:
            if slot["question_type"] == "synthesis":
                slot["evidence_requirement"] = "至少两个不同source_index，先找有联系的两个块，再问一个需要同时用两者回答的问题；不是同一块选两个quote"
    return batches
