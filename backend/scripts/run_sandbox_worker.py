"""独立进程领取审批任务，通过 OpenSandbox 原生命令 ID 接管。"""

import asyncio
from contextlib import aclosing, suppress
from dataclasses import asdict
from datetime import timedelta
import json
import logging
import signal
import shutil
from pathlib import Path
from uuid import uuid4

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.orm import aliased

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.plugin import SandboxJob, SandboxSession, SandboxWorkerState, SandboxWorkspaceFile
from app.services.chat_agent_wait import wake_chat_agent
from app.services.runtime_lease import aware, utcnow
from app.services.resource_quota_service import quota_lock
from app.services.sandbox_policy import SandboxLimits, SandboxPolicyError, SandboxSessionLimits, SandboxSubmissionLimits
from app.services.sandbox_service import BACKEND, TERMINAL, SandboxService, artifact_type
from app.services.workspace_artifact_delivery import (binary_fingerprint, confirm_export_cleanup_reservation,
    private_file_key, release_staging_cleanup, reserve_export_cleanup, write_private_file)
from sandbox.opensandbox_runtime import OpenSandboxRuntime

logger = logging.getLogger(__name__)


class LeaseLost(Exception):
    pass


class SandboxWorker:
    def __init__(self, runtime, *, sessions=SessionLocal):
        self.runtime, self.sessions = runtime, sessions
        self.owner = f"sandbox-{uuid4()}"
        self.policy = {"image": runtime.image, "limits": asdict(SandboxLimits.configured())}
        self.capacity = SandboxSessionLimits.configured()
        self.policy["session_limits"] = asdict(self.capacity)
        self.policy["submission_limits"] = asdict(SandboxSubmissionLimits.from_policy({}))
        if isinstance(images := getattr(runtime, "images", None), dict):
            self.policy["images"] = images
        if isinstance(hosts := getattr(runtime, "browser_hosts", None), list):
            self.policy["browser_hosts"] = hosts

    def claim(self):
        with self.sessions() as db:
            now = utcnow()
            quota_lock(db, "__sandbox_claim__")
            running = aliased(SandboxJob)
            active = and_(running.status == "running", running.lease_expires_at >= now)
            if db.scalar(select(func.count()).select_from(running).where(active)) >= self.capacity.workers:
                return None
            user_count = select(func.count()).select_from(running).where(active, running.user_id == SandboxJob.user_id).correlate(SandboxJob).scalar_subquery()
            session_busy = select(running.id).where(running.status == "running", running.id != SandboxJob.id,
                running.session_id == SandboxJob.session_id,
                or_(SandboxJob.status == "queued", running.lease_expires_at >= now)).correlate(SandboxJob).exists()
            row = db.scalar(select(SandboxJob).where(SandboxJob.execution_backend == BACKEND,
                user_count < self.capacity.per_user, ~session_busy,
                or_(SandboxJob.status == "queued", and_(SandboxJob.status == "running", SandboxJob.lease_expires_at < now)))
                .order_by((SandboxJob.status != "running"), SandboxJob.created_at).with_for_update(skip_locked=True).limit(1))
            if not row:
                return None
            try:
                if row.status == "running" and not (row.remote_sandbox_id and row.remote_command_id):
                    raise SandboxPolicyError("上次命令派发状态未知，请重新预览授权。")
                plan = json.loads(row.plan_json)
                if not SandboxService.matches_policy(plan, self.policy):
                    raise SandboxPolicyError("沙箱镜像或资源配置已变化，请重新预览授权。")
                service = SandboxService(db)
                copies = service.authorize_execution(row, copy_inputs=not row.remote_sandbox_id)
                if row.session_id:
                    session = service.workspace.lock(row.user_id, row.session_id)
                    if db.scalar(select(SandboxJob.id).where(SandboxJob.session_id == session.id,
                            SandboxJob.id != row.id, SandboxJob.status == "running",
                            or_(row.status == "queued", SandboxJob.lease_expires_at >= utcnow())).limit(1)):
                        return None
                    plan["session"] = {"id": session.id, "remaining": int((aware(session.expires_at) - now).total_seconds()),
                                       "workspace": service.workspace.manifest(session),
                                       "recovering": bool(row.remote_sandbox_id)}
                    session.last_used_at = now
                    if plan.get("browser"):
                        plan["session"]["user_id"] = row.user_id
                if row.status == "queued":
                    plan["native_command_logs"] = True
                    if row.session_id:
                        plan["authorized_inputs"] = service.workspace.input_snapshots(json.loads(session.authorization_json))
                    row.plan_json = json.dumps({key: value for key, value in plan.items() if key != "session"}, ensure_ascii=False)
            except (ValueError, OSError) as exc:
                row.status, row.error = "failed", str(exc)[:256] if isinstance(exc, ValueError) else "授权原件不可用。"
                row.lease_version += 1
                self.detach_failed_session(db, row)
                wake_chat_agent(db, row.user_id, "sandbox", row.id)
                db.commit()
                return None
            now = utcnow()
            row.status, row.lease_owner = "running", self.owner
            row.lease_version += 1
            row.lease_expires_at = now + timedelta(seconds=30)
            if not row.command_deadline_at:
                row.command_deadline_at = now + timedelta(seconds=plan["limits"]["seconds"] + 45)
            plan["deadline"] = aware(row.command_deadline_at)
            remote = row.remote_sandbox_id or (session.remote_id if row.session_id else None)
            claim = (row.id, row.lease_version, plan, copies, remote, row.remote_command_id)
            db.commit()
            return claim

    def locked(self, db, job_id, version):
        row = db.scalar(select(SandboxJob).where(SandboxJob.id == job_id, SandboxJob.status == "running",
            SandboxJob.lease_version == version, SandboxJob.lease_owner == self.owner,
            SandboxJob.lease_expires_at > utcnow()).with_for_update())
        if not row or aware(row.lease_expires_at) <= utcnow():
            raise LeaseLost()
        return row

    def extend(self, job_id, version, reference=None):
        with self.sessions() as db:
            row = self.locked(db, job_id, version)
            row.lease_expires_at = utcnow() + timedelta(seconds=30)
            if reference:
                row.remote_sandbox_id, row.remote_command_id = reference
                if reference[1]:
                    deadline = utcnow() + timedelta(seconds=json.loads(row.plan_json)["limits"]["seconds"])
                    row.command_deadline_at = min(aware(row.command_deadline_at), deadline) if row.command_deadline_at else deadline
            try:
                service = SandboxService(db)
                service.check_job_execution_policy(row, json.loads(row.plan_json))
                if row.session_id:
                    session = service.workspace.lock(row.user_id, row.session_id)
                    if reference:
                        session.remote_id = reference[0]
            except ValueError as exc:
                raise SandboxPolicyError("沙箱执行授权已失效。") from exc
            db.commit()

    def finish(self, job_id, version, result=None, error=None):
        with self.sessions() as db:
            row = self.locked(db, job_id, version)
            if result is not None:
                SandboxService(db).authorize_execution(row)
                parts = (row.user_id, "chat_exports", job_id)
                objects = []
                for index, (name, data) in enumerate(result["artifacts"]):
                    key = private_file_key(parts, str(index), name)
                    mime = artifact_type(name, data)
                    reserve_export_cleanup(db, key)
                    size, digest = binary_fingerprint(data)
                    objects.append(({"name": name, "bytes": size, "mime_type": mime,
                                     "storage_key": key, "digest": digest}, data))
                db.commit()
                row = self.locked(db, job_id, version)
                SandboxService(db).authorize_execution(row)
                for index, (item, data) in enumerate(objects):
                    confirm_export_cleanup_reservation(db, item["storage_key"])
                    write_private_file(settings.upload_dir, parts, str(index), item["name"], data, recoverable=True)
                metadata = {"stdout": result["stdout"], "artifacts": [item for item, _ in objects]}
                if "kernel_state" in result:
                    metadata["kernel_state"] = result["kernel_state"]
                if row.session_id:
                    workspace = SandboxService(db).workspace
                    session = workspace.lock(row.user_id, row.session_id)
                    workspace.replace(session, result["workspace"], json.loads(row.plan_json)["limits"]["input_bytes"])
                    metadata.update(session_id=session.id, workspace_version=session.workspace_version)
                row.result_json = json.dumps(metadata, ensure_ascii=False)
            elif row.session_id:
                self.detach_failed_session(db, row)
            row.status, row.error = ("failed", error) if error else ("succeeded", None)
            wake_chat_agent(db, row.user_id, "sandbox", row.id)
            db.commit()

    @staticmethod
    def detach_failed_session(db, row):
        if row.session_id and row.remote_sandbox_id:
            session = db.get(SandboxSession, row.session_id, with_for_update=True, populate_existing=True)
            if session and session.remote_id == row.remote_sandbox_id:
                session.remote_id = None

    async def run_job(self, claim):
        job_id, version, plan, files, remote_id, command_id = claim
        deadline = plan.pop("deadline")

        async def save_ref(sandbox_id, invocation):
            await asyncio.to_thread(self.extend, job_id, version, (sandbox_id, invocation))

        async def renew():
            while True:
                await asyncio.sleep(3)
                await asyncio.to_thread(self.extend, job_id, version)

        async def validate_job():
            await asyncio.to_thread(self.extend, job_id, version)

        async def load_workspace(paths):
            return await asyncio.to_thread(self.load_workspace, job_id, version, paths)

        session = plan.pop("session", None)
        scratch_key = private_file_key(("_sandbox_staging", job_id, self.owner), str(version), "staging.dir")
        staging = Path(settings.upload_dir).resolve() / scratch_key

        async def execute():
            inputs = dict(job_id=job_id, plan=plan, files=files, remote_id=remote_id, command_id=command_id,
                          save_ref=save_ref, check_deadline=lambda: asyncio.to_thread(self.command_seconds, job_id, version),
                          validate_job=validate_job, staging=staging)
            if session:
                inputs.update(workspace=session["workspace"], session_id=session["id"], remaining=session["remaining"],
                              recovering=session["recovering"], load_workspace=load_workspace)
            if plan.get("browser"):
                try:
                    inputs["browser_credentials"] = await asyncio.to_thread(self.browser_credentials,
                        session["user_id"], plan["browser"]["hosts"])
                except Exception as exc:
                    raise SandboxPolicyError("浏览器凭据无法读取，请检查当前工作区的连接设置。") from exc
            await asyncio.to_thread(self.prepare_staging, job_id, version, scratch_key, deadline)
            return await self.runtime.execute(**inputs)

        execution = asyncio.create_task(asyncio.wait_for(execute(), timeout=max(0, (deadline - utcnow()).total_seconds()) + 30))
        renewal = asyncio.create_task(renew())
        publishing = None
        discard_remote = False
        try:
            await asyncio.wait((execution, renewal), return_when=asyncio.FIRST_COMPLETED)
            if renewal.done():
                renewal.result()
            publishing = asyncio.create_task(asyncio.to_thread(self.finish, job_id, version, execution.result()))
            await asyncio.shield(publishing)
        except LeaseLost:
            discard_remote = True
        except Exception as exc:
            discard_remote = True
            error = str(exc) if isinstance(exc, SandboxPolicyError) else "OpenSandbox 执行、授权或产物校验失败。"
            logger.warning("隔离任务 %s 失败 (%s)", job_id, type(exc).__name__)
            with suppress(LeaseLost):
                await asyncio.to_thread(self.finish, job_id, version, error=error[:256])
        finally:
            for task in (execution, renewal):
                task.cancel()
            await asyncio.gather(execution, renewal, return_exceptions=True)
            if publishing is not None:
                await asyncio.gather(publishing, return_exceptions=True)
            if staging.is_dir():
                try:
                    await asyncio.to_thread(self.clear_staging, scratch_key, staging)
                except Exception as exc:
                    logger.warning("沙箱暂存目录等待回收 (%s)", type(exc).__name__)
            if discard_remote:
                target = await asyncio.to_thread(self.failed_remote, job_id, version)
                if target:
                    try:
                        await self.runtime.stop(target)
                    except Exception as exc:
                        logger.warning("失败任务的容器等待回收 (%s)", type(exc).__name__)

    def prepare_staging(self, job_id, version, key, deadline):
        root = Path(settings.upload_dir).resolve()
        path = root / key
        with self.sessions() as db:
            self.locked(db, job_id, version)
            reserve_export_cleanup(db, key, available_at=deadline + timedelta(minutes=5))
            db.commit()
        if path.resolve() != path:
            raise SandboxPolicyError("沙箱暂存目录不合法。")
        path.mkdir(mode=0o700, parents=True)

    def clear_staging(self, key, path):
        shutil.rmtree(path)
        with suppress(OSError):
            path.parent.rmdir()
            path.parents[1].rmdir()
        with self.sessions() as db:
            release_staging_cleanup(db, key)
            db.commit()

    def command_seconds(self, job_id, version):
        with self.sessions() as db:
            row = self.locked(db, job_id, version)
            return max(0, (aware(row.command_deadline_at) - utcnow()).total_seconds())

    def load_workspace(self, job_id, version, paths=None):
        with self.sessions() as db:
            row = self.locked(db, job_id, version)
            workspace = SandboxService(db).workspace
            session = workspace.lock(row.user_id, row.session_id, lock=False)
            entries = workspace.entries(session)
            return {path: workspace.file_path(session, entries[path]) for path in (entries if paths is None else paths)}

    def failed_remote(self, job_id, version):
        with self.sessions() as db:
            row = db.get(SandboxJob, job_id)
            if row and row.status in {"failed", "cancelled"} and row.lease_version in {version, version + 1}:
                session = db.get(SandboxSession, row.session_id) if row.session_id else None
                if not session or session.remote_id != row.remote_sandbox_id:
                    return row.remote_sandbox_id
            return None

    def browser_credentials(self, user_id, hosts):
        from app.services.tools.credentials import ToolCredentialResolver

        with self.sessions() as db:
            resolver = ToolCredentialResolver(db, allow_env_fallback=False)
            return {host: resolver.resolve(user_id=user_id, provider_key=self.runtime.browser_providers[host]).api_key
                    for host in hosts if host in self.runtime.browser_providers}

    async def cleanup(self):
        await asyncio.to_thread(self.expire_sessions)
        async for page in self.runtime.list():
            for sandbox in page:
                reference = (sandbox.metadata or {}).get("aiws.job")
                session_id = (sandbox.metadata or {}).get("aiws.session")
                if reference and await asyncio.to_thread(self.should_stop, sandbox.id, reference, session_id):
                    try:
                        await self.runtime.stop(sandbox.id)
                    except Exception as exc:
                        logger.warning("隔离容器回收等待重试 (%s)", type(exc).__name__)

    def expire_sessions(self):
        with self.sessions() as db:
            db.execute(delete(SandboxWorkspaceFile).where(SandboxWorkspaceFile.session_id.in_(select(SandboxSession.id)
                .where(or_(SandboxSession.expires_at <= utcnow(), SandboxSession.revoked_at.is_not(None))))))
            db.commit()

    def should_stop(self, remote_id, job_id, session_id):
        with self.sessions() as db:
            if not session_id:
                row = db.get(SandboxJob, job_id)
                return not row or row.status in TERMINAL
            session = db.get(SandboxSession, session_id, with_for_update=True)
            now = utcnow()
            if not session or session.revoked_at or aware(session.expires_at) <= now:
                return True
            if session.remote_id != remote_id:
                creator = db.get(SandboxJob, job_id)
                return not creator or creator.status != "running" or bool(creator.remote_sandbox_id)
            if db.scalar(select(SandboxJob.id).where(SandboxJob.session_id == session_id, SandboxJob.status == "running").limit(1)):
                return False
            if aware(session.last_used_at) + timedelta(seconds=self.capacity.idle_seconds) > now:
                return False
            session.remote_id = None
            db.commit()
            return True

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
        jobs = set()
        try:
            while not stop.is_set():
                for job in tuple(jobs):
                    if job.done():
                        jobs.remove(job)
                        try:
                            job.result()
                        except Exception as exc:
                            logger.warning("沙箱任务暂未收口，等待租约接管 (%s)", type(exc).__name__)
                ready = len(jobs) < self.capacity.workers and await asyncio.to_thread(self.ready)
                claim = await asyncio.to_thread(self.claim) if ready else None
                if claim:
                    jobs.add(asyncio.create_task(self.run_job(claim)))
                else:
                    await asyncio.sleep(1)
        finally:
            health.cancel()
            for job in jobs:
                job.cancel()
            await asyncio.gather(health, *jobs, return_exceptions=True)
            await asyncio.to_thread(self.heartbeat, "stopped")

    def ready(self):
        with self.sessions() as db:
            row = db.get(SandboxWorkerState, self.owner)
            return row and row.status == "ready" and utcnow() - aware(row.heartbeat_at) < timedelta(seconds=30)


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
