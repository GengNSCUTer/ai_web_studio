"""运行个人助手的独立调度与投递进程。"""

import asyncio
import signal

from app.core.database import SessionLocal
from app.core.startup import ensure_runtime_schema
from app.services.personal_worker import PersonalWorker


async def main():
    worker = PersonalWorker(SessionLocal)
    if not worker.uid:
        return
    ensure_runtime_schema()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, worker.stop.set)
    await worker.run()


if __name__ == "__main__":
    asyncio.run(main())
