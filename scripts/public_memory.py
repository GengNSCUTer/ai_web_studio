"""LongMemEval-cleaned 公开 Oracle 用户轮次的记忆检索实验。只测检索与记忆段渲染。"""

import argparse
import asyncio
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import random
import re
import stat
import time

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models
from scripts.public_results import memory_metrics as metrics
from app.core.database import Base
from app.models.user import User
from app.models.user_memory import UserMemory
from app.models.user_setting import UserSetting
from app.services.memory_extraction_policy import redact_source
from app.services.memory_injection_policy import decide_memory_read
from app.services.memory_read_cache import MemoryReadCache
from app.services.memory_retrieval_service import MemoryRetrievalService, text_hash, valid_vector
from app.services.memory_service import MemoryService

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".runtime/public-memory"
MANIFEST = ROOT / "backend/evals/public/memory.json"
REV = "98d7416c24c778c2fee6e6f3006e7a073259d48f"
SOURCE = "https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned"
FILE = "longmemeval_oracle.json"
SEED = 20261231
CATEGORIES = ("knowledge-update", "multi-session", "single-session-user", "temporal-reasoning")
CONFIG = dict(provider="siliconflow", model="BAAI/bge-m3", dimensions=1024,
              base_url="https://api.siliconflow.cn/v1")
EXCLUDE = re.compile(
    r"@|https?://|\d{7}|\d{3}[ .-]\d{3}[ .-]\d{4}|\b(?:password|ssn|address|passport|credential|"
    r"phone|email|e-mail|account|bank|salary|tax|income|loan|insurance|credit|debit|surgery|medical|"
    r"hospital|doctor|therap\w*|patient|pregnan\w*|anxiety|depress\w*|cancer|diagnos\w*|prescription|"
    r"asylum|refugee|immigration|zip|postcode|health|weight|religio\w*|church|mosque|faith|politic\w*|illness|mental|medication|disease|sex\w*|suicid\w*|weapon\w*|gun|bomb|hack\w*|malware|"
    r"crypt\w*|encrypt\w*|decrypt\w*|virus|DNA|RNA|bacteri\w*|gene|genetic|vaccine|drug\w*)\b", re.I)


def turns(item):
    for i, (date, session) in enumerate(zip(item["haystack_dates"], item["haystack_sessions"], strict=True)):
        stamp = datetime.strptime(date, "%Y/%m/%d (%a) %H:%M")
        for j, message in enumerate(session):
            if message["role"] == "user":
                yield f"{i}-{j}", stamp + timedelta(microseconds=j), message["content"]


def eligible(item):
    if item["question_id"].endswith("_abs") or not item["question"].strip():
        return False
    if set(item["answer_session_ids"]) != set(item["haystack_session_ids"]):
        return False
    for session in item["haystack_sessions"]:
        if not any(m.get("has_answer") and m["role"] == "user" for m in session):
            return False
        if any(m.get("has_answer") and m["role"] != "user" for m in session):
            return False
    texts = [item["question"], *(v for _, _, v in turns(item))]
    return all(t.strip() and len(t) < 3900 and not EXCLUDE.search(t) and redact_source(t) == t for t in texts)


def sample(data):
    rng = random.Random(SEED)
    cases = []
    for category in CATEGORIES:
        pool = [r for r in data if r["question_type"] == category and eligible(r)]
        cases.extend(rng.sample(pool, 10))
    original = {r["question_id"] for r in cases}
    for category in ("multi-session", "temporal-reasoning"):
        pool = [r for r in data if r["question_type"] == category
                and r["question_id"] not in original and eligible(r)]
        cases.extend(random.Random(SEED).sample(pool, 10))
    from scripts.public_benchmarks import public_rows, read

    manifest = read(MANIFEST)
    rows = public_rows("memory", manifest)
    if [(r["id"], r["category"]) for r in rows] != [(r["question_id"], r["question_type"]) for r in cases]:
        raise ValueError("公开记忆题与固定样本不符")
    return manifest, cases


def histories(cases):
    """两批分别取干扰项，原 40 题的中性编号、排序及上下文不变。"""
    yield from _histories(cases[:40])
    yield from _histories(cases[40:])


