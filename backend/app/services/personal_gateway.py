"""仅通过回环 WS 调用独立 OpenClaw，令牌、收件人均来自服务端。"""

import asyncio
import json
import os
import re
from uuid import uuid4

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from app.services.personal_tasks import legacy_execution


class GatewayError(RuntimeError):
    """配置、协议或业务错误。"""


class GatewayUnavailable(GatewayError):
    """连接中断或超时，操作结果未知。"""


class AgentReply(str):
    usage: dict


def gateway_configured() -> bool:
    if not legacy_execution():
        return False
    url = os.getenv("AIWS_OPENCLAW_URL", "")
    match = re.fullmatch(r"ws://127\.0\.0\.1:([1-9][0-9]{0,4})/?", url)
    token = os.getenv("AIWS_OPENCLAW_TOKEN", "")
    bridge = os.getenv("AIWS_STUDIO_BRIDGE_TOKEN", "")
    return bool(match and int(match[1]) <= 65535 and token.strip() and bridge.strip() and token != bridge)


def feishu_configured() -> bool:
    return gateway_configured() and bool(re.fullmatch(r"ou_[a-zA-Z0-9_-]{1,125}", os.getenv("AIWS_FEISHU_OPEN_ID", "")))


async def _request(ws, method, params):
    request_id = uuid4().hex
    await ws.send(json.dumps(dict(type="req", id=request_id, method=method, params=params)))
    while True:
        frame = json.loads(await ws.recv())
        if frame.get("type") != "res" or frame.get("id") != request_id:
            continue
        if frame.get("ok") is not True:
            error = frame.get("error") or {}
            if (method == "agent" and error.get("code") == "UNAVAILABLE"
                    and error.get("message") == "Input completion retry conflicts with the committed input"):
                return await _committed_result(ws, params["sessionKey"], params["idempotencyKey"])
            raise GatewayError(f"OpenClaw 拒绝 {method} 请求")
        payload = frame["payload"]
        # agent 的首个响应仅表示已入队，最终结果复用请求 ID。
        if method != "agent" or payload.get("status") != "accepted":
            return payload


async def _committed_result(ws, session, key):
    """网关重启后内存回执可能丢失，只读恢复此轮唯一的已完成回答。"""
    history = await _request(ws, "chat.history", {"sessionKey": session, "limit": 200})
    messages = history.get("messages", [])
    starts = [i for i, m in enumerate(messages) if m.get("role") == "user"
              and m.get("idempotencyKey") == key + ":user"]
    if history.get("sessionKey") != session or len(starts) != 1:
        raise GatewayError("无法确认网关会话或本轮输入")
    answers = []
    for message in messages[starts[0] + 1:]:
        if message.get("role") == "user":
            break
        if message.get("role") == "assistant":
            if (message.get("__openclaw") or {}).get("runId") != key:
                raise GatewayError("网关历史含其他运行")
            answers.append(message)
    if not answers or answers[-1].get("stopReason") != "stop" or any(
            m.get("stopReason") != "toolUse" for m in answers[:-1]):
        raise GatewayError("本轮没有唯一的完整回答")
    # 历史页可能截断正文。绑定物理会话、消息标识和运行标识读取全文。
    message_id = answers[-1]["__openclaw"]["id"]
    full = await _request(ws, "chat.message.get", {
        "sessionKey": session, "sessionId": history["sessionId"], "messageId": message_id, "maxChars": 8000000,
    })
    final = full.get("message") or {}
    identity = final.get("__openclaw") or {}
    if (not full.get("ok") or final.get("role") != "assistant" or final.get("stopReason") != "stop"
            or identity.get("id") != message_id or identity.get("runId") != key):
        raise GatewayError("网关历史回答无法核实")
    usage = {}
    for message in answers:
        for name, count in (message.get("usage") or {}).items():
            if name in ("input", "output", "cacheRead", "cacheWrite", "totalTokens") and isinstance(count, int):
                field = "total" if name == "totalTokens" else name
                usage[field] = usage.get(field, 0) + count
    meta = {"provider": final.get("provider"), "model": final.get("model"), "usage": usage}
    parts = [part for part in final["content"] if part.get("type") == "text"]
    return {"status": "ok", "result": {"payloads": parts, "meta": {"agentMeta": meta}}}


async def _rpc(method, params):
    if not gateway_configured():
        raise GatewayError("个人助手网关未配置")
    sending = False
    try:
        async with asyncio.timeout(620 if method == "agent" else 30):
            async with connect(os.environ["AIWS_OPENCLAW_URL"], proxy=None, max_size=8 << 20) as ws:
                async with asyncio.timeout(10):
                    challenge = json.loads(await ws.recv())
                    if challenge.get("event") != "connect.challenge" or not challenge["payload"]["nonce"]:
                        raise GatewayError("网关握手失败")
                    # v4 允许本机 gateway-client 后端使用共享令牌，不需要浏览器或设备配对。
                    hello = await _request(ws, "connect", {
                        "minProtocol": 4, "maxProtocol": 4,
                        "client": {"id": "gateway-client", "mode": "backend", "version": "1", "platform": "linux"},
                        "role": "operator", "scopes": ["operator.read", "operator.write"],
                        "auth": {"token": os.environ["AIWS_OPENCLAW_TOKEN"]},
                    })
                    if hello.get("type") != "hello-ok" or "operator.write" not in hello["auth"]["scopes"]:
                        raise GatewayError("网关未授权")
                sending = method == "send"
                return await _request(ws, method, params)
    except (OSError, WebSocketException) as exc:
        if sending:
            raise GatewayError("飞书投递结果未知，请人工核对") from exc
        raise GatewayUnavailable("网关连接中断或超时") from exc
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise GatewayError("网关响应格式错误") from exc


def _check_session(session_key):
    if not re.fullmatch(r"agent:studio:aiws:[a-zA-Z0-9_-]+", session_key):
        raise GatewayError("任务会话无效")


async def run_agent(*, session_key: str, prompt: str, idempotency_key: str) -> str:
    _check_session(session_key)
    data = await _rpc("agent", {
        "agentId": "studio", "sessionKey": session_key, "message": prompt,
        "idempotencyKey": idempotency_key, "deliver": False, "disableMessageTool": True,
        "createSessionIfMissing": True, "timeout": 600,
    })
    result = data.get("result") or {}
    meta = result.get("meta") or {}
    if data.get("status") != "ok" or meta.get("aborted") or meta.get("error"):
        raise GatewayError("个人助手执行失败")
    parts = result.get("payloads") or []
    if any(item.get("isError") for item in parts):
        raise GatewayError("个人助手未能完成请求")
    reply = AgentReply("\n".join(item["text"] for item in parts if item.get("text")).strip())
    if not reply:
        raise GatewayError("个人助手未返回文字")
    agent = meta.get("agentMeta") or {}
    reply.usage = {key: agent[key] for key in ("model", "provider", "usage") if key in agent}
    return reply


async def send_feishu(*, text: str, idempotency_key: str) -> str:
    if not feishu_configured():
        raise GatewayError("未绑定飞书")
    data = await _rpc("send", {
        "channel": "feishu", "to": "user:" + os.environ["AIWS_FEISHU_OPEN_ID"],
        "message": text, "idempotencyKey": idempotency_key,
    })
    if not data.get("messageId"):
        raise GatewayError("飞书未返回投递标识")
    return data["messageId"]


async def abort_agent(*, session_key: str) -> None:
    _check_session(session_key)
    await _rpc("chat.abort", {"sessionKey": session_key})
