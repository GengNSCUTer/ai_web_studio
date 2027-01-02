"""SQuAD v1.1 四库联合检索。默认预览，--mock 只读本地语料，--live 会计费。"""
import argparse
import asyncio
import json
import logging
import math
import statistics
from collections import Counter
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from sqlalchemy.orm import Session

from backend.scripts import run_rag_siliconflow as probe

DATA_URL = "https://raw.githubusercontent.com/rajpurkar/SQuAD-explorer/240e165ab706d95bd4323653bb92421f446208cf/dataset/dev-v1.1.json"
BATCH = 8
CHUNK_SIZE = 4000
LIMIT = 190
OWNER = probe.OWNER


def validate_manifest(manifest):
    """只允许固定公开语料。外部清单仅选择样本，不控制网络地址或增加预算。"""
    libraries = manifest["libraries"]
    if manifest.get("url") != DATA_URL or len(libraries) != 4:
        raise ValueError("语料地址或库数不一致")
    ids = set()
    batches = 0
    for library in libraries.values():
        if len(library) != 3 or sum(spec["paragraphs"] for spec in library.values()) < 100:
            raise ValueError("每库须有三篇文章及至少一百段")
        for spec in library.values():
            count, questions = spec["paragraphs"], spec["questions"]
            if (len(questions) != 5 or len(set(questions.values())) != 5 or ids.intersection(questions)
                    or not all(type(i) is int and 0 <= i < count for i in questions.values())):
                raise ValueError("问题重复或段落范围错误")
            ids.update(questions)
            batches += math.ceil(count / BATCH)
    if batches + 2 * len(ids) > LIMIT:
        raise ValueError("超过调用预算")
    return libraries


def prepare(libraries, dataset):
    """以原始文章内的零起始段号为金标，索引输入仅使用 context。"""
    from app.services.knowledge_index_service import KnowledgeChunker

    if dataset["version"] != "1.1":
        raise ValueError("语料版本不符")
    articles = {a["title"]: a["paragraphs"] for a in dataset["data"]}
    docs, cases = {}, []
    for domain, titles in libraries.items():
        docs[domain] = {}
        for title, spec in titles.items():
            paragraphs = articles[title]
            headings = ["# " + p["context"].strip() for p in paragraphs]
            markdown = "\n\n".join(headings)
            chunks = KnowledgeChunker().split(markdown=markdown, chunk_size=CHUNK_SIZE, chunk_overlap=0)
            if len(chunks) != spec["paragraphs"] or [c.content for c in chunks] != headings:
                raise ValueError("生产分块与原段落不一致")
            docs[domain][title] = markdown
            for qid, i in spec["questions"].items():
                qa, = [q for q in paragraphs[i]["qas"] if q["id"] == qid]
                cases.append((domain, qid, f"{title}/{i}", qa["question"]))
    return docs, cases


