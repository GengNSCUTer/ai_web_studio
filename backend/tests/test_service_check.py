import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

# 同时支持仓库根目录与 backend 目录的 unittest 入口。
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from deploy.check_services import inspect_services


class ServiceCheckTest(unittest.TestCase):
    @patch("deploy.check_services.subprocess.run")
    @patch("deploy.check_services.httpx.get")
    def test_external_redis_does_not_trigger_false_alarm(self, get, run):
        get.return_value = httpx.Response(200, json={"checks": {}})
        states = "\n".join(f"{role} RUNNING pid 1" for role in
                           ("backend", "frontend", "knowledge-worker", "memory-worker", "summary-worker", "agent-worker"))
        run.return_value = subprocess.CompletedProcess([], 3, stdout=states + "\nredis STOPPED", stderr="")
        self.assertTrue(inspect_services(backend="http://backend", frontend="http://frontend")["ok"])

    @patch("deploy.check_services.subprocess.run")
    @patch("deploy.check_services.httpx.get")
    def test_proxy_failure_is_reported_even_when_homepage_opens(self, get, run):
        # 按地址模拟故障，新增 Worker 探针不应耗尽固定的响应列表。
        get.side_effect = lambda url, **kwargs: httpx.Response(
            503 if url == "http://frontend/api/health/ready" else 200,
            json={"checks": {}},
        )
        run.return_value = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        report = inspect_services(backend="http://backend", frontend="http://frontend")
        self.assertTrue(report["checks"]["frontend"]["ok"])
        self.assertFalse(report["checks"]["frontend_proxy"]["ok"])
        self.assertFalse(report["ok"])


