"""固定三库检索对照。默认仅预览，真实调用必须同时指定 --live 和密钥环境变量。"""
import argparse
import asyncio
import json
import logging
import math
import os
from pathlib import Path
import statistics
import subprocess
import tempfile
from contextlib import contextmanager
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI
from sqlalchemy import create_engine
from sqlalchemy.orm import Session


URL = "https://api.siliconflow.cn/v1"
MODELS = {"embeddings": "BAAI/bge-m3", "rerank": "BAAI/bge-reranker-v2-m3"}
OWNER = "rag-fixture"
# 各库每个标题独立成块。编号只用于评分，不进入问题或语料。
LIBRARIES = {
    "A": [
        "青岚展馆 2026 年夏季夜场，最后入场时间为 20:15，闭馆时间为 21:00。",
        "Orchid R7 revision 2 stores audit logs for 45 days. This only applies to exports.",
        "北港蓝线工作日首班车 06:10 从东岸开往西岸。",
        "Maple pass: students may borrow eight books at once. Renewals are excluded.",
        "白鹭工坊的雨天户外活动改到南楼二层，晴天仍在草坪。",
        "Cedar 8 standard kits include a red adapter. A spare cable is sold separately.",
    ],
    "B": [
        "青岚展馆 2025 年夏季夜场，最后入场时间为 19:45，闭馆时间为 20:30。",
        "Orchid R7 revision 3 stores audit logs for 90 days for exports, and 10 days for previews.",
        "北港蓝线周末首班车 07:25 从东岸开往西岸。",
        "Maple pass: teachers may borrow twenty books at once, including renewals.",
        "白鹭工坊的雨天户外活动旧安排已取消，原定地点是东楼一层。",
        "Cedar 8 deluxe kits include a blue adapter and a spare cable.",
    ],
    "C": [
        "青岚展馆 2026 年冬季夜场，最后入场时间为 18:15，闭馆时间为 19:00。",
        "Orchid R8 revision 3 stores audit logs for 120 days for exports.",
        "北港蓝线周末首班车 07:40 从西岸开往东岸。",
        "枫叶卡访客每次最多可借三本书，不能续借。",
        "白鹭工坊的室内摄影课固定在北楼三层，雨天照常上课。",
        "Cedar 9 standard kits include a white adapter and no spare cable.",
    ],
}
QUESTIONS = [
    ("A0", "青岚展馆 2026 年夏季夜场最晚几点能进去？"),
    ("B1", "Orchid R7 第三版导出的审计日志保存多久？"),
    ("C2", "On weekends when does the first Blue Line ferry leave the west bank for the east bank?"),
    ("A3", "枫叶卡的学生一次最多能借几本书？"),
    ("B5", "What color adapter comes with the deluxe Cedar 8 kit?"),
    ("C0", "青岚展馆 2026 年冬季夜场几点闭馆？"),
    ("A4", "白鹭工坊下雨时，户外活动现在移到哪里？"),
    ("B2", "北港蓝线周末从东岸往西岸的第一班是几点？"),
    ("C3", "How many books may a visitor borrow with the Maple pass?"),
    ("C1", "How long does Orchid R8 revision 3 retain exported audit logs?"),
]
LIMIT = len(LIBRARIES) + 2 * (len(QUESTIONS) + 2)


def metrics(rows):
    def score(stage):
        ranks = [row[stage].index(row["target"]) + 1 if row["target"] in row[stage] else 0
                 for row in rows]
        return {"top1": statistics.mean(r == 1 for r in ranks),
                "recall_at_3": statistics.mean(0 < r <= 3 for r in ranks),
                "mrr": round(statistics.mean(1 / r if r else 0 for r in ranks), 4)}
    return {stage: score(stage) for stage in ("vector", "hybrid", "rerank")}


@contextmanager
def isolated_database():
    """仅监听临时私有目录的 Unix socket，显式传入该引擎执行迁移。"""
    from app.core.migrations import upgrade_database

    with tempfile.TemporaryDirectory(prefix="rag-", dir="/tmp") as root:
        data = root + "/data"
        env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
        def run(*cmd):
            subprocess.run(cmd, check=True, env=env, stdout=subprocess.DEVNULL)

        run("initdb", "-D", data, "-U", OWNER, "-A", "trust", "--no-locale", "-E", "UTF8")
        ctl = ["pg_ctl", "-D", data, "-w"]
        run(*ctl, "-l", root + "/pg.log", "-o", f"-h '' -k {root} -p 5432", "start")
        try:
            engine = create_engine("postgresql+psycopg://", connect_args={
                "host": root, "port": 5432, "user": OWNER, "dbname": "postgres"})
            try:
                upgrade_database(engine)
                yield root, engine
            finally:
                engine.dispose()
        finally:
            run(*ctl, "-m", "fast", "stop")


