"""独立进程领取审批任务，通过 OpenSandbox 原生命令 ID 接管。"""

import asyncio
from contextlib import aclosing, suppress
from dataclasses import asdict
from datetime import timedelta
from hashlib import sha256
import json
import logging
import signal
from uuid import uuid4

from sqlalchemy import and_, or_, select

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.plugin import SandboxJob, SandboxWorkerState
from app.services.chat_agent_wait import wake_chat_agent
from app.services.runtime_lease import aware, utcnow
from app.services.sandbox_policy import SandboxLimits, SandboxPolicyError
from app.services.sandbox_service import BACKEND, TERMINAL, SandboxService, artifact_type
from app.services.workspace_artifact_delivery import confirm_export_cleanup_reservation, private_file_key, reserve_export_cleanup, write_private_file
from sandbox.opensandbox_runtime import OpenSandboxRuntime

logger = logging.getLogger(__name__)


class LeaseLost(Exception):
    pass


class SandboxWorker:
    def __init__(self, runtime, *, sessions=SessionLocal):
        self.runtime, self.sessions = runtime, sessions
        self.owner = f"sandbox-{uuid4()}"
        self.policy = {"image": runtime.image, "limits": asdict(SandboxLimits.configured())}

    def claim(self):
        with self.sessions() as db:
            now = utcnow()
            row = db.scalar(select(SandboxJob).where(SandboxJob.execution_backend == BACKEND,
                or_(SandboxJob.status == "queued", and_(SandboxJob.status == "running", SandboxJob.lease_expires_at < now)))
                .order_by(SandboxJob.created_at).with_for_update(skip_locked=True).limit(1))
            if not row:
                return None
            try:
                if row.status == "running" and not (row.remote_sandbox_id and row.remote_command_id):
                    raise SandboxPolicyError("上次命令派发状态未知，请重新预览授权。")
                plan = json.loads(row.plan_json)
                if any(plan[key] != self.policy[key] for key in self.policy):
                    raise SandboxPolicyError("沙箱镜像或资源配置已变化，请重新预览授权。")
                copies = SandboxService(db).authorize(row, copy_inputs=not row.remote_sandbox_id)
            except (ValueError, OSError) as exc:
                row.status, row.error = "failed", str(exc)[:256] if isinstance(exc, ValueError) else "授权原件不可用。"
                row.lease_version += 1
                wake_chat_agent(db, row.user_id, "sandbox", row.id)
                db.commit()
                return None
            row.status, row.lease_owner = "running", self.owner
            row.lease_version += 1
            row.lease_expires_at = now + timedelta(seconds=30)
            claim = (row.id, row.lease_version, plan, copies, row.remote_sandbox_id, row.remote_command_id)
            db.commit()
            return claim

    def locked(self, db, job_id, version):
        row = db.scalar(select(SandboxJob).where(SandboxJob.id == job_id, SandboxJob.status == "running",
            SandboxJob.lease_version == version, SandboxJob.lease_owner == self.owner,
            SandboxJob.lease_expires_at > utcnow()).with_for_update())
        if not row:
            raise LeaseLost()
        return row

    def extend(self, job_id, version, reference=None):
        with self.sessions() as db:
            row = self.locked(db, job_id, version)
            row.lease_expires_at = utcnow() + timedelta(seconds=30)
            if reference:
                row.remote_sandbox_id, row.remote_command_id = reference
            db.commit()

    def finish(self, job_id, version, result=None, error=None):
        with self.sessions() as db:
            row = self.locked(db, job_id, version)
            if result is not None:
                SandboxService(db).authorize(row)
                parts = (row.user_id, "chat_exports", job_id)
                objects = []
                for index, (name, data) in enumerate(result["artifacts"]):
                    key = private_file_key(parts, str(index), name)
                    mime = artifact_type(name, data)
                    reserve_export_cleanup(db, key)
                    objects.append(({"name": name, "bytes": len(data), "mime_type": mime,
                                     "storage_key": key, "digest": sha256(data).hexdigest()}, data))
                db.commit()
                row = self.locked(db, job_id, version)
                SandboxService(db).authorize(row)
                for index, (item, data) in enumerate(objects):
                    confirm_export_cleanup_reservation(db, item["storage_key"])
                    write_private_file(settings.upload_dir, parts, str(index), item["name"], data, recoverable=True)
                row.result_json = json.dumps({"stdout": result["stdout"], "artifacts": [item for item, _ in objects]}, ensure_ascii=False)
            row.status, row.error = ("failed", error) if error else ("succeeded", None)
            wake_chat_agent(db, row.user_id, "sandbox", row.id)
            db.commit()

    async def run_job(self, claim):
        job_id, version, plan, files, remote_id, command_id = claim

        async def save_ref(sandbox_id, invocation):
            await asyncio.to_thread(self.extend, job_id, version, (sandbox_id, invocation))

        async def renew():
            while True:
                await asyncio.sleep(3)
                await asyncio.to_thread(self.extend, job_id, version)

        execution = asyncio.create_task(asyncio.wait_for(self.runtime.execute(job_id=job_id, plan=plan, files=files,
            remote_id=remote_id, command_id=command_id, save_ref=save_ref), timeout=plan["limits"]["seconds"] + 100))
        renewal = asyncio.create_task(renew())
        try:
            await asyncio.wait((execution, renewal), return_when=asyncio.FIRST_COMPLETED)
            if renewal.done():
                renewal.result()
            await asyncio.to_thread(self.finish, job_id, version, execution.result())
        except LeaseLost:
            pass
        except Exception as exc:
            error = str(exc) if isinstance(exc, SandboxPolicyError) else "OpenSandbox 执行、授权或产物校验失败。"
            logger.warning("隔离任务 %s 失败 (%s)", job_id, type(exc).__name__)
            with suppress(LeaseLost):
                await asyncio.to_thread(self.finish, job_id, version, error=error[:256])
        finally:
            for task in (execution, renewal):
                task.cancel()
            await asyncio.gather(execution, renewal, return_exceptions=True)

    async def cleanup(self):
        async for page in self.runtime.list():
            for sandbox in page:
                reference = (sandbox.metadata or {}).get("aiws.job")
                with self.sessions() as db:
                    row = db.get(SandboxJob, reference) if reference else None
                    expired = not row or row.status in TERMINAL
                if expired and reference:
                    try:
                        await self.runtime.stop(sandbox.id)
                    except Exception as exc:
                        logger.warning("隔离容器回收等待重试 (%s)", type(exc).__name__)

    def heartbeat(self, status):
        with self.sessions() as db:
            db.merge(SandboxWorkerState(owner=self.owner, status=status, detail=BACKEND,
                                        runtime_policy_json=json.dumps(self.policy), heartbeat_at=utcnow()))
            db.commit()

    async def serve(self, stop):
        async def maintain():
            cleanup_due = 0
            capacity_verified = False
            while not stop.is_set():
                try:
                    if not capacity_verified:
                        await self.runtime.verify_capacity(self.policy["limits"])
                        capacity_verified = True
                    if asyncio.get_running_loop().time() >= cleanup_due:
                        await self.cleanup()
                        cleanup_due = asyncio.get_running_loop().time() + 20
                    else:
                        async with aclosing(self.runtime.list()) as pages:
                            await pages.__anext__()
                    await asyncio.to_thread(self.heartbeat, "ready")
                except Exception as exc:
                    capacity_verified = False
                    await asyncio.to_thread(self.heartbeat, "unavailable")
                    logger.warning("OpenSandbox 健康检查失败 (%s)", type(exc).__name__)
                await asyncio.sleep(5)

        health = asyncio.create_task(maintain())
        try:
            while not stop.is_set():
                with self.sessions() as db:
                    row = db.get(SandboxWorkerState, self.owner)
                    ready = row and row.status == "ready" and utcnow() - aware(row.heartbeat_at) < timedelta(seconds=30)
                claim = await asyncio.to_thread(self.claim) if ready else None
                if claim:
                    task = asyncio.create_task(self.run_job(claim))
                    stopping = asyncio.create_task(stop.wait())
                    try:
                        await asyncio.wait((task, stopping), return_when=asyncio.FIRST_COMPLETED)
                        if task.done():
                            task.result()
                    finally:
                        for pending in (task, stopping):
                            pending.cancel()
                        await asyncio.gather(task, stopping, return_exceptions=True)
                else:
                    await asyncio.sleep(1)
        finally:
            health.cancel()
            await asyncio.gather(health, return_exceptions=True)
            await asyncio.to_thread(self.heartbeat, "stopped")


async def main():
    runtime = OpenSandboxRuntime()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    try:
        await SandboxWorker(runtime).serve(stop)
    finally:
        await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
