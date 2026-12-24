"""TEST-016 用真实进程探针和离线协议响应验证停用旧执行后的工作区。"""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

from app.services.chat_provider_service import ChatProviderService
from backend.tests import test_workspace_schedules as unit


class AdapterTest(unittest.IsolatedAsyncioTestCase):
    @patch.dict(os.environ, AIWS_LEGACY_EXECUTION="0")
    async def test_only_provider_streams(self):
        paths = []

        async def respond(_, request):
            self.assertTrue(json.loads(request.content)["stream"])
            paths.append(request.url.path)
            if request.url.path == "/api/chat":
                return httpx.Response(200, json={"message": {"content": "OK"}, "done": True})
            if request.url.path == "/v1/messages":
                chunk = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "OK"}}
            else:
                chunk = {"id": "test", "object": "chat.completion.chunk", "model": "offline", "created": 1,
                         "choices": [{"index": 0, "delta": {"content": "OK"}, "finish_reason": "stop"}]}
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", respond):
            for provider in ("ollama", "anthropic", "openai-compatible", "vllm"):
                with self.subTest(provider=provider):
                    response = ChatProviderService().stream_chat(provider_type=provider, base_url="https://mock.invalid",
                        api_key="test", model_name="offline", messages=[{"role": "user", "content": "test"}],
                        temperature=0.2, top_p=0.9, max_tokens=32)
                    self.assertEqual([item async for item in response], ["OK"])
        self.assertEqual(paths, ["/api/chat", "/v1/messages", "/chat/completions", "/chat/completions"])


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL") and os.getenv("TEST_REDIS_URL"), "需要隔离 PostgreSQL 和 Redis")
class StartupTest(unittest.TestCase):
    def test_without_legacy_roles(self):
        engine = unit.PostgresScheduleTests.database(self)
        self.addCleanup(engine.dispose)
        url = engine.url
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AIWS_OPENCLAW", "AIWS_FEISHU", "AIWS_STUDIO_BRIDGE"))}
        root = self.enterContext(tempfile.TemporaryDirectory())
        env.update(POSTGRES_DB=url.database, POSTGRES_HOST=url.host, POSTGRES_PORT=str(url.port or 5432),
                   POSTGRES_USER=url.username, POSTGRES_PASSWORD=url.password or "", APP_ENV="test",
                   KNOWLEDGE_REDIS_URL=env["TEST_REDIS_URL"], MEMORY_REDIS_URL=env["TEST_REDIS_URL"],
                   AIWS_LEGACY_EXECUTION="0", AIWS_PERSONAL_USER_ID="owner", PYTHON_DOTENV_DISABLED="1",
                   UPLOAD_DIR=root, AIWS_RUN_DIR=root)
        cwd = Path(__file__).resolve().parents[1]
        options = dict(env=env, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        command = [sys.executable, "-m"]
        subprocess.run([*command, "scripts.run_personal_worker"], timeout=45, check=True, **options)
        self.assertNotEqual(subprocess.run(["bash", "../integrations/openclaw/run.sh", "start"],
                                            timeout=5, **options).returncode, 0)
        self.assertFalse((Path(root) / "personal-openclaw").exists())
        sock = self.enterContext(socket.socket())
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]

        def stop(proc):
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

        worker = subprocess.Popen([*command, "scripts.run_agent_worker"], **options)
        self.addCleanup(stop, worker)
        api = subprocess.Popen([*command, "uvicorn", "app.main:app", "--fd", str(sock.fileno())],
                               pass_fds=(sock.fileno(),), **options)
        self.addCleanup(stop, api)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=3, trust_env=False) as client:
            end = time.monotonic() + 60
            while time.monotonic() < end:
                self.assertIsNone(worker.poll())
                self.assertIsNone(api.poll())
                try:
                    if client.get("/health/workers").status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.25)
            for name in ("live", "ready", "workers", "runtime"):
                response = client.get("/health/" + name)
                self.assertEqual(response.status_code, 200, name)
            state = response.json()
            self.assertEqual(state["personal_worker"], "disabled")
            self.assertEqual(state["database_version"], state["schema_head"])
            self.assertIn(client.get("/api/assistant/status").status_code, (401, 403))