class Requests:
    """在 SDK 下方按 HTTP 请求计数，禁止代理、重试、重定向和额外接口。"""
    def __init__(self, mock):
        self.mock = mock
        self.calls = []

    def client(self, **kwargs):
        transport = httpx.MockTransport(self.simulate) if self.mock else httpx.AsyncHTTPTransport(retries=0)
        return Client(self, transport=transport, trust_env=False, follow_redirects=False, **kwargs)

    def sdk(self, **kwargs):
        return AsyncOpenAI(**kwargs, max_retries=0, http_client=self.client())

    @staticmethod
    def simulate(request):
        payload = json.loads(request.content)
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"model": MODELS["embeddings"], "object": "list",
                "data": [{"index": i, "object": "embedding", "embedding": [1.] + [0.] * 1023}
                         for i in range(len(payload["input"]))]})
        return httpx.Response(200, json={"results": [{"index": i, "relevance_score": 1 / (1 + i)}
                                                   for i in range(payload["top_n"])]})


class Client(httpx.AsyncClient):
    def __init__(self, meter, **kwargs):
        super().__init__(**kwargs)
        self.meter = meter

    async def send(self, request, **kwargs):
        path = request.url.path.split("/")[-1]
        payload = json.loads(request.content)
        calls = self.meter.calls
        if (path not in MODELS or str(request.url) != f"{URL}/{path}" or request.method != "POST"
                or payload.get("model") != MODELS[path] or len(calls) >= LIMIT):
            raise RuntimeError("请求超出评测范围")
        size = len(payload["input" if path == "embeddings" else "documents"])
        item = {"api": path, "inputs": size, "status": 0}
        calls.append(item)
        started = perf_counter()
        try:
            kwargs["follow_redirects"] = False
            response = await super().send(request, **kwargs)
            item["status"] = response.status_code
            if path == "rerank" and response.is_success:
                results = response.json()["results"]
                if (size < 2 or sorted(r["index"] for r in results) != list(range(size))
                        or not all(math.isfinite(r["relevance_score"]) for r in results)):
                    raise ValueError("精排候选缺失或返回无效")
            return response
        finally:
            item["ms"] = round((perf_counter() - started) * 1000, 1)


def build(db, root):
    from app.models.knowledge import KnowledgeBase, KnowledgeDocument
    from app.models.user import User
    from app.models.user_setting import UserSetting
    from app.repositories.knowledge_repo import KnowledgeChunkRepository, KnowledgeDocumentRepository
    from app.repositories.setting_repo import UserSettingRepository
    from app.services.knowledge_index_service import KnowledgeIndexService
    from app.services.setting_service import SettingService

    db.add(User(id=OWNER))
    db.flush()
    db.add(UserSetting(user_id=OWNER, knowledge_embedding_base_url=URL, knowledge_rerank_base_url=URL,
                       knowledge_embedding_model=MODELS["embeddings"], knowledge_rerank_model=MODELS["rerank"]))
    index = KnowledgeIndexService(chunk_repo=KnowledgeChunkRepository(db),
        document_repo=KnowledgeDocumentRepository(db), setting_service=SettingService(UserSettingRepository(db)))
    (Path(root) / OWNER).mkdir()
    for name, passages in LIBRARIES.items():
        path = f"{OWNER}/{name}.md"
        (Path(root) / path).write_text("\n\n".join("# " + p for p in passages), encoding="utf-8")
        base = KnowledgeBase(id=name, name=name, user_id=OWNER, retrieval_mode="hybrid",
                             embedding_model=MODELS["embeddings"], rerank_model=MODELS["rerank"],
                             score_threshold=0, max_context_chunks=len(passages), rerank_top_n=len(passages))
        doc = KnowledgeDocument(user_id=OWNER, knowledge_base=base, file_name=name+".md",
                                storage_key=path, parse_status="parsed", parsed_markdown_path=path)
        db.add(doc)
        db.commit()
        result = index.build_inactive_generation(user_id=OWNER, knowledge_base=base, document=doc,
                                                 generation_id="snapshot-"+name)
        if result.chunk_count != len(passages):
            raise RuntimeError("语料分块与标注不符")
        base.active_index_generation = "snapshot-"+name
        doc.index_status = "indexed"
        db.commit()


