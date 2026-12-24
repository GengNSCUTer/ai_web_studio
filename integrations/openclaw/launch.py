"""在替换为 Gateway 进程之前读取唯一绑定用户的模型配置。"""

import os
import sys
import stat
from pathlib import Path

from dotenv import dotenv_values


PROVIDER = ("AIWS_OPENCLAW_BASE_URL", "AIWS_OPENCLAW_MODEL", "AIWS_OPENCLAW_API_KEY")
GATEWAY_KEYS = (
    "AIWS_OPENCLAW_TOKEN", "AIWS_OPENCLAW_URL", "AIWS_STUDIO_BRIDGE_URL", "AIWS_STUDIO_BRIDGE_TOKEN",
    "AIWS_FEISHU_APP_ID", "AIWS_FEISHU_APP_SECRET", "AIWS_FEISHU_OPEN_ID",
)


def owner_provider():
    import psycopg

    from app.core.config import settings
    from app.services.secret_service import SecretService

    owner = os.getenv("AIWS_PERSONAL_USER_ID", "").strip()
    if not owner:
        raise ValueError("未绑定本人")
    with psycopg.connect(host=settings.postgres_host, port=settings.postgres_port,
                         dbname=settings.postgres_db, user=settings.postgres_user,
                         password=settings.postgres_password, connect_timeout=8) as db:
        db.read_only = True
        row = db.execute(
            "SELECT api_base_url, default_model, api_key FROM user_settings "
            "WHERE user_id = %s AND provider_type = 'openai-compatible'", (owner,),
        ).fetchone()
    if not row:
        raise ValueError("未找到兼容模型")
    return row[0], row[1], SecretService().decrypt(row[2])


def temporary_directory(config, state):
    if "AIWS_OPENCLAW_TMPDIR" not in config:
        return str(state / "tmp")
    path = Path(config["AIWS_OPENCLAW_TMPDIR"] or "")
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("临时目录须为无软链的绝对路径")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("临时目录须由当前用户拥有且权限为 0700")
    return str(path)


def gateway_env(config, state):
    mode = config.get("AIWS_OPENCLAW_USE_OWNER_PROVIDER", "false")
    if mode not in ("true", "false"):
        raise ValueError("模式无效")
    if mode == "true":
        if any(name in config for name in PROVIDER):
            raise ValueError("绑定模式不允许覆盖账号配置")
        values = owner_provider()
    else:
        values = [config.get(name) for name in PROVIDER]
    if not all(value and value.strip() for value in values):
        raise ValueError("模型配置不完整")
    env = {key: config[key] for key in GATEWAY_KEYS if config.get(key)}
    env.update(zip(PROVIDER, values, strict=True))
    env.update(PATH=f"{state}/node_modules/node-linux-x64/bin:/usr/bin:/bin", HOME=str(state / "home"),
               TMPDIR=temporary_directory(config, state), OPENCLAW_STATE_DIR=str(state),
               OPENCLAW_CONFIG_PATH=str(state / "openclaw.json"))
    if "AIWS_OPENCLAW_TMPDIR" in config:
        # 官方 SQLite 快照按 XDG 缓存目录分配，单设 TMPDIR 不影响其位置。
        env["XDG_CACHE_HOME"] = env["TMPDIR"]
    return env


if __name__ == "__main__":
    if os.getenv("AIWS_LEGACY_EXECUTION", "1") != "1" and sys.argv[2:3] == ["start"]:
        sys.exit("旧执行已停用")
    here = Path(__file__).resolve().parent
    sys.path.insert(0, str(here.parents[1] / "backend"))
    try:
        env = gateway_env(dotenv_values(sys.argv[1], interpolate=False), Path.cwd())
        node = str(Path.cwd() / "node_modules/node-linux-x64/bin/node")
        os.execve(node, [node, str(here / "launch.mjs"), sys.argv[2]], env)
    except Exception:
        # 驱动异常中可能含主机名、账号等信息，不打印原始异常。
        sys.exit("Gateway 启动失败，请检查安装、独立配置或本人兼容模型设置，绑定模式不得另设模型参数")