def build(db, root, docs):
    from app.models.knowledge import KnowledgeBase, KnowledgeDocument
    from app.models.user import User
    from app.models.user_setting import UserSetting
    from app.repositories.knowledge_repo import KnowledgeChunkRepository, KnowledgeDocumentRepository
    from app.repositories.setting_repo import UserSettingRepository
    from app.services.knowledge_index_service import KnowledgeEmbeddingService, KnowledgeIndexService
    from app.services.setting_service import SettingService

    class Batched(KnowledgeEmbeddingService):
        async def embed_texts(self, *, texts, **kwargs):
            vectors = []
            for offset in range(0, len(texts), BATCH):
                vectors.extend(await super().embed_texts(texts=texts[offset:offset + BATCH], **kwargs))
            return vectors

    db.add(User(id=OWNER))
    db.flush()
    db.add(UserSetting(user_id=OWNER, knowledge_embedding_base_url=probe.URL,
                       knowledge_rerank_base_url=probe.URL, knowledge_embedding_model=probe.MODELS["embeddings"],
                       knowledge_rerank_model=probe.MODELS["rerank"]))
    settings = SettingService(UserSettingRepository(db))
    index = KnowledgeIndexService(chunk_repo=KnowledgeChunkRepository(db),
        document_repo=KnowledgeDocumentRepository(db), setting_service=settings, embedding_service=Batched(settings))
    (Path(root) / OWNER).mkdir()
    for domain, articles in docs.items():
        base = KnowledgeBase(id=domain, name=domain, user_id=OWNER, retrieval_mode="hybrid",
                             embedding_model=probe.MODELS["embeddings"], rerank_model=probe.MODELS["rerank"],
                             score_threshold=0, chunk_size=CHUNK_SIZE, chunk_overlap=0,
                             retrieval_top_k=10, max_context_chunks=5, rerank_top_n=5)
        count = 0
        for title, markdown in articles.items():
            path = f"{OWNER}/{title}.md"
            (Path(root) / path).write_text(markdown, encoding="utf-8")
            doc = KnowledgeDocument(id=title, user_id=OWNER, knowledge_base=base, file_name=title+".md",
                                    storage_key=path, parse_status="parsed", parsed_markdown_path=path)
            db.add(doc)
            db.commit()
            result = index.build_inactive_generation(user_id=OWNER, knowledge_base=base, document=doc,
                                                     generation_id="snapshot-"+title)
            count += markdown.count("\n\n") + 1
            if result.chunk_count != count:
                raise RuntimeError("索引段数异常")
            base.active_index_generation = "snapshot-"+title
            doc.index_status = "indexed"
            db.commit()


def rank(labels, target):
    return labels.index(target) + 1 if target in labels else 0


async def query(db, meter, case, libraries):
    from app.services import knowledge_context_service as context

    domain, qid, target, question = case
    row = {"domain": domain, "id": qid, "target": target}
    start = len(meter.calls)
    started = perf_counter()

    def label(result):
        return f"{result.chunk.document_id}/{result.chunk.chunk_index}"

    class Observe(context.KnowledgeContextService):
        async def _rank_multi(self, partials, query, *, timeout):
            pool = self._multi_pool(partials)
            before = [label(r) for _, r in pool]
            row.update(pool=len(pool), before=rank(before, target),
                       hybrid_fallback=any(bool(r.metadata.get("hybrid_fallback")) for _, r in pool))
            # 观察生产排序后、按库限额和上下文裁剪前的完整候选，原样转交去重函数。
            unique = context.unique_parent_results

            def observe(results):
                after = list(map(label, results))
                if Counter(after) != Counter(before):
                    raise RuntimeError("重排改变了候选集合")
                row["after"] = rank(after, target)
                return unique(results)

            with patch.object(context, "unique_parent_results", observe):
                return await super()._rank_multi(partials, query, timeout=timeout)

    result = await Observe(db=db, user_id=OWNER).build_context(
        knowledge_base_id=None, knowledge_base_ids=list(libraries), query=question)
    sources = [f"{s.metadata['document_id']}/{s.metadata['chunk_index']}" for s in result.sources]
    top5 = []
    for source, ref in zip(result.sources[:5], sources):
        title, offset = ref.rsplit("/", 1)
        article = libraries[source.metadata["knowledge_base_id"]][title]
        original = article.split("\n\n")[int(offset)]
        top5.append({"ref": ref, "label": source.citation_label, "truncated": source.display_text != original,
                     "text": source.display_text})
    row.update(top5=top5, ms=round((perf_counter() - started) * 1000, 1), calls=meter.calls[start:],
               source_rank=rank(sources, target), sources=len(sources),
               retrieval_error=bool(result.diagnostics["knowledge_retrieval_error"]),
               mode=result.diagnostics["knowledge_global_ranking"])
    return row