async def query(db, meter, case, n):
    from app.services.knowledge_context_service import KnowledgeContextService

    target, question = case
    row = {"target": target, "libraries": n}
    start = len(meter.calls)
    started = perf_counter()

    class Observe(KnowledgeContextService):
        async def _rank_multi(self, partials, query, *, timeout):
            pool = self._multi_pool(partials)
            def label(entry):
                chunk = entry[1].chunk
                return chunk.knowledge_base_id + str(chunk.chunk_index)
            if any(r.metadata.get("hybrid_fallback") for _, r in pool):
                raise RuntimeError("混合召回出现降级")
            row["hybrid"] = list(map(label, pool))
            row["vector"] = list(map(label, sorted(pool, key=lambda p: -p[1].metadata["vector_score"])))
            return await super()._rank_multi(partials, query, timeout=timeout)

    result = await Observe(db=db, user_id=OWNER).build_context(
        knowledge_base_id=None, knowledge_base_ids=list(LIBRARIES)[:n], query=question)
    row["ms"] = round((perf_counter() - started) * 1000, 1)
    row["calls"] = calls = meter.calls[start:]
    row["rerank"] = [s.metadata["knowledge_base_id"] + str(s.metadata["chunk_index"]) for s in result.sources]
    required = [name + str(i) for name in list(LIBRARIES)[:n] for i in range(len(LIBRARIES[name]))]
    mode = "global_rerank" if n > 1 else "rerank"
    row["rank_source"] = mode
    if ([(c["api"], c["inputs"]) for c in calls] != [("embeddings", 1), ("rerank", len(required))]
            or sorted(row["rerank"]) != required
            or any(s.metadata.get("rank_source") != mode or s.metadata.get("hybrid_fallback")
                   for s in result.sources)
            or (n > 1 and (sorted(row["hybrid"]) != required
                           or result.diagnostics.get("knowledge_global_ranking") != mode))):
        raise RuntimeError("检索请求数、精排或候选集合与预期不符")
    return row


def run(key, meter):
    from app.core.config import settings
    from app.services import knowledge_index_service as index
    from app.services.setting_service import SettingService

    with isolated_database() as (root, engine), Session(engine) as db, \
            patch.dict(vars(settings), upload_dir=root, knowledge_index_dir=root+"/index",
                       knowledge_query_expansion_enabled=False, knowledge_evidence_coverage_enabled=False), \
            patch.object(SettingService, "resolve_knowledge_model_api_key", lambda *args: key), \
            patch.object(index, "AsyncOpenAI", meter.sdk), patch.object(index, "httpx", SimpleNamespace(AsyncClient=meter.client)):
        started = perf_counter()
        build(db, root)
        index_ms = round((perf_counter() - started) * 1000, 1)
        indexing = meter.calls[:]
        single = asyncio.run(query(db, meter, QUESTIONS[0], 1))
        first = asyncio.run(query(db, meter, QUESTIONS[0], 3))
        repeat = asyncio.run(query(db, meter, QUESTIONS[0], 3))
        rows = [first] + [asyncio.run(query(db, meter, case, 3)) for case in QUESTIONS[1:]]
        if len(meter.calls) != LIMIT or any(c["status"] != 200 for c in meter.calls):
            raise RuntimeError("请求数或 HTTP 状态异常")
        return {"mock": meter.mock, "models": MODELS, "requests": len(meter.calls),
                "http_success_rate": 1, "index_ms": index_ms, "index_calls": indexing,
                "single": single, "repeat": repeat, "scored": rows, "metrics": metrics(rows),
                "median_query_ms": statistics.median(r["ms"] for r in rows)}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="向硅基流动发出可能计费的请求")
    mode.add_argument("--mock", action="store_true", help="离线模拟 HTTP，仍需本地 PostgreSQL 和 pgvector")
    args = parser.parse_args()
    if not (args.live or args.mock):
        print(f"仅预览，{len(QUESTIONS)} 题，真实调用上限 {LIMIT} 次。")
        return
    key = os.environ.pop("SILICONFLOW_API_KEY", "").strip() if args.live else "fixture"
    if not key:
        parser.error("需要 SILICONFLOW_API_KEY")
    meter = Requests(args.mock)
    logging.disable(logging.CRITICAL)
    try:
        report = run(key, meter)
    except Exception as exc:
        if args.mock:
            raise
        raise SystemExit(json.dumps({"error": type(exc).__name__, "calls": meter.calls})) from None
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
