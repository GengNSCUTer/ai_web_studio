"""聊天与固定工具步骤共用受业务租约保护的 PostgreSQL 检查点。"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from app.services.chat_tool_runtime import VERSION
from app.services.chat_tool_state import chat_state_serializer
from app.services.durable_checkpoint_service import checkpoint_connection


class CheckpointLeaseLost(RuntimeError):
    """图执行权已经过期、被取代或撤销。"""


@dataclass(frozen=True)
class ChatToolCheckpointIdentity:
    run_id: str
    user_id: str
    project_id: str | None
    owner: str
    lease_version: int

    @property
    def thread_id(self):
        return f"chat-run:{self.run_id}"

    @property
    def config(self):
        return {"configurable": {"thread_id": self.thread_id, "checkpoint_ns": ""}}


@dataclass(frozen=True)
class FixedToolCheckpointIdentity:
    run_id: str
    step_id: str
    outbox_id: str
    owner: str
    lease_version: int

    @property
    def runtime_key(self):
        return f"fixed-tool:{self.outbox_id}"

    @property
    def thread_id(self):
        return f"{self.runtime_key}:{self.step_id}"

    @property
    def config(self):
        return {"configurable": {"thread_id": self.thread_id, "checkpoint_ns": ""}}


class LeasedPostgresSaver(AsyncPostgresSaver):
    def __init__(self, conn, identity):
        super().__init__(conn, serde=chat_state_serializer())
        self.identity = identity
        self.fence_lock = asyncio.Lock()
        self.closed = False

    async def close(self):
        # LangGraph 取消时可能仍有落盘协程。先等待连接上的事务，再拒绝迟到的写入。
        async with self.fence_lock:
            self.closed = True

    def _scope(self, config):
        values = config.get("configurable", {})
        if values.get("thread_id") != self.identity.thread_id or values.get("checkpoint_ns", ""):
            raise CheckpointLeaseLost("检查点身份不匹配")

    async def aget_tuple(self, config):
        self._scope(config)
        return await super().aget_tuple(config)

    async def aput(self, config, checkpoint, metadata, new_versions):
        self._scope(config)
        return await self._write(super().aput, config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        self._scope(config)
        # 框架异常可能携带第三方端点或凭据，检查点只保存异常类型。
        safe_writes = [(channel, {"error_type": type(value).__name__} if channel == "__error__" else value)
                       for channel, value in writes]
        return await self._write(super().aput_writes, config, safe_writes, task_id, task_path)

    async def _write(self, operation, *args):
        async def commit():
            async with self.fence_lock:
                if self.closed:
                    raise CheckpointLeaseLost("检查点连接已归还")
                async with self.conn.transaction():
                    await self._verify_lease(self.conn)
                    return await operation(*args)

        # 图取消时先让已启动的短事务结束，再将连接交回池。
        write = asyncio.create_task(commit())
        try:
            return await asyncio.shield(write)
        except asyncio.CancelledError:
            await asyncio.gather(write, return_exceptions=True)
            raise


class ChatToolPostgresSaver(LeasedPostgresSaver):
    async def _verify_lease(self, conn):
        item = self.identity
        row = await (await conn.execute("""
            SELECT c.lease_version,c.lease_owner,c.status,c.lease_expires_at > now() AS live,
                   c.deadline_at > now() AS in_budget,c.generation_id=m.generation_id AS same_generation
            FROM public.chat_runs c
            JOIN public.messages m ON m.id=c.assistant_message_id
            JOIN public.conversations v ON v.id=c.conversation_id AND v.user_id=c.user_id
            WHERE c.id=%s AND c.user_id=%s AND c.tool_runtime_version=%s
              AND c.project_id IS NOT DISTINCT FROM %s AND v.project_id IS NOT DISTINCT FROM c.project_id
              AND (c.project_id IS NULL OR EXISTS (
                  SELECT 1 FROM public.projects p WHERE p.id=c.project_id AND p.user_id=c.user_id))
            FOR UPDATE OF c
        """, (item.run_id, item.user_id, VERSION, item.project_id))).fetchone()
        if not row or not (row["status"] == "running" and row["live"] and row["in_budget"]
                and row["same_generation"] and row["lease_owner"] == item.owner
                and row["lease_version"] == item.lease_version):
            raise CheckpointLeaseLost("聊天检查点的租约、范围或生成版本已失效")


class FixedToolPostgresSaver(LeasedPostgresSaver):
    async def _verify_lease(self, conn):
        item = self.identity
        event = await (await conn.execute("""
            SELECT lease_expires_at > clock_timestamp() AS live
            FROM public.agent_outbox_events
            WHERE id=%s AND run_id=%s AND step_id=%s AND status='running'
              AND lease_owner=%s AND lease_version=%s
            FOR UPDATE
        """, (item.outbox_id, item.run_id, item.step_id, item.owner, item.lease_version))).fetchone()
        if not event or not event["live"]:
            raise CheckpointLeaseLost("后台工具投递租约已失效")
        current = await (await conn.execute("""
            SELECT s.id FROM public.agent_runs r JOIN public.agent_steps s ON s.run_id=r.id
            WHERE r.id=%s AND r.status IN ('queued','running') AND r.runtime_kind='durable_tool_workflow'
              AND s.id=%s AND s.status='running' AND s.lease_owner=%s AND s.lease_version=%s
            FOR UPDATE OF r
        """, (item.run_id, item.step_id, item.owner, item.lease_version))).fetchone()
        if not current:
            raise CheckpointLeaseLost("后台工具任务已被接管或收口")


@asynccontextmanager
async def chat_checkpointer(url, identity):
    async with checkpoint_connection(url) as conn:
        saver = ChatToolPostgresSaver(conn, identity)
        async with conn.transaction():
            await saver._verify_lease(conn)
            await conn.execute("""INSERT INTO aiws_graph.runtime_threads(thread_id, chat_run_id, runtime_key)
                VALUES (%s, %s, 'chat-run') ON CONFLICT(chat_run_id) DO NOTHING""", (identity.thread_id, identity.run_id))
        try:
            yield saver
        finally:
            await saver.close()


@asynccontextmanager
async def fixed_checkpointer(url, identity):
    async with checkpoint_connection(url) as conn:
        saver = FixedToolPostgresSaver(conn, identity)
        async with conn.transaction():
            await saver._verify_lease(conn)
            await conn.execute("""INSERT INTO aiws_graph.runtime_threads(thread_id, run_id, step_id, runtime_key)
                VALUES (%s, %s, %s, %s) ON CONFLICT(thread_id) DO NOTHING""",
                (identity.thread_id, identity.run_id, identity.step_id, identity.runtime_key))
        try:
            yield saver
        finally:
            await saver.close()
