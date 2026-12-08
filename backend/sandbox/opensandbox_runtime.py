"""仅 Worker 使用官方 SDK；容器只能访问独立 VM 的数据面。"""

import asyncio
from contextlib import aclosing
from datetime import timedelta
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import httpx
from opensandbox import Sandbox
from opensandbox.config import ConnectionConfig
from opensandbox.exceptions.sandbox import SandboxApiException, SandboxException
from opensandbox.manager import SandboxManager
from opensandbox.models.execd import ExecutionHandlers, RunCommandOpts
from opensandbox.models.filesystem import MoveEntry, WriteEntry
from opensandbox.models.sandboxes import SandboxFilter

from app.services.sandbox_policy import SandboxPolicyError, artifact_name, workspace_path
from sandbox.browser_relay import relay

# 含 256 个最长 UTF-8 路径、大小和摘要的完整清单。
WORKSPACE_MANIFEST_BYTES = 512 * 1024


class SandboxTransport(httpx.AsyncHTTPTransport):
    def __init__(self, *, host, control_port, data_ports):
        super().__init__(trust_env=False, retries=0)
        self.host, self.control_port, self.data_ports = host, control_port, data_ports

    async def handle_async_request(self, request):
        port = request.url.port or (443 if request.url.scheme == "https" else 80)
        if request.url.host != self.host or port not in self.data_ports and port != self.control_port:
            raise SandboxPolicyError("沙箱服务返回了未授权的数据面地址。")
        if port in self.data_ports:
            request.headers.pop("OPEN-SANDBOX-API-KEY", None)
        return await super().handle_async_request(request)


