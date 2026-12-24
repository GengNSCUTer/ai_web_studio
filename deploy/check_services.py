"""检查依赖、Worker 心跳、前端与受管进程；只输出状态，不打印连接凭据。"""

import argparse
import json
import re
import subprocess
from pathlib import Path

import httpx


REQUIRED = {"backend", "frontend", "knowledge-worker", "memory-worker", "summary-worker", "agent-worker"}
LEGACY = {"openclaw-gateway", "personal-agent-worker"}
STATES = {"STOPPED", "STARTING", "RUNNING", "BACKOFF", "STOPPING", "EXITED", "FATAL", "UNKNOWN"}


def _dependencies(payload):
    # 不直接透传探针的任意字段或错误详情。
    checks = payload.get("checks", {}) if isinstance(payload, dict) else {}
    if not isinstance(checks, dict):
        return {}
    result = {}
    for key in ("postgres", "redis", "durable_worker", "chat_worker"):
        item = checks.get(key)
        if not isinstance(item, dict):
            continue
        status = item.get("status")
        result[key] = {"status": status if status in ("ok", "unavailable") else "unknown"}
        latency = item.get("latency_ms")
        if type(latency) in (int, float) and 0 <= latency <= 60000:
            result[key]["latency_ms"] = latency
    return result


def _runtime(backend, code, schema, legacy_disabled):
    try:
        response = httpx.get(f"{backend}/health/runtime", timeout=5, follow_redirects=False, trust_env=False)
        payload = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        payload = None
    if not isinstance(payload, dict):
        return {"ok": False, "status": "unavailable"}
    matches = {}
    if code is not None:
        matches["code_version"] = bool(re.fullmatch(r"[0-9a-fA-F]{7,40}", code) and payload.get("code_version") == code)
    if schema is not None:
        valid = bool(schema.strip() and schema.lower() != "unknown")
        for key in ("schema_head", "database_version"):
            matches[key] = valid and payload.get(key) == schema
    if legacy_disabled:
        matches["legacy_execution_disabled"] = payload.get("legacy_execution") is False
        matches["personal_worker_disabled"] = payload.get("personal_worker") == "disabled"
    return {"ok": all(matches.values()), "matches": matches}


def _processes(legacy_disabled):
    watched = REQUIRED | LEGACY if legacy_disabled else REQUIRED
    try:
        result = subprocess.run(
            ["bash", str(Path(__file__).with_name("run_services.sh")), "ctl", "status"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return {"ok": False, "status": "unavailable"}
    if result.returncode not in (0, 3) or not result.stdout:
        return {"ok": False, "status": "unavailable"}
    states = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if not parts or parts[0] not in watched:
            continue
        role, state = parts[0], parts[1] if len(parts) > 1 else "UNKNOWN"
        states[role] = state if role not in states and state in STATES else "UNKNOWN"
    # 新配置移除了两个旧角色。过渡配置中仍有旧角色时，必须能核实两者都已停止。
    ok = all(states.get(name) == "RUNNING" for name in REQUIRED)
    if legacy_disabled:
        if LEGACY.intersection(states):
            ok = ok and all(states.get(name) == "STOPPED" for name in LEGACY)
        else:
            states.update(dict.fromkeys(LEGACY, "ABSENT"))
    return {
        "ok": ok,
        "states": {name: states.get(name, "MISSING") for name in sorted(watched)},
    }


def inspect_services(*, backend: str, frontend: str, expect_code: str | None = None,
                     expect_schema: str | None = None, expect_legacy_disabled: bool = False) -> dict:
    checks = {}
    for name, url in (("backend", f"{backend}/health/ready"), ("frontend", f"{frontend}/"),
                      ("frontend_proxy", f"{frontend}/api/health/ready"),
                      ("durable_worker", f"{backend}/health/workers")):
        try:
            response = httpx.get(url, timeout=5, follow_redirects=True, trust_env=False)
            checks[name] = {"ok": response.status_code == 200}
            if name in {"backend", "durable_worker"} and response.status_code in (200, 503):
                checks[name]["dependencies"] = _dependencies(response.json())
        except (httpx.HTTPError, ValueError):
            checks[name] = {"ok": False}
    if expect_code is not None or expect_schema is not None or expect_legacy_disabled:
        checks["runtime"] = _runtime(backend, expect_code, expect_schema, expect_legacy_disabled)
    checks["processes"] = _processes(expect_legacy_disabled)
    return {"ok": all(value["ok"] for value in checks.values()), "checks": checks}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", default="http://127.0.0.1:32007")
    parser.add_argument("--frontend", default="http://127.0.0.1:32008")
    parser.add_argument("--expect-code", help="要求运行中的后端版本与指定的 7 到 40 位提交标识（推荐 12 位）一致")
    parser.add_argument("--expect-schema", help="要求迁移头和实际数据库版本均为指定版本")
    parser.add_argument("--expect-legacy-disabled", action="store_true", help="要求旧执行明确关闭，旧角色均已移除或均已停止")
    args = parser.parse_args()
    result = inspect_services(backend=args.backend.rstrip("/"), frontend=args.frontend.rstrip("/"),
                              expect_code=args.expect_code, expect_schema=args.expect_schema,
                              expect_legacy_disabled=args.expect_legacy_disabled)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    raise SystemExit(0 if result["ok"] else 1)
