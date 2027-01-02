"""首次目标不可用允许改查目录，旧回执、权限拒绝与接管仍须拒绝。"""

from dataclasses import replace
import unittest
from unittest.mock import patch

from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceToolSetting
from app.services.chat_tool_runtime import ChatToolStateUnavailable
from app.services.tool_invocation_runtime import InvocationRuntimeError
from app.services.tools.executor import ToolExecutor
from app.services.tools.run_policy import resolve_tool_run_policy
from app.services.tools.schemas import ToolPlan
from app.services.tools.workflow import ToolRunCallLedger, ToolWorkflowService
from backend.tests import test_chat_tool_recovery as recovery


class FirstLookupTests(unittest.IsolatedAsyncioTestCase):
    setUp = recovery.ChatToolRecoveryTest.setUp
    tearDown = recovery.ChatToolRecoveryTest.tearDown
    fixture = recovery.ChatToolRecoveryTest.fixture
    create = recovery.ChatToolRecoveryTest.create
    call = recovery.ChatToolRecoveryTest.call
    tool = recovery.ChatToolRecoveryTest.tool
    expire_and_claim = recovery.ChatToolRecoveryTest.expire_and_claim

    def setup_auto(self, db):
        self.rid, _, self.store = self.fixture()
        self.store.policy = resolve_tool_run_policy("auto").to_public_dict()
        self.executor = ToolExecutor(db=db, user_id="u", project_id="p", original_task="读取项目文件")

    async def request(self, file_id, *, key="workspace.files.read", prior=(), round_index=1):
        call = replace(self.tool("read", key), arguments={"file_id": file_id})
        return await self.store.checkpoint_reply(self.executor.execute, call, expected=self.executor,
                                                 round_index=round_index, prior_sources=prior)

    async def test_first_unavailable_targets_have_identical_safe_response(self):
        with self.sessions() as db:
            self.setup_auto(db)
            for name, uid, fid in (("notes.txt", "v", "foreign"), (".env", "u", "sensitive")):
                db.add(ProjectFile(id=fid, user_id=uid, project_id="p", kind="text", mime_type="text/plain",
                                   file_name=name, storage_key=f"tests/{fid}", parsed_text="private"))
            db.commit()
            with patch.object(self.executor.adapter_runner, "run") as handler:
                failures = []
                for fid in ("missing", "foreign", "sensitive"):
                    reply = await self.request(fid)
                    result = reply["response"]
                    self.assertFalse(result.sources or result.retryable)
                    self.assertFalse(any(event.type == "tool_call_start" for event in reply["events"]))
                    failures.append((result.status, result.error_message, reply["events"]))
                self.assertEqual(failures[0], failures[1])
                self.assertEqual(failures[1], failures[2])
                self.assertEqual(failures[0][0], "error")
                handler.assert_not_called()
                self.assertEqual(self.store.attempts_used(), 0)

    async def test_missing_does_not_unlock_retry_or_fallback(self):
        with self.sessions() as db:
            self.setup_auto(db)
            ledger = ToolRunCallLedger()
            workflow = ToolWorkflowService(executor=self.executor, registry=self.executor.catalog)
            read = replace(self.tool("read"), arguments={"file_id": "missing"})
            downstream = self.tool("dependent", depends=["read"])
            plan = ToolPlan("test", "auto", True, True, [read, downstream], fallback_tool_key="workspace.files.list")
            options = dict(plan=plan, query="读取资料", call_ledger=ledger)
            calls = []

            async def invoke(call):
                calls.append(call.tool_key)
                reply = await self.request("missing")
                return reply["response"], reply["events"]

            for first in (True, False):
                wave = workflow.start_round(**options, max_parallel_calls=1)
                while wave["pending"]:
                    await workflow.run_wave(wave, **options, deadline=None, dispatch=lambda c: lambda: invoke(c))
                result = workflow.finish_round(wave, plan)
                failed, blocked = result.step_outcomes
                self.assertEqual(failed.error_category, "tool_execution_failed" if first else "duplicate_across_run")
                self.assertFalse(failed.retryable or failed.unlocks_strict_dependents or result.sources)
                self.assertEqual(blocked.execution_status, "blocked")
            self.assertEqual(calls, ["workspace.files.read"])

    async def test_denials_and_resumed_calls_do_not_get_first_lookup_treatment(self):
        with self.sessions() as db:
            self.setup_auto(db)
            with self.assertRaises(ChatToolStateUnavailable):
                await self.request("missing", key="workspace.files.search")
            disabled = WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False)
            db.add(disabled)
            db.commit()
            with self.assertRaises(ChatToolStateUnavailable):
                await self.request("missing")
            db.delete(disabled)
            db.commit()
            self.store = self.expire_and_claim(self.rid)
            self.store.policy = resolve_tool_run_policy("auto").to_public_dict()
            with self.assertRaises(ChatToolStateUnavailable):
                await self.request("missing")

    async def test_old_receipt_and_prior_attempt_never_authorize_revoked_file(self):
        with self.sessions() as db:
            self.setup_auto(db)
            reply = await self.request("f")
            sources = reply["response"].sources
            self.assertEqual(len(sources), 1)
            db.get(ProjectFile, "f").file_name = ".env"
            db.commit()
            with self.assertRaises(ChatToolStateUnavailable):
                await self.request("f", round_index=2)
            with self.assertRaises(ChatToolStateUnavailable):
                await self.request("f", prior=sources, round_index=2)
            with self.assertRaises(InvocationRuntimeError):
                self.store.hydrate_evidence([sources], self.executor)
            self.assertEqual(self.store.attempts_used(), 1)
