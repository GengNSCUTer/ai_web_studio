"""统一调度聊天与已有后台任务，各占独立并发槽位。"""

import asyncio
import logging

from app.core.config import settings
from app.services.chat_run_worker import ChatRunWorker
from app.services.durable_tool_runtime import BackgroundAgentWorker
from app.services.durable_worker_registry import DurableWorkerRegistry
from app.services.workspace_artifact_delivery import cleanup_private_exports

logger = logging.getLogger(__name__)


class AgentWorker:
    def __init__(self, *, session_factory, owner=None, background_poll_seconds=1.0):
        if owner and not owner.startswith("agent-worker:"):
            owner = f"agent-worker:{owner}"
        self.sessions = session_factory
        self.chat = ChatRunWorker(session_factory=session_factory, owner=owner)
        self.owner = self.chat.owner
        self.background = BackgroundAgentWorker(session_factory=session_factory, owner=self.owner)
        self.background_poll_seconds = min(30.0, max(0.1, background_poll_seconds))
        self.stopping = asyncio.Event()
        self.dynamic_first = False
        self.branch_first = False

    def request_stop(self):
        self.stopping.set()
        self.chat.request_stop()
        self.background.request_stop()

    def _registry(self, method, **values):
        with self.sessions() as db:
            return getattr(DurableWorkerRegistry(db), method)(owner=self.owner, **values)

    async def _dispatch(self, run_once, idle_seconds):
        while not self.stopping.is_set():
            try:
                if await run_once():
                    continue
            except Exception as exc:
                logger.warning("后台任务轮询出错，稍后重试，异常类型 %s", type(exc).__name__)
            await self._pause(idle_seconds)

    async def _pause(self, seconds):
        try:
            await asyncio.wait_for(self.stopping.wait(), timeout=seconds)
        except TimeoutError:
            pass

    def _cleanup_exports(self):
        with self.sessions() as db:
            cleanup_private_exports(db, settings.upload_dir)

    def _schedule_due(self):
        from app.services.schedule_service import schedule_due
        with self.sessions() as db:
            schedule_due(db)

    async def _background_once(self):
        # 两个队列都有任务时交替优先，无任务的队列不增加另一方的轮询间隔。
        for dynamic in (self.dynamic_first, not self.dynamic_first):
            if self.stopping.is_set():
                break
            if await (self.chat.run_once("background") if dynamic else self.background.run_once()):
                self.dynamic_first = not dynamic
                return True
        return False

    async def _interactive_or_branch(self):
        # 共享槽并发轮询，必须在第一个 await 之前轮换优先级。一个槽仍专用于交互。
        first = self.branch_first
        self.branch_first = not first
        for branch in (first, not first):
            if self.stopping.is_set():
                break
            if await (self._branch_once() if branch else self.chat.run_once()):
                return True
        return False

    async def _branch_once(self):
        from app.services.branch_service import enabled, run_once
        from app.services.personal_tasks import owner_id
        if not enabled(owner_id()):
            return False
        task = asyncio.create_task(run_once(self.sessions, self.owner, self.chat.provider_factory))
        self.chat.active.add(task)
        try:
            return await task
        finally:
            self.chat.active.discard(task)

    async def run_forever(self):
        instance = await asyncio.to_thread(self._registry, "register")
        loop = asyncio.get_running_loop()
        maintenance = (
            (2, self.chat._reconcile),
            (5, self._schedule_due),
            (60, self.chat._prune_events),
            (60, self._cleanup_exports),
            (self.background.RECONCILE_INTERVAL_SECONDS, self.background.reconcile),
        )
        due = [0.0] * len(maintenance)
        slots = [asyncio.create_task(self._dispatch(self.chat.run_once if i == 0 else self._interactive_or_branch, .5))
                 for i in range(settings.chat_worker_concurrency)]
        slots.append(asyncio.create_task(self._dispatch(self._background_once, self.background_poll_seconds)))
        try:
            while not self.stopping.is_set():
                active_run = self.background.current_run_id
                registered = await asyncio.to_thread(self._registry, "heartbeat", instance_id=instance,
                    status="running" if self.chat.active or active_run else "idle", run_id=active_run)
                if not registered:
                    raise RuntimeError("Agent Worker 已失去注册身份")
                now = loop.time()
                for index, (interval, operation) in enumerate(maintenance):
                    if now >= due[index] and not self.stopping.is_set():
                        due[index] = now + interval
                        try:
                            await asyncio.to_thread(operation)
                        except Exception as exc:
                            logger.warning("后台任务维护失败，稍后重试，异常类型 %s", type(exc).__name__)
                await self._pause(1)
        finally:
            self.request_stop()
            await asyncio.gather(*slots, return_exceptions=True)
            await asyncio.to_thread(self._registry, "stop", instance_id=instance)