class StrictServiceCheckTest(unittest.TestCase):
    def setUp(self):
        self.state = {
            "code_version": "3f2ac4e123ab", "schema_head": "20261224_06", "database_version": "20261224_06",
            "personal_worker": "disabled", "legacy_execution": False, "detail": "sensitive-value",
        }
        self.roles = dict.fromkeys(("backend", "frontend", "knowledge-worker", "memory-worker",
                                    "summary-worker", "agent-worker"), "RUNNING")
        self.roles.update({"openclaw-gateway": "STOPPED", "personal-agent-worker": "STOPPED", "redis": "STOPPED"})
        self.options = dict(expect_code="3f2ac4e123ab", expect_schema="20261224_06", expect_legacy_disabled=True)

    def check(self, options=None, *, runtime=None, extra="", returncode=3):
        def get(url, **kwargs):
            if url.endswith("/health/runtime"):
                if runtime is not None:
                    return runtime
                return httpx.Response(200, json=self.state)
            return httpx.Response(200, json={"checks": {"redis": {"status": "ok", "latency_ms": 1,
                                                                  "error": "sensitive-value"},
                                                        "sensitive-value": "private"}})

        stdout = "\n".join(f"{name} {status} sensitive-value" for name, status in self.roles.items()) + extra
        with patch("deploy.check_services.subprocess.run", return_value=subprocess.CompletedProcess([], returncode, stdout=stdout)), \
                patch("deploy.check_services.httpx.get", side_effect=get) as probe:
            options = self.options if options is None else options
            report = inspect_services(backend="http://backend", frontend="http://frontend", **options)
            self.assertEqual(probe.call_count, 5 if options else 4)
            self.assertNotIn("sensitive-value", str(report))
            return report

    def test_flags_are_optional_and_independent(self):
        self.assertTrue(self.check()["ok"])
        self.roles["openclaw-gateway"] = "RUNNING"
        self.assertTrue(self.check({})["ok"])
        self.assertTrue(self.check({"expect_schema": "20261224_06"})["ok"])
        self.assertTrue(self.check({"expect_code": "3f2ac4e123ab"})["ok"])
        self.assertFalse(self.check({"expect_legacy_disabled": True})["ok"])

    def test_exact_versions_and_explicit_disable_required(self):
        for key, value in (("legacy_execution", True), ("legacy_execution", 0), ("legacy_execution", "false"),
                           ("personal_worker", "ready"), ("personal_worker", "unavailable"),
                           ("code_version", "unknown"), ("code_version", "3f2ac4e123ab9"),
                           ("schema_head", "20261224_05"), ("database_version", "20261224_05")):
            with self.subTest(key=key, value=value), patch.dict(self.state, {key: value}):
                self.assertFalse(self.check()["checks"]["runtime"]["ok"])
        for key in list(self.state.keys() - {"detail"}):
            with self.subTest(missing=key), patch.dict(self.state):
                del self.state[key]
                self.assertFalse(self.check()["ok"])
        for version in ("3f2ac4e", "b" * 40):
            with patch.dict(self.state, code_version=version):
                self.assertTrue(self.check({"expect_code": version})["ok"])
        for version in ("unknown", "3f2ac4", "c" * 41, "", "sensitive-value"):
            with patch.dict(self.state, code_version=version):
                self.assertFalse(self.check({"expect_code": version})["ok"])

    def test_controller_error_with_partial_output_cannot_pass(self):
        for code in (-9, 1, 2, 4):
            report = self.check(returncode=code)
            self.assertFalse(report["ok"])
            self.assertEqual(report["checks"]["processes"]["status"], "unavailable")

    def test_unavailable_runtime_cannot_pass(self):
        for response in (httpx.Response(200, json=[]), httpx.Response(200, text="sensitive-value"),
                         httpx.Response(503, json=self.state)):
            self.assertFalse(self.check(runtime=response)["ok"])

    def test_missing_ambiguous_or_unhealthy_roles_are_not_stopped(self):
        for role in ("personal-agent-worker", "openclaw-gateway"):
            for state in ("RUNNING", "STARTING", "STOPPING", "FATAL", "EXITED", "BACKOFF", "UNKNOWN", "sensitive-value"):
                with self.subTest(role=role, state=state), patch.dict(self.roles, {role: state}):
                    self.assertFalse(self.check()["ok"])
            with patch.dict(self.roles):
                del self.roles[role]
                report = self.check()
                self.assertFalse(report["ok"])
                self.assertEqual(report["checks"]["processes"]["states"][role], "MISSING")
            self.assertFalse(self.check(extra=f"\n{role} RUNNING\n{role} STOPPED")["ok"])

    def test_retired_roles_can_be_absent_only_with_confirmed_runtime_and_current_workers(self):
        del self.roles["personal-agent-worker"], self.roles["openclaw-gateway"]
        options = {"expect_legacy_disabled": True}
        result = self.check(options)
        self.assertTrue(result["ok"])
        for role in ("personal-agent-worker", "openclaw-gateway"):
            self.assertEqual(result["checks"]["processes"]["states"][role], "ABSENT")
        for field, value in (("legacy_execution", True), ("personal_worker", "ready")):
            with patch.dict(self.state, {field: value}):
                self.assertFalse(self.check(options)["ok"])
            with patch.dict(self.state):
                del self.state[field]
                self.assertFalse(self.check(options)["ok"])
        for role in ("personal-agent-worker", "openclaw-gateway"):
            self.assertFalse(self.check(options, extra=f"\n{role} RUNNING")["ok"])
            self.assertFalse(self.check(options, extra=f"\n{role}")["ok"])
        for role in self.roles.keys() - {"redis"}:
            with patch.dict(self.roles):
                del self.roles[role]
                self.assertFalse(self.check(options)["ok"])

    def test_retired_runtime_ignores_legacy_environment(self):
        import os
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.routes.health import router

        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client, patch("app.services.personal_health._connect_postgres",
                                             side_effect=RuntimeError("sensitive-value")):
            for switch, owner in (("1", "owner"), ("1", ""), ("0", "owner")):
                with patch.dict(os.environ, AIWS_LEGACY_EXECUTION=switch, AIWS_PERSONAL_USER_ID=owner):
                    response = client.get("/health/runtime")
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn("sensitive-value", response.text)
                    self.assertEqual(response.json()["personal_worker"], "disabled")
                    self.assertIs(response.json()["legacy_execution"], False)
