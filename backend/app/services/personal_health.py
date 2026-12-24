"""运行时可选组件诊断。仅返回版本和存活状态。"""

import json
import os
import re
import subprocess
from pathlib import Path

from alembic.script import ScriptDirectory

from app.core.migrations import migration_config
from app.services.health_service import _connect_postgres
from app.services.personal_tasks import legacy_execution, owner_id


def _version():
    value = os.getenv("AIWS_CODE_VERSION", "")
    if not value:
        try:
            value = subprocess.check_output(["git", "rev-parse", "--short=12", "HEAD"],
                                            cwd=Path(__file__).resolve().parents[3],
                                            stderr=subprocess.DEVNULL, timeout=2, text=True).strip()
        except (OSError, subprocess.SubprocessError):
            return "unknown"
    return value if re.fullmatch("[a-fA-F0-9]{7,40}", value) else "unknown"


CODE_VERSION = _version()


def runtime():
    legacy = legacy_execution()
    uid = owner_id() if legacy else ""
    result = dict(code_version=CODE_VERSION, schema_head=ScriptDirectory.from_config(migration_config()).get_current_head(),
                  database_version=None, legacy_execution=legacy, sandbox_worker="unavailable",
                  personal_worker="unavailable" if uid else "disabled")
    try:
        with _connect_postgres() as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            version = conn.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
            result["database_version"] = version[0] if version else None
            sandbox = conn.execute("""SELECT runtime_policy_json FROM sandbox_worker_states
                    WHERE status = 'ready' AND detail = 'opensandbox' AND runtime_policy_json IS NOT NULL
                    AND heartbeat_at >= CURRENT_TIMESTAMP - INTERVAL '30 seconds'
                    ORDER BY heartbeat_at DESC LIMIT 1""").fetchone()
            if sandbox and json.loads(sandbox[0]):
                result["sandbox_worker"] = "ready"
            if uid and conn.execute("""SELECT EXISTS (SELECT 1 FROM personal_worker_state
                    WHERE user_id = %s AND heartbeat >= CURRENT_TIMESTAMP - INTERVAL '45 seconds')""", (uid,)).fetchone()[0]:
                result["personal_worker"] = "ready"
    except Exception:
        pass
    return result
