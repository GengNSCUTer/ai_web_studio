"""独立 Agent Worker 进程入口。"""

import asyncio
import os
import signal

from app.core.database import SessionLocal, engine
from app.core.startup import ensure_runtime_schema
from app.services.agent_worker import AgentWorker
from app.services.durable_checkpoint_service import checkpoint_pool_lifespan
from app.services.provider_client_pool import start_provider_client_pool, close_provider_client_pool


async def main():
    ensure_runtime_schema()
    worker = AgentWorker(session_factory=SessionLocal, owner=os.getenv("AGENT_WORKER_ID") or None,
        background_poll_seconds=float(os.getenv("AGENT_WORKER_POLL_SECONDS", "1")))
    for signum in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(signum, worker.request_stop)
    start_provider_client_pool()
    try:
        async with checkpoint_pool_lifespan(engine.url):
            await worker.run_forever()
    finally:
        await close_provider_client_pool()


if __name__ == "__main__":
    asyncio.run(main())
