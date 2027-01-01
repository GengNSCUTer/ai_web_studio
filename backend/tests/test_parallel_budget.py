"""隔离 SQLite，只替换模型。十一份文件分别触发普通和共享预算的收尾路径。"""

import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sqlalchemy import create_engine, select

from app.api.routes.chat_runs import router
from app.core.config import settings
from app.core.database import Base
from app.models.chat_run import ChatBranch, ChatRun
from app.models.project_file import ProjectFile
from app.models.user_setting import UserSetting
from app.services.chat_provider_service import ChatProviderService, ChatStreamEvent
from app.services.chat_run_worker import ChatRunWorker
from backend.tests import test_workspace_schedules as unit


class ParallelBudget(unit.Fixture):
    def database(self):
        # 并发读取会在各自的事务里补建文件版本，不能与租约检查共用同一条 SQLite 连接。
        root = self.enterContext(TemporaryDirectory())
        engine = create_engine(f"sqlite:///{root}/parallel.db", connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        return engine

    def setUp(self):
        super().setUp()
        self.client.app.include_router(router)
        self.enterContext(patch.dict(os.environ, AIWS_PARALLEL_ANALYSIS="1"))
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(patch("app.services.tools.providers.agent_artifacts.settings", replace(settings, upload_dir=root)))
        folder = Path(root) / "owner"
        folder.mkdir()
        self.files = {f"group{i:02d}": f"第{i}组新增{i*3}个样本" for i in range(1, 12)}
        with self.sessions.begin() as db:
            db.add(UserSetting(user_id="owner", provider_type="ollama", default_model="offline"))
            for key, text in self.files.items():
                name = key + ".txt"
                (folder / name).write_text(text)
                db.add(ProjectFile(id=key, user_id="owner", project_id="p", kind="text",
                                   storage_key="owner/" + name, file_name=name, parsed_text=text))

    def execute(self, *, parallel=True, batch=False, reject=False):
        keys = list(self.files)
        progress, reads, phases = [], [], []
        count = 11 if batch or not parallel else 10
        labels = [f"[T{i}]" for i in range(1, count+1)]
        answer = ("各组新增样本合计198个" if count == 11 else "前十组合计165个，第十一组尚未核实") + "".join(labels) + "。"

        async def complete(**options):
            messages = options["messages"]
            data = json.loads(messages[-1]["content"])
            if "审核候选回答" in messages[0]["content"]:
                phases.append("review")
                self.assertNotIn("citation_issues", data)
                self.assertEqual(data["answer"], answer)
                evidence = {item["citation_label"]: item["display_text"] for item in data["evidence"]}
                self.assertEqual(list(evidence), labels)
                for label, key in zip(labels, keys):
                    self.assertIn(self.files[key], evidence[label])
                decision = dict(supported=False, revision="未经二审的修订") if reject else dict(supported=True)
                if "body_labels" in data:
                    self.assertEqual(data["body_labels"], labels)
                    decision["check"] = dict(expected=None, exact=False, labels=labels,
                                             verdict="conflict" if reject else "match")
                return json.dumps(decision)
            phases.append("planner")
            progress.append(data["progress"])
            # 模拟模型按剩余轮次在最后一轮合并两个独立读取，或始终每轮只读一个。
            size = 2 if batch and not progress[-1]["remaining_planning_rounds"] else 1
            pending = keys[len(reads):len(reads)+size]
            reads.extend(pending)
            calls = [dict(id=key, tool_key="workspace.files.read", arguments=dict(file_id=key)) for key in pending]
            return json.dumps(dict(action="call", calls=calls) if calls else dict(action="finish"))

        async def native(**options):
            return await complete(**options), []

        async def stream(**options):
            phases.append("generate")
            self.assertEqual(sum(text in str(options["messages"]) for text in self.files.values()), count)
            yield ChatStreamEvent("answer_delta", answer)
            yield ChatStreamEvent("provider_finish", data={"finish_reason": "stop"})

        for key, provider in (("complete_chat", complete), ("complete_tool_chat", native), ("stream_chat_events", stream)):
            self.enterContext(patch.object(ChatProviderService, key, side_effect=provider))
        response = self.client.post("/chat/runs", json=dict(conversation_id="source", client_request_id="parallel",
            content="请逐个读取以下工作区文件并统计各组新增样本总数：" + "、".join(k+".txt" for k in keys),
            tool_run_mode="auto", parallel_analysis=parallel))
        self.assertEqual(response.status_code, 202, response.text)
        self.assertTrue(asyncio.run(ChatRunWorker(session_factory=self.sessions).run_once("interactive")))
        with self.sessions() as db:
            run = db.get(ChatRun, response.json()["id"])
            self.assertEqual(phases, ["planner"] * (10 if parallel else 12) + ["generate", "review"], run.error_code)
            self.assertIsNone(db.scalar(select(ChatBranch)))
            if parallel:
                self.assertEqual((run.branch_requests, run.branch_tools), (12, count))
                self.assertEqual([p["remaining_planning_rounds"] for p in progress], list(reversed(range(10))))
                self.assertEqual([p["remaining_tool_calls"] for p in progress], list(range(12, 2, -1)))
            else:
                self.assertIsNone(run.branch_requests)
            if reject:
                self.assertEqual((run.status, run.content, run.error_code), ("failed", "", "branch_budget_exhausted"))
            else:
                self.assertEqual((run.status, run.content), ("succeeded", answer), run.error_code)

    def test_auto_without_shared_limit(self):
        self.execute(parallel=False)

    def test_parallel_partial_with_review(self):
        self.execute()

    def test_parallel_batched_reads(self):
        self.execute(batch=True)

    def test_revision_without_review_budget_stays_private(self):
        self.execute(reject=True)