def summary(rows):
    def score(stage):
        ranks = [row[stage] for row in rows]
        return {"top1": sum(r == 1 for r in ranks) / len(rows),
                "recall_at_5": sum(0 < r <= 5 for r in ranks) / len(rows),
                "mrr": round(statistics.mean(1 / r if r else 0 for r in ranks), 5)}

    calls = [call for row in rows for call in row["calls"]]
    times = sorted(r["ms"] for r in rows)
    return {"questions": len(rows), "pool_recall": statistics.mean(bool(r["before"]) for r in rows),
            "before": score("before"), "after": score("after"),
            "source_coverage": statistics.mean(bool(r["source_rank"]) for r in rows),
            "retrieval_errors": sum(r["retrieval_error"] for r in rows),
            "hybrid_fallbacks": sum(r["hybrid_fallback"] for r in rows),
            "ranking_modes": Counter(r["mode"] for r in rows),
            "calls": Counter(c["api"] for c in calls), "http_errors": sum(c["status"] != 200 for c in calls),
            "median_ms": statistics.median(times), "p95_ms": times[math.ceil(len(times)*.95)-1]}


def run(key, meter, docs, cases):
    from app.core.config import settings
    from app.services import knowledge_index_service as index
    from app.services.setting_service import SettingService

    with probe.isolated_database() as (root, engine), Session(engine) as db, \
            patch.dict(vars(settings), upload_dir=root, knowledge_index_dir=root+"/index",
                       knowledge_query_expansion_enabled=False, knowledge_evidence_coverage_enabled=False), \
            patch.object(SettingService, "resolve_knowledge_model_api_key", lambda *args: key), \
            patch.object(probe, "LIMIT", LIMIT), patch.object(index, "AsyncOpenAI", meter.sdk), \
            patch.object(index, "httpx", SimpleNamespace(AsyncClient=meter.client)):
        started = perf_counter()
        build(db, root, docs)
        indexing = meter.calls[:]
        index_ms = round((perf_counter() - started) * 1000, 1)
        rows = []
        for case in cases:
            row = asyncio.run(query(db, meter, case, docs))
            if any(c["status"] in (401, 403) for c in row["calls"]):
                raise RuntimeError("鉴权失败")
            rows.append(row)
        return {"mock": meter.mock, "models": probe.MODELS, "requests": len(meter.calls),
                "index_ms": index_ms, "index_calls": indexing, "overall": summary(rows),
                "domains": {d: summary([r for r in rows if r["domain"] == d]) for d in docs},
                "rows": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--mock", type=Path, help="本地 dev-v1.1.json")
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--evidence", type=Path, help="仅用于本地复核，不提交原文")
    parser.add_argument("--manifest", type=Path, help="外部 SQuAD 采样清单")
    args = parser.parse_args()
    if not (args.live or args.mock):
        print(f"仅预览，四库 60 题，真实调用上限 {LIMIT} 次。")
        return
    if not args.manifest:
        parser.error("执行检索需要 --manifest")
    libraries = validate_manifest(json.loads(args.manifest.read_bytes()))
    if args.live:
        logging.disable(logging.CRITICAL)
    meter = probe.Requests(bool(args.mock))
    try:
        if args.mock:
            dataset = json.loads(args.mock.read_bytes())
            key = "fixture"
        else:
            if not args.key_file:
                parser.error("--live 需要 --key-file")
            response = httpx.get(DATA_URL, trust_env=False, timeout=60)
            dataset = response.raise_for_status().json()
            key = args.key_file.read_text(encoding="utf-8").strip()
            if not key:
                parser.error("密钥为空")
        docs, cases = prepare(libraries, dataset)
        report = run(key, meter, docs, cases)
        if args.evidence:
            evidence = {row["id"]: row["top5"] for row in report["rows"]}
            args.evidence.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")
        for row in report["rows"]:
            for source in row["top5"]:
                del source["text"]
    except Exception as exc:
        if args.mock:
            raise
        raise SystemExit(json.dumps({"error": type(exc).__name__, "calls": meter.calls})) from None
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