class OpenSandboxRuntime:
    def __init__(self):
        endpoint = os.environ.get("AIWS_OPENSANDBOX_URL", "")
        parsed = urlsplit(endpoint)
        api_key = os.environ.get("AIWS_OPENSANDBOX_API_KEY", "")
        self.image = os.environ.get("AIWS_OPENSANDBOX_IMAGE", "")
        self.images = {"office": self.image}
        self.browser_hosts = sorted(set(os.getenv("AIWS_SANDBOX_BROWSER_HOSTS", "").split()))
        if any(not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,63}", host) for host in self.browser_hosts):
            raise SandboxPolicyError("浏览器域名白名单必须使用精确域名。")
        self.browser_providers = json.loads(os.getenv("AIWS_SANDBOX_BROWSER_CREDENTIALS", "{}"))
        if (not isinstance(self.browser_providers, dict) or any(host not in self.browser_hosts or not isinstance(provider, str)
                for host, provider in self.browser_providers.items())):
            raise SandboxPolicyError("浏览器凭据必须绑定一个已允许的域名。")
        for profile in ("data", "coding", "browser"):
            if image := os.environ.get(f"AIWS_OPENSANDBOX_IMAGE_{profile.upper()}"):
                self.images[profile] = image
        self.namespace = os.environ.get("AIWS_OPENSANDBOX_NAMESPACE", "")
        start = int(os.environ.get("AIWS_OPENSANDBOX_DATA_PORT_START", "40000"))
        end = int(os.environ.get("AIWS_OPENSANDBOX_DATA_PORT_END", "40199"))
        try:
            host = ipaddress.IPv4Address(parsed.hostname or "")
            private = host.is_loopback or any(host in ipaddress.IPv4Network(subnet) for subnet in (
                "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
        except ValueError:
            private = False
        if (not private or parsed.username or parsed.password or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment or parsed.scheme not in {"http", "https"}
                or not api_key or any(not re.fullmatch(r"(?:[^\s]+@)?sha256:[a-f0-9]{64}", image) for image in self.images.values())
                or not re.fullmatch(r"[a-z0-9-]{3,40}", self.namespace) or not 1024 <= start <= end <= 65535):
            raise SandboxPolicyError("OpenSandbox 私网地址、认证、固定镜像或部署标识未配置。")
        control_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if control_port in range(start, end + 1):
            raise SandboxPolicyError("OpenSandbox 数据端口范围与管理接口冲突。")
        self.transport = SandboxTransport(host=parsed.hostname, control_port=control_port, data_ports=range(start, end + 1))
        server_proxy = os.environ.get("AIWS_OPENSANDBOX_SERVER_PROXY") == "1"
        self.config = ConnectionConfig(domain=endpoint, api_key=api_key, transport=self.transport,
                                       follow_redirects=False, disable_metrics=True, use_server_proxy=server_proxy, request_timeout=timedelta(seconds=15))

    async def close(self):
        await self.transport.aclose()

    async def list(self, *, job_id=None):
        metadata = {"aiws.namespace": self.namespace}
        if job_id:
            metadata["aiws.job"] = job_id
        async with await SandboxManager.create(connection_config=self.config) as manager:
            page = 1
            while True:
                hits = await manager.list_sandbox_infos(SandboxFilter(metadata=metadata, page=page, page_size=50))
                yield hits.sandbox_infos
                if len(hits.sandbox_infos) < 50:
                    break
                page += 1

    async def stop(self, sandbox_id):
        async with await SandboxManager.create(connection_config=self.config) as manager:
            await manager.kill_sandbox(sandbox_id)

    async def session_alive(self, sandbox_id):
        async with await SandboxManager.create(connection_config=self.config) as manager:
            try:
                await manager.get_sandbox_info(sandbox_id)
            except SandboxApiException as exc:
                if exc.status_code == 404:
                    return False
                raise
        return True

    async def verify_capacity(self, limits):
        sandbox = await Sandbox.create(image=self.image, connection_config=self.config,
            resource=self._resources(limits), entrypoint=["/usr/bin/sleep", "infinity"],
            timeout=timedelta(seconds=60), metadata={"aiws.namespace": self.namespace})
        try:
            probe = await sandbox.commands.run(["/usr/local/bin/python", "-c", "import os; print(os.getuid())"],
                opts=RunCommandOpts(uid=10001, gid=10001, timeout=timedelta(seconds=5)))
            if probe.exit_code != 0 or probe.text.strip() != "10001":
                raise SandboxPolicyError("OpenSandbox 非 root 执行校验失败。")
        finally:
            await sandbox.destroy()

    @staticmethod
    def _resources(limits):
        return {"cpu": limits["cpus"], "memory": limits["memory"], "disk": str(limits["disk_bytes"])}

    async def execute(self, *, job_id, plan, files, remote_id, command_id, save_ref, session_id=None,
                      remaining=None, workspace=None, load_workspace=None, recovering=False, validate_job=None,
                      browser_credentials=None, check_deadline=None, staging=None):
        limits = plan["limits"]
        sandbox = None
        workspace = workspace or {}
        recovering = recovering or bool(remote_id and command_id)
        try:
            if remote_id and (recovering or await self.session_alive(remote_id)):
                sandbox = await Sandbox.connect(remote_id, connection_config=self.config)
            else:
                async for candidates in self.list(job_id=job_id):
                    if candidates:
                        raise SandboxPolicyError("任务容器已存在，不能重复派发。")
                sandbox = await Sandbox.create(image=plan["image"], connection_config=self.config,
                    resource=self._resources(limits), entrypoint=["/usr/bin/sleep", "infinity"],
                    timeout=timedelta(seconds=max(1, remaining if remaining is not None else limits["seconds"] + 240)),
                    metadata={"aiws.namespace": self.namespace, "aiws.job": job_id,
                              **({"aiws.session": session_id} if session_id else {})})
            if not recovering:
                await save_ref(sandbox.id, None)
                helper = Path(__file__).with_name("session_entry.py").read_bytes()
                await sandbox.files.write_files([WriteEntry(path="/work/.aiws-session.py", data=helper, mode=444)])
                previous = None
                if session_id and remote_id and sandbox.id == remote_id:
                    try:
                        cached = await self._read(sandbox.files, ".aiws-workspace-state", WORKSPACE_MANIFEST_BYTES, root="/work")
                        recorded = json.loads(cached)
                        previous = recorded if isinstance(recorded, dict) else None
                    except (SandboxApiException, ValueError):
                        pass
                await self._session_helper(sandbox, "freeze-workspace")
                paths = ["/work/in", "/work/out", "/work/skill", "/work/.aiws-stage", "/work/.aiws-snapshot", "/work/.aiws-browser"]
                if previous is None:
                    paths.append("/work/workspace")
                await sandbox.files.delete_directories(paths)
                await sandbox.files.create_directories([
                    WriteEntry(path=path, mode=mode, owner=owner, group=owner)
                    for path, mode, owner in (("/work/.aiws-stage", 700, "root"), ("/work/.aiws-snapshot", 700, "root"),
                                               ("/work/out", 755, "agent"), ("/work/.aiws-browser", 700, "agent"))
                ])
                changed = [name for name, digest in workspace.items() if (previous or {}).get(name) != digest]
                removed = sorted(set(previous or {}) - workspace.keys())
                payload = await load_workspace(changed) if changed else {}
                await sandbox.files.write_files([WriteEntry(path="/work/.aiws-input-manifest", data=json.dumps(workspace, ensure_ascii=False), mode=444)])
                argv = await self._stage_session(sandbox, plan, files, payload, removed)
                if previous is None:
                    await sandbox.files.move_files([MoveEntry(src="/work/.aiws-stage/workspace", dest="/work/workspace")])
                elif changed or removed:
                    await self._session_helper(sandbox, "sync-workspace")
                if plan.get("kernel_mode") == "execute":
                    helper = Path(__file__).with_name("session_kernel.py").read_bytes()
                    await sandbox.files.write_files([WriteEntry(path="/work/.aiws-kernel.py", data=helper, mode=444)])
                    if (await self._session_helper(sandbox, "kernel")).text.strip() == "created":
                        await sandbox.files.write_files([WriteEntry(path="/work/.aiws-kernel-created", data="created", mode=444)])
                if validate_job:
                    await validate_job()
                if check_deadline and await check_deadline() <= 0:
                    raise SandboxPolicyError("隔离命令在派发前已超过截止时间。")
                async def save_command(event):
                    nonlocal command_id
                    await save_ref(sandbox.id, event.id)
                    command_id = event.id

                handlers = ExecutionHandlers(on_init=save_command)
                try:
                    if plan.get("kernel_mode") == "restart":
                        call = await self._session_helper(sandbox, "kernel-restart", timeout=limits["seconds"],
                                                          background=True, handlers=handlers)
                    else:
                        call = await sandbox.commands.run(["/usr/bin/prlimit", f"--fsize={limits['artifact_bytes']}", "--", *argv],
                            opts=RunCommandOpts(uid=10001, gid=10001, background=True,
                                timeout=timedelta(seconds=limits["seconds"]),
                                working_directory="/work/workspace" if session_id else "/work"), handlers=handlers)
                except SandboxException:
                    if not command_id:
                        raise
                    # 已收到并持久化命令编号，继续查询原命令状态。
                else:
                    if call.error:
                        raise SandboxPolicyError("隔离命令派发失败。")
                    if not command_id or command_id != call.id:
                        raise SandboxPolicyError("无法确认隔离命令已派发。")
            seconds = await check_deadline() if check_deadline else limits["seconds"]
            if plan.get("browser"):
                command_result = asyncio.create_task(asyncio.wait_for(self._wait_command(sandbox, command_id), seconds))
                network = asyncio.create_task(relay(sandbox, plan["browser"], validate_job,
                    recovered=recovering, credentials=browser_credentials))
                try:
                    done, _ = await asyncio.wait((command_result, network), return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    command_result.cancel()
                    network.cancel()
                    await asyncio.gather(command_result, network, return_exceptions=True)
            else:
                try:
                    await asyncio.wait_for(self._wait_command(sandbox, command_id), seconds)
                except TimeoutError as exc:
                    try:
                        await sandbox.commands.interrupt(command_id)
                    except SandboxApiException:
                        pass
                    raise SandboxPolicyError("隔离命令超时，容器将被销毁以停止 Kernel 和子进程。") from exc
            await self._session_helper(sandbox, "collect")
            if recovering and not plan.get("native_command_logs"):
                # 已在旧 Worker 中派发的命令由原容器辅助脚本交付 stdout。
                output = await self._read(sandbox.files, "stdout", limits["output_bytes"], root="/work/.aiws-snapshot")
                stdout = output.decode("utf-8", errors="replace")
            else:
                stdout = await self._command_output(sandbox, command_id, limits["output_bytes"])
            result = await self._collect_session(sandbox, limits, workspace, include_workspace=bool(session_id), staging=staging)
            result["stdout"] = stdout
            if plan.get("kernel_mode"):
                marker = await self._read(sandbox.files, ".aiws-kernel-created", 16, root="/work")
                result["kernel_state"] = "restarted" if plan["kernel_mode"] == "restart" else "new" if marker else "reused"
            return result
        finally:
            if sandbox:
                await sandbox.close()

    @staticmethod
    async def _session_helper(sandbox, action, *, timeout=20, background=False, handlers=None):
        result = await sandbox.commands.run(["/usr/local/bin/python", "-I", "/work/.aiws-session.py", action],
            opts=RunCommandOpts(uid=0, gid=0, timeout=timedelta(seconds=timeout), background=background), handlers=handlers)
        if result.error or not background and result.exit_code != 0:
            raise SandboxPolicyError(f"隔离会话的 {action} 阶段失败。")
        return result

    @staticmethod
    async def _wait_command(sandbox, command_id):
        while True:
            status = await sandbox.commands.get_command_status(command_id)
            if status.running is False:
                if status.exit_code != 0 or status.error:
                    raise SandboxPolicyError("隔离命令执行失败或超时。")
                return
            await asyncio.sleep(0.5)

    @staticmethod
    async def _stage_session(sandbox, plan, files, workspace, removed):
        stage = "/work/.aiws-stage"
        command = plan.get("invocation") or ["/usr/local/bin/python", "-I", "-B", "/work/task.py"]
        if plan.get("script_path"):
            command = ["/usr/local/bin/python", "-E", "-s", "-B", f"/work/skill/{plan['script_path']}", *plan.get("script_arguments", [])]
        if plan.get("kernel_mode"):
            command = ["/usr/local/bin/python", "-I", "/work/.aiws-kernel.py", "invoke"]
            await sandbox.files.write_files([WriteEntry(path="/work/.aiws-kernel-created", data=b"", mode=444)])
        for key, helper in (("browser", "browser_job"), ("mcp", "stdio_job")):
            if key not in plan:
                continue
            script = f"/work/.aiws-{helper}.py"
            await sandbox.files.write_files([WriteEntry(path=script, data=Path(__file__).with_name(f"{helper}.py").read_bytes(), mode=444),
                WriteEntry(path=f"/work/.aiws-{key}-plan.json", data=json.dumps(plan[key]), mode=444)])
            command = ["/usr/local/bin/python", "-I", script]
        entries = [("/work/limits.json", json.dumps(plan["limits"])),
                   (f"{stage}/removed.json", json.dumps([workspace_path(name) for name in removed]))]
        if plan.get("kind") == "code" or not plan.get("kind") and not any(
            plan.get(key) for key in ("invocation", "script_path", "browser", "mcp")
        ):
            entries.append(("/work/task.py", plan["code"]))
        entries += [(f"/work/{name}" if name.startswith("skill/") else f"/work/in/{name}", data) for name, data in files]
        workspace_root = f"{stage}/workspace"
        workspace_entries = [(f"{workspace_root}/{workspace_path(path)}", data) for path, data in workspace.items()]
        directories = {"/work/in", "/work/skill", *(str(Path(path).parent) for path, _ in entries if path.startswith("/work/skill/"))}
        writable = {workspace_root}
        for path, _ in workspace_entries:
            writable.update(parent.as_posix() for parent in Path(path).parents if parent.as_posix().startswith(workspace_root + "/"))
        await sandbox.files.create_directories([
            *[WriteEntry(path=path, mode=755) for path in sorted(directories)],
            *[WriteEntry(path=path, mode=755, owner="agent", group="agent") for path in sorted(writable)],
        ])
        for path, data in entries + workspace_entries:
            permissions = {"mode": 644, "owner": "agent", "group": "agent"} if path.startswith(workspace_root + "/") else {"mode": 444}
            if isinstance(data, Path):
                with data.open("rb") as content:
                    await sandbox.files.write_files([WriteEntry(path=path, data=content, **permissions)])
            else:
                await sandbox.files.write_files([WriteEntry(path=path, data=data, **permissions)])
        return command

    @staticmethod
    async def _command_output(sandbox, command_id, limit):
        cursor, size = 0, 0
        parts = []
        while True:
            logs = await sandbox.commands.get_background_command_logs(command_id, cursor=cursor)
            size += len(logs.content.encode("utf-8", errors="replace"))
            if size > limit or logs.cursor is not None and logs.cursor > limit:
                raise SandboxPolicyError("终端输出超出预算。")
            parts.append(logs.content)
            if not logs.content or logs.cursor is None or logs.cursor <= cursor:
                return "".join(parts)
            cursor = logs.cursor

    async def _collect_session(self, sandbox, limits, baseline, *, include_workspace, staging):
        root = "/work/.aiws-snapshot"
        manifest = json.loads(await self._read(sandbox.files, "manifest.json", WORKSPACE_MANIFEST_BYTES, root=root))
        groups, workspace_state = {}, {}
        for group, remaining, count, validate in (("workspace", limits["input_bytes"], 256, workspace_path),
                ("out", limits["artifact_bytes"], 16, artifact_name)):
            rows = manifest[group] if group != "workspace" or include_workspace else []
            if not isinstance(rows, list) or len(rows) > count:
                raise SandboxPolicyError("隔离文件清单无效。")
            result = {}
            for index, item in enumerate(rows):
                name, size = validate(item["name"]), item["size"]
                if type(size) is not int or not 0 <= size <= remaining or name in result:
                    raise SandboxPolicyError("隔离文件清单超过限额或包含重复项。")
                digest = item.get("digest")
                if group == "workspace":
                    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                        raise SandboxPolicyError("隔离工作副本摘要无效。")
                    workspace_state[name] = digest
                    if baseline.get(name) == digest:
                        result[name] = None
                        remaining -= size
                        continue
                if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                    raise SandboxPolicyError("隔离文件摘要无效。")
                remote_name = f"{group}-{index}"
                path = staging / remote_name
                await self._receive_file(sandbox.files, f"{root}/{remote_name}", path, size, digest)
                result[name] = path
                remaining -= size
            groups[group] = result
        if include_workspace:
            await sandbox.files.write_files([WriteEntry(path="/work/.aiws-workspace-state", data=json.dumps(workspace_state, ensure_ascii=False), mode=444)])
        return {"artifacts": list(groups["out"].items()), "workspace": groups["workspace"]}

    @staticmethod
    async def _read(files, name, limit, *, root="/work/export"):
        buffer = bytearray()
        async with aclosing(await files.read_bytes_stream(f"{root}/{name}")) as chunks:
            async for chunk in chunks:
                if len(buffer) + len(chunk) > limit:
                    raise SandboxPolicyError("隔离产物超过传输预算。")
                buffer.extend(chunk)
        return bytes(buffer)

    @staticmethod
    async def _receive_file(files, source, target, size, digest):
        checksum = sha256()
        written = 0
        with target.open("xb") as handle:
            async with aclosing(await files.read_bytes_stream(source)) as chunks:
                async for chunk in chunks:
                    written += len(chunk)
                    if written > size:
                        raise SandboxPolicyError("隔离文件超过清单字节数。")
                    checksum.update(chunk)
                    handle.write(chunk)
        if written != size or checksum.hexdigest() != digest:
            raise SandboxPolicyError("隔离文件大小或摘要在传输中发生变化。")