def _histories(cases):
    """只读公开对话的用户原文和时间，不读取证据标记或参考答案。"""
    rng = random.Random(SEED)
    pools = [list(turns(item)) for item in cases]
    # 相同标题在项目中会被当作同一事实。每条原始轮次使用与类别、证据和干扰身份无关的中性编号。
    ids = list(range(10000, 10000 + sum(map(len, pools))))
    random.Random(SEED).shuffle(ids)
    titles = iter(f"记录{n}" for n in ids)
    pools = [[(*turn, next(titles)) for turn in pool] for pool in pools]
    for i, own in enumerate(pools):
        seen = {MemoryService.normalize_text(v).casefold() for _, _, v, _ in own}
        options = {}
        for j, pool in enumerate(pools):
            if j != i:
                for _, date, content, title in pool:
                    key = MemoryService.normalize_text(content).casefold()
                    if key not in seen:
                        options[key] = date, content, title
        extra = [(f"extra-{j}", date, text, title) for j, (date, text, title) in
                 enumerate(rng.sample(list(options.values()), 20))]
        yield sorted(own + extra, key=lambda row: row[1])


def embedding_inputs(cases):
    # 与 MemoryRetrievalService 相同的预处理。输入集不包含答案、助手回合或证据标记。
    docs = [redact_source(f"{title}\n{v}")[:4000] for pool in histories(cases) for _, _, v, title in pool]
    queries = [redact_source(decide_memory_read(c["question"]).query).strip() for c in cases]
    return list(dict.fromkeys(t for t in docs + queries if t))


async def precompute(texts, key, transport=None, *, approved=None):
    """一次性只取公开输入对应的向量。失败即停，向量仅驻留内存。"""
    if (not key or not texts or len(texts) != len(set(texts))
            or (transport is None or approved is not None) and approved != set(texts)):
        raise ValueError("凭据或授权输入集合不符")
    vectors = {}
    endpoint = "https://api.siliconflow.cn/v1/embeddings"
    async with httpx.AsyncClient(transport=transport or httpx.AsyncHTTPTransport(retries=0, trust_env=False),
                                 trust_env=False, follow_redirects=False, timeout=60) as client:
        for start in range(0, len(texts), 8):
            batch = texts[start:start + 8]
            response = await client.post(endpoint, headers={"Authorization": f"Bearer {key}"},
                                         json=dict(model=CONFIG["model"], input=batch))
            response.raise_for_status()
            payload = response.json()
            rows = sorted(payload["data"], key=lambda row: row["index"])
            if (payload.get("model", CONFIG["model"]) != CONFIG["model"]
                    or [r["index"] for r in rows] != list(range(len(batch)))
                    or any(not valid_vector(r["embedding"], CONFIG["dimensions"]) for r in rows)):
                raise ValueError("向量响应与输入不符")
            vectors.update((t, r["embedding"]) for t, r in zip(batch, rows, strict=True))
    return vectors


class VectorCache:
    def __init__(self, vectors):
        self.vectors = vectors

    async def embed_texts(self, *, texts, **kwargs):
        if self.vectors is None:
            # 确定性触发项目已有的纯词法回退，不访问任何嵌入服务。
            raise RuntimeError("词法对照")
        return [self.vectors[t] for t in texts]


def seed(db, uid, history, vectors):
    db.add(User(id=uid, username=uid))
    db.add(UserSetting(user_id=uid, memory_enabled=True, memory_max_chars=4000,
                       **{"knowledge_embedding_" + key: value for key, value in CONFIG.items()}))
    for index, (_, date, content, title) in enumerate(history):
        memory = UserMemory(id=f"{uid}-{index}", user_id=uid, memory_type="fact", importance=0.5,
                            title=title, content=content, version=1, created_at=date, updated_at=date)
        if vectors is not None:
            memory.embedding_signature = MemoryRetrievalService.signature(CONFIG)
            memory.embedding_text_hash = text_hash(memory)
            memory.embedding_vector = json.dumps(vectors[redact_source(f"{title}\n{content}")[:4000]])
        db.add(memory)


