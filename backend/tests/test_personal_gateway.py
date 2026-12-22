"""用本机模拟网关检查握手、消息终态与外发断连边界。"""

import json
import os
import unittest
from unittest.mock import patch

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosedError

from app.services import personal_gateway as gateway


class GatewayTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.history = None
        self.disconnect = ""
        server = await self.enterAsyncContext(serve(self.handle, "127.0.0.1", 0))
        self.enterContext(patch.dict(
            os.environ, AIWS_OPENCLAW_URL=f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}",
            AIWS_OPENCLAW_TOKEN="test-gateway", AIWS_STUDIO_BRIDGE_TOKEN="test-bridge",
            AIWS_FEISHU_OPEN_ID="ou_test",
        ))

    async def handle(self, ws):
        await ws.send(json.dumps(dict(event="connect.challenge", payload={"nonce": "n"})))
        try:
            await self.respond(ws)
        except ConnectionClosedError as exc:
            # 失败关闭的用例在发现不可信回执时主动断开。
            if not self.history or not exc.rcvd or exc.rcvd.code != 1011:
                raise

    async def respond(self, ws):
        async for raw in ws:
            req = json.loads(raw)
            method = req["method"]
            self.requests.append(req)
            if method == self.disconnect:
                return

            async def response(payload):
                await ws.send(json.dumps(dict(type="res", id=req["id"], ok=True, payload=payload)))

            if method == "connect":
                await response({"type": "hello-ok", "auth": {"scopes": ["operator.write"]}})
            elif method == "chat.history":
                await response(self.history)
            elif method == "chat.message.get":
                await response({"ok": True, "message": self.full})
            elif method == "agent" and self.history is not None:
                await response({"status": "accepted"})
                error = {"code": "UNAVAILABLE", "message": "Input completion retry conflicts with the committed input"}
                await ws.send(json.dumps(dict(type="res", id=req["id"], ok=False, error=error)))
            elif method == "agent":
                await response({"status": "accepted"})
                await ws.send(json.dumps({"type": "event", "event": "tick"}))
                await response({"status": "ok", "result": {
                    "payloads": [{"text": "完成"}], "meta": {"agentMeta": {"usage": {"total": 77}}}
                }})
            elif method == "send":
                await response({"messageId": "om_test"})

    async def test_agent_waits_for_final_result(self):
        answer = await gateway.run_agent(session_key="agent:studio:aiws:run", prompt="测试", idempotency_key="one")
        self.assertEqual((answer, answer.usage["usage"]["total"]), ("完成", 77))
        self.assertFalse(self.requests[-1]["params"]["deliver"])
        self.assertEqual(self.requests[0]["params"]["minProtocol"], 4)

    async def test_delivery_does_not_retry_an_uncertain_receipt(self):
        self.disconnect = "connect"
        with self.assertRaises(gateway.GatewayUnavailable):
            await gateway.send_feishu(text="仅测试", idempotency_key="one")
        self.disconnect = "send"
        with self.assertRaises(gateway.GatewayError) as cm:
            await gateway.send_feishu(text="仅测试", idempotency_key="one")
        self.assertNotIsInstance(cm.exception, gateway.GatewayUnavailable)
        self.assertEqual(self.requests[-1]["params"]["to"], "user:ou_test")
        self.assertEqual(sum(r["method"] == "send" for r in self.requests), 1)

    async def test_agent_disconnection_can_retry_with_same_key(self):
        self.disconnect = "agent"
        params = dict(session_key="agent:studio:aiws:run", prompt="测试", idempotency_key="same")
        with self.assertRaises(gateway.GatewayUnavailable):
            await gateway.run_agent(**params)
        self.disconnect = ""
        self.assertEqual(await gateway.run_agent(**params), "完成")
        self.assertEqual(self.requests[1]["params"], self.requests[3]["params"])

    async def test_reject_untrusted_configuration(self):
        with self.assertRaises(gateway.GatewayError):
            await gateway.abort_agent(session_key="agent:studio:feishu:direct:ou_test")
        with patch.dict(os.environ, AIWS_OPENCLAW_URL="ws://127.0.0.1:80@remote"):
            self.assertFalse(gateway.gateway_configured())
        with patch.dict(os.environ, AIWS_OPENCLAW_TOKEN="test-bridge"):
            self.assertFalse(gateway.gateway_configured())
        self.assertFalse(self.requests)

    async def test_recover_only_exact_committed_turn_after_restart(self):
        session = "agent:studio:aiws:run"
        params = dict(session_key=session, prompt="重试时已变更时间", idempotency_key="run:0")
        user = dict(role="user", idempotencyKey="run:0:user")
        answer = {"role": "assistant", "stopReason": "stop", "__openclaw": {"runId": "run:0", "id": "msg"},
                  "usage": {"totalTokens": 44}, "content": [{"type": "text", "text": "摘要"}]}
        self.full = {**answer, "content": [{"type": "text", "text": "第一轮完整回答"}]}
        self.history = dict(sessionKey=session, sessionId="s", messages=[
            user, answer, dict(role="user", idempotencyKey="run:1:user"),
            {**answer, "__openclaw": {"runId": "run:1", "id": "other"}},
        ])
        reply = await gateway.run_agent(**params)
        self.assertEqual((reply, reply.usage["usage"]["total"]), ("第一轮完整回答", 44))
        self.assertEqual(self.requests[-1]["params"]["messageId"], "msg")
        self.assertEqual(self.requests[-1]["params"]["sessionId"], "s")
        self.full["__openclaw"] = {"runId": "run:1", "id": "msg"}
        with self.assertRaises(gateway.GatewayError):
            await gateway.run_agent(**params)
        for key, messages in [
            (session + "x", [user, answer]), (session, [user, user, answer]),
            (session, [user, {**answer, "stopReason": "aborted"}]),
            (session, [user, {**answer, "__openclaw": {"runId": "other"}}]),
        ]:
            self.history = dict(sessionKey=key, sessionId="s", messages=messages)
            with self.assertRaises(gateway.GatewayError):
                await gateway.run_agent(**params)
            self.assertEqual(self.requests[-1]["method"], "chat.history")
