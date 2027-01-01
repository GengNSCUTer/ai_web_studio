"""用隔离 SQLite、真实 Worker 和合成文件比较普通计划与持续跟进。"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

import httpx
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models.chat_run import ChatRun
from app.models.observability import ChatRuntimeMetric
from app.models.personal import FollowupCheck, FollowupState
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.user import User
from app.models.user_setting import UserSetting
from app.schemas.schedule import Draft, FollowupFeedback, Trigger
from app.services import followup_inbox, followup_service, schedule_service
from app.services.chat_provider_service import ChatProviderService, ChatStreamEvent
from app.services.chat_run_service import TERMINAL
from app.services.chat_run_worker import ChatRunWorker
from app.services.followup_decision import decide, instructions
from scripts.evaluate_followup import DECISIONS, replay, score, timestamp

MODEL = "qwen3:4b-instruct-2507-fp16"
ENDPOINT = "http://127.0.0.1:55446"
MAX_TOKENS = 768
CONTEXT = 8192
OWNER = "synthetic-followup"


@contextmanager
def isolated_workspace(provider=None):
    # Worker 心跳和结算需要独立事务。内存库单连接会令另一个 Session 关闭时回滚未完成的结算。
    with TemporaryDirectory(prefix="followup-") as folder:
        engine = create_engine(f"sqlite:///{Path(folder) / 'workspace.db'}")
        try:
            with engine.connect() as conn:
                conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            Base.metadata.create_all(engine)
            sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)
            with sessions.begin() as db:
                db.add(User(id=OWNER))
                db.flush()
                config = provider.fixture_settings if provider else dict(
                    provider_type="ollama", default_model=MODEL, ollama_base_url=ENDPOINT, max_tokens=MAX_TOKENS)
                db.add(UserSetting(user_id=OWNER, model_context_window=CONTEXT, memory_enabled=False, **config))
            yield sessions
        finally:
            engine.dispose()


def fixture_answer(messages):
    """仅检查链路。固定提议查看本轮第一句，不读取题号、预期或历史录音。"""
    payload = json.loads(messages[1]["content"])
    source = payload["sources"][0]["text"] if "sources" in payload else payload["documents"][0]["parsed_text"]
    quote = source.splitlines()[0].split(" · ", 1)[-1][:80]
    event = dict(subject="模拟对象", fact=quote, condition="当前工作区", impact="待确认",
                 next_step="核对原文", evidence=[dict(label="T1", quote=quote)])
    return json.dumps(dict(action="notify", reason="模拟建议", events=[event]), ensure_ascii=False)


class Recorder:
    """在原 Provider 边界记录实际请求和用量，不保留推理或未经筛选的响应。"""

    def __init__(self, live, before_finish, provider=None):
        self.provider = provider
        self.responses = []
        self.attempts = []
        self.live, self.before_finish = live, before_finish
        self.requests, self.usage, self.parts = 0, [], []
        self.finish_reason = self.input_payload = None

    async def stream_chat_events(self, **options):
        if self.provider:
            self.provider.verify(options)
        elif (options["provider_type"] != "ollama" or options["base_url"] != ENDPOINT
                or options["model_name"] != MODEL or options["api_key"] or options["thinking_enabled"]
                or options["max_tokens"] != MAX_TOKENS):
            raise RuntimeError("评测模型、地址或预算不一致")
        self.requests += 1
        self.parts, self.finish_reason = [], None
        self.responses.append(self.parts)
        attempt = {}
        self.attempts.append(attempt)
        self.input_payload = json.loads(options["messages"][1]["content"])
        if not self.live:
            self.parts.append(fixture_answer(options["messages"]))
            yield ChatStreamEvent("answer_delta", self.parts[-1])
            if self.requests == 1:
                self.before_finish()
            self.finish_reason = "stop"
            yield ChatStreamEvent("provider_finish", data={"finish_reason": "stop"})
            return
        service = self.provider or ChatProviderService()
        async for event in service.stream_chat_events(**options):
            if event.type == "answer_delta":
                self.parts.append(event.text)
            elif event.type == "provider_usage":
                self.usage.append(event.data)
                attempt.update({key: event.data.get(key) for key in ("input_tokens", "output_tokens")})
                if event.data.get("prompt_cache_usage_available"):
                    attempt["cached_input_tokens"] = event.data.get("cached_input_tokens")
            elif event.type == "provider_finish":
                if self.requests == 1:
                    self.before_finish()
                self.finish_reason = event.data["finish_reason"]
            yield event

    def tokens(self, key):
        if not self.requests:
            return 0
        if len(self.usage) != self.requests:
            return None
        return sum(item[key] for item in self.usage) if all(key in item for item in self.usage) else None


def current_criteria(view):
    """两组共享用户给出的当前约束；已处理和暂缓仅使用操作本身，不附带旧模型判断。"""
    lines = [view["criteria"]]
    # 同一版本以后一次操作为准，避免处理后仍要求在暂缓期满时重新核验。
    latest = {change["version"]: change for change in view["feedback"]
              if change["action"] in ("handled", "snooze")}
    for change in latest.values():
        if change["action"] == "handled":
            lines.append(f"用户已处理 {change['version']}，不重复提醒。")
        if change["action"] == "snooze":
            if timestamp(view["at"]) < timestamp(change["until"]):
                lines.append(f"用户将 {change['version']} 暂缓至 {change['until']}，现在仍处于暂缓期。")
            else:
                lines.append(f"用户此前暂缓的 {change['version']} 已到期，应根据本轮原文重新核验。")
    return "\n".join(lines)


def document(events):
    if any(item.get("error") or not item.get("text", "").strip() for item in events):
        return ""
    return "\n".join(f"{item['source']} · {item['text']}" for item in events)


def citation_ids(events, evidence):
    """单文件中的每行对应一项来源。不能唯一定位的引文不获得必要引用分。"""
    refs = set()
    for event in evidence:
        for ref in event["evidence"]:
            quote = ref["quote"]
            matches = [item["id"] for item in events if quote in item["text"] or item["text"] in quote]
            if ref["label"] == "T1" and len(matches) == 1:
                refs.add(matches[0])
            else:
                refs.add("unknown")
    return sorted(refs)


def proposal(raw):
    """记录明确的动作提议。格式和引文是否合格由独立校验和实际结算决定。"""
    try:
        fence = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", raw.strip(), re.I | re.S)
        value = json.loads(fence[1] if fence else raw)
    except ValueError:
        return None
    action = value.get("action") if isinstance(value, dict) else None
    return action if isinstance(action, str) and action in DECISIONS else None


class ScheduledArm:
    def __init__(self, sessions, strategy, live, provider=None):
        self.provider = provider
        self.model = provider.model if provider else MODEL
        self.sessions, self.strategy, self.live = sessions, strategy, live
        self.answers, self.replies = [], []
        self.project = self.plan = None
        self.processed = 0
        self.unapplied = []
        self.notices = {}

    def start_track(self):
        self.project, self.plan = str(uuid4()), None
        self.processed, self.notices = 0, {}
        with self.sessions.begin() as db:
            db.add(Project(id=self.project, user_id=OWNER, name="合成委托", default_model=self.model))
            db.flush()
            db.add(ProjectFile(id=self.project, project_id=self.project, user_id=OWNER, file_name="T1",
                               kind="text", storage_key="fixture", parsed_text=""))

    def create(self, db, view, criteria):
        goal = view["goal"]
        extra = {}
        if self.strategy == "B":
            goal += (f"\n上次判断：{view['prior_decision']}\n当前提醒条件：{criteria}\n"
                     "文件名 T1 就是本轮证据标签。无关时 quiet，有待核实的疑点时 prepare，"
                     "达到条件且值得行动时 notify。\n" + instructions())
        else:
            extra = dict(delivery="followup", followup_spec=dict(criteria=criteria, prior_decision=view["prior_decision"]))
        task = schedule_service.draft(db, OWNER, Draft(
            title="合成委托", goal=goal, schedule="manual", project_id=self.project, file_ids=[self.project],
            idempotency_key=str(uuid4()), **extra))
        self.plan = task["id"]
        schedule_service.control(db, OWNER, self.plan, "confirm")

    def feedback(self, changes):
        applied = []
        for change in changes:
            action = change["action"]
            with self.sessions() as db:
                if action == "cancel":
                    schedule_service.control(db, OWNER, self.plan, "cancel")
                    applied.append("cancel")
                    continue
                if self.strategy != "C":
                    continue
                state = db.get(FollowupState, self.plan)
                rid = state.last_success_run_id if action == "revise" else self.notices.get(change.get("version"))
                if rid:
                    detail = followup_service.detail(db, OWNER, self.plan, self.project, rid)
                    current = next(check for check in detail["checks"] if check["run_id"] == rid)
                    if action not in current["actions"]:
                        rid = None
                if rid:
                    payload = FollowupFeedback(run_id=rid, action=action, expected_version=state.version,
                                               criteria=change.get("criteria"), until=change.get("until"))
                    with patch.object(followup_service, "now", return_value=timestamp(change["at"])):
                        followup_service.feedback(db, OWNER, self.plan, self.project, payload)
                    applied.append(action)
                else:
                    # 对照轨迹有反馈但本臂没发卡时，不制造旧通知；仅同步用户明确的约束。
                    if action == "revise":
                        state.version += 1
                        state.review_from_version = state.version
                        state.pending_question = ""
                        state.criteria = change["criteria"]
                        db.commit()
                    self.unapplied.append(action)
                    applied.append("condition_only")
        return applied

    def execute(self, view, during_check):
        criteria, text = current_criteria(view), document(view["events"])
        if self.strategy == "B" or self.plan is None:
            with self.sessions() as db:
                self.create(db, view, criteria)
        self.unapplied = []
        applied = self.feedback(view["feedback"][self.processed:])
        self.processed = len(view["feedback"])
        with self.sessions.begin() as db:
            db.get(ProjectFile, self.project).parsed_text = text
            if self.strategy == "C":
                db.get(FollowupState, self.plan).criteria = criteria
        recorder = Recorder(self.live, lambda: applied.extend(self.feedback(during_check())), self.provider)
        start = perf_counter()
        with self.sessions() as db:
            triggered = schedule_service.manual(db, OWNER, self.plan, Trigger(idempotency_key=str(uuid4())))
        worker = ChatRunWorker(session_factory=self.sessions, provider_factory=lambda: recorder)
        with patch.object(followup_service, "now", return_value=timestamp(view["at"])):
            if not asyncio.run(worker.run_once("background")):
                raise RuntimeError("隔离 Worker 未领取本轮运行")
        with self.sessions() as db:
            run = db.get(ChatRun, triggered["run_id"])
            if run.status not in TERMINAL:
                raise RuntimeError(f"隔离 Worker 返回时运行尚未结算：{run.status}")
            check = db.get(FollowupCheck, run.id)
            # 结算后、用户下一次反馈前查实际待看列表，只统计本次运行新增的卡片。
            inbox_count = None
            if self.strategy == "C":
                cards = followup_inbox.page(db, OWNER, self.project, None, 20)["items"]
                inbox_count = sum(item["run_id"] == run.id for item in cards)
            latency = round((perf_counter() - start) * 1000, 3) if self.live else None
            field = select(ChatRuntimeMetric.stats_json).filter_by(assistant_message_id=run.assistant_message_id)
            stats = json.loads(db.scalar(field) or "{}")
        replies = ["".join(parts) for parts in recorder.responses]
        self.replies.append(replies)
        for attempt, text_answer in zip(recorder.attempts, replies, strict=True):
            attempt["proposal"] = proposal(text_answer)
        if self.live and self.provider:
            self.provider.record(recorder)
        self.last_input = recorder.input_payload
        raw = "".join(recorder.parts)
        self.answers.append(raw)
        suggested = proposal(raw)
        decision = decide(raw, [dict(label="T1", text=text)])
        actual, error, events = None, run.error_code, []
        reason = None
        if run.status == "succeeded" and check:
            actual, reason, events = check.outcome, check.reason, check.events
            if actual == "notify":
                cited = citation_ids(view["events"], events)
                for item in view["events"]:
                    if item["id"] in cited:
                        self.notices[item["version"]] = run.id
        elif run.status == "succeeded":
            if recorder.finish_reason == "stop" and suggested:
                actual = suggested
                reason, events = decision["reason"], decision["events"]
                if decision["outcome"] == "incomplete":
                    error = "invalid_decision"
            else:
                error = "invalid_or_truncated_decision"
        if not text:
            error = "source_unavailable"
        elif recorder.requests and not error and actual == "incomplete":
            error = "invalid_decision"
        if self.live and text and not recorder.requests:
            print(f"{self.strategy} 本轮未调用模型：{run.status} {run.error_code or actual}", flush=True)
        refs = citation_ids(view["events"], events)
        if error == "invalid_decision" and self.strategy == "B":
            refs.append("unknown")
        return dict(actual=actual, proposal=suggested, citations=refs, attempts=recorder.attempts,
                    first_proposal=proposal(replies[0]) if replies else None,
                    issue=stats.get("followup_issue"), repair=stats.get("followup_repair"),
                    proposal_citations=citation_ids(view["events"], decision["events"]),
                    reason=reason, error=error, requests=recorder.requests, retries=max(recorder.requests - 1, 0),
                    input_tokens=recorder.tokens("input_tokens"), output_tokens=recorder.tokens("output_tokens"),
                    latency_ms=latency, inbox_count=inbox_count,
                    visible_messages=inbox_count if inbox_count is not None else int(run.status == "succeeded" and bool(run.content)),
                    status_messages=int((self.strategy == "C" or run.status != "succeeded") and bool(run.content)),
                    run_status=run.status, finish_reason=recorder.finish_reason, feedback_applied=applied,
                    feedback_unapplied=self.unapplied, criteria=criteria, model=self.model if self.live else None)


def warmup():
    with httpx.Client(timeout=300, trust_env=False) as client:
        response = client.post(ENDPOINT + "/api/chat", json={
            "model": MODEL, "stream": False, "think": False, "keep_alive": "20m",
            "messages": [{"role": "user", "content": "请只回答数字 1。"}], "options": {"num_predict": 8}})
        response.raise_for_status()
        if not response.json().get("done"):
            raise RuntimeError("预热未成功")


def experiment(dataset: dict, *, live: bool, rounds: int, output: Path | None = None,
               answers: Path | None = None, followup_only: bool = False):
    payload = dict(dataset=dataset["name"], mode="live" if live else "simulated", rounds=rounds,
                   model=MODEL if live else None, provider="ollama" if live else "fixture",
                   max_tokens=MAX_TOKENS, context_window=CONTEXT, sampling="provider_defaults",
                   thinking=False, environment="temporary SQLite WAL / ChatRunWorker", warmup_requests=int(live),
                   rows=[], counts={})
    if followup_only:
        payload.update(recheck=True, strategies=["C"])
    if answers:
        answers.parent.mkdir(parents=True, exist_ok=True)
        answers.touch(mode=0o600, exist_ok=False)
    if live:
        warmup()
    with patch.dict(os.environ, AIWS_PERSONAL_USER_ID=OWNER, AIWS_PERSONAL_FOLLOWUP="1",
                    NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost"):
        for number in range(1, rounds + 1):
            order = "C" if followup_only else ("ABC" if number % 2 else "ACB")
            for strategy in order:
                with isolated_workspace() as sessions:
                    arm = ScheduledArm(sessions, strategy, live) if strategy != "A" else None
                    rows = replay(dataset, strategy, round_number=number, arm=arm, measure=live)
                if answers and arm:
                    with answers.open("a", encoding="utf-8") as stream:
                        for row, answer, attempts in zip(rows, arm.answers, arm.replies, strict=True):
                            record = dict(strategy=strategy, round=number, case_id=row["case_id"], answer=answer)
                            if len(attempts) > 1:
                                record["answers"] = attempts
                            print(json.dumps(record, ensure_ascii=False), file=stream)
                counts = score(rows)
                payload["counts"].setdefault(strategy, []).append(counts)
                payload["rows"].extend(rows)
                print(f"第 {number} 轮 {strategy} {json.dumps(counts, ensure_ascii=False)}", flush=True)
                if output:
                    output.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
                                      encoding="utf-8")
    return payload