def score(case, uid, history, result):
    expected = {f"{i}-{j}" for i, session in enumerate(case["haystack_sessions"])
                for j, m in enumerate(session) if m["role"] == "user" and m.get("has_answer")}
    if not expected:
        raise ValueError("缺少用户证据")
    original = {f"{uid}-{i}": (k, content) for i, (k, _, content, _) in enumerate(history)}
    lines = set((result.context_text or "").splitlines())
    injected = set()
    for record in result.records:
        key, content = original[record["id"]]
        if record["line"] in lines and record["line"].endswith(": " + MemoryService.normalize_text(content)):
            injected.add(key)
    diag = result.diagnostics
    return dict(id=case["question_id"], category=case["question_type"], evidence=len(expected),
                hits=len(injected & expected), injected=len(injected), memories=len(history),
                mode=diag["mode"], fallback=diag.get("fallback_reason"),
                embedding_cache_hits=diag.get("embedding_cache_hits", 0))


async def evaluate(cases, vectors):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    try:
        Base.metadata.create_all(engine)
        sessions = sessionmaker(engine, expire_on_commit=False)
        reader = MemoryRetrievalService(session_factory=sessions, read_cache=MemoryReadCache(enabled=False),
                                        embedding_service=VectorCache(vectors))
        rows = []
        for i, (case, history) in enumerate(zip(cases, histories(cases), strict=True)):
            uid = f"sample-{i}"
            with sessions.begin() as db:
                seed(db, uid, history, vectors)
            result = await reader.retrieve(user_id=uid, project_id=None, query=case["question"], max_chars=4000)
            with sessions() as db:
                result.recheck_for_prompt(db, user_id=uid, project_id=None)
            rows.append(score(case, uid, history, result))
        return dict(summary=metrics(rows), by_category={
            c: metrics([r for r in rows if r["category"] == c]) for c in CATEGORIES}, rows=rows)
    finally:
        engine.dispose()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--download", action="store_true", help="下载公开数据并执行词法对照")
    mode.add_argument("--siliconflow-fd", type=int, help="显式允许付费嵌入，凭据仅从管道读取")
    parser.add_argument("--output", type=Path, help="保存逐题结果到新文件，默认词法模式仅打印统计")
    args = parser.parse_args()
    if os.getenv("APP_ENV") != "test":
        raise ValueError("仅限测试环境")
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / "oracle.json"
    if args.download:
        response = httpx.get(f"{SOURCE}/resolve/{REV}/{FILE}", follow_redirects=True, trust_env=False, timeout=90)
        response.raise_for_status()
        path.write_bytes(response.content)
    _, cases = sample(json.loads(path.read_text()))
    texts = embedding_inputs(cases)
    report = dict(sample_version=2, benchmark="LongMemEval-cleaned", revision=REV, scope="oracle_user_turn_retrieval",
                  distractors_per_case=20, max_chars=4000, requests=0, lexical=await evaluate(cases, None))
    fd = args.siliconflow_fd
    if fd is None:
        if args.output:
            with args.output.open("x", encoding="utf-8") as stream:
                json.dump(report, stream, indent=2)
        print(json.dumps(dict(lexical=report["lexical"]["summary"], inputs=len(texts), requests=0)))
        return
    if fd <= 2 or not stat.S_ISFIFO(os.fstat(fd).st_mode):
        raise ValueError("需要授权匿名管道")
    output = args.output or CACHE / "result.json"
    output.touch(exist_ok=False)
    with os.fdopen(fd, "rb") as pipe:
        key = pipe.read(2048).decode("ascii").strip()
    start = time.monotonic()
    vectors = await precompute(texts, key, approved=set(embedding_inputs(cases)))
    report.update(model=CONFIG["model"], inputs=len(texts), requests=(len(texts) + 7) // 8,
                  embedding_seconds=round(time.monotonic() - start, 3), hybrid=await evaluate(cases, vectors))
    output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(main())
    except Exception as exc:
        raise SystemExit(f"记忆评测停止（{type(exc).__name__}）") from None
