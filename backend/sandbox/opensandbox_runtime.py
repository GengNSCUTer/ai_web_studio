"""仅 Worker 使用官方 SDK；容器只能访问独立 VM 的数据面。"""

import asyncio
from contextlib import aclosing
from datetime import timedelta
import ipaddress
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import httpx
from opensandbox import Sandbox
from opensandbox.config import ConnectionConfig
from opensandbox.exceptions.sandbox import SandboxApiException
from opensandbox.manager import SandboxManager
from opensandbox.models.execd import RunCommandOpts
from opensandbox.models.filesystem import WriteEntry
from opensandbox.models.sandboxes import SandboxFilter

from app.services.sandbox_policy import SandboxPolicyError, artifact_name, workspace_path
from sandbox.browser_relay import relay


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

    async def execute(self, *, job_id, plan, files, remote_id, command_id, save_ref):
        limits = plan["limits"]
        sandbox = None
        try:
            if remote_id:
                if not command_id:
                    raise SandboxPolicyError("任务派发状态无法确认，请重新预览授权。")
                sandbox = await Sandbox.connect(remote_id, connection_config=self.config)
            else:
                async for candidates in self.list(job_id=job_id):
                    if candidates:
                        raise SandboxPolicyError("已发现同任务容器，禁止重新执行未经确认的调用。")
                sandbox = await Sandbox.create(image=plan["image"] if "image" in plan else self.image, connection_config=self.config,
                    resource=self._resources(limits),
                    entrypoint=["/usr/bin/sleep", "infinity"], timeout=timedelta(seconds=limits["seconds"] + 240),
                    metadata={"aiws.namespace": self.namespace, "aiws.job": job_id})
                await save_ref(sandbox.id, None)
                # execd 1.3 的文件接口使用八进制数字的十进制表示，例如 444。
                entries = [WriteEntry(path="/work/task.py", data=plan["code"], mode=444),
                           WriteEntry(path="/work/limits.json", data=json.dumps(limits), mode=444)]
                directories = set()
                for name, data in files:
                    path = f"/work/{name}" if name.startswith("skill/") else f"/work/in/{name}"
                    if name.startswith("skill/"):
                        directories.add(path.rsplit("/", 1)[0])
                    entries.append(WriteEntry(path=path, data=data, mode=444))
                if directories:
                    await sandbox.files.create_directories([WriteEntry(path=path, mode=755) for path in sorted(directories)])
                await sandbox.files.write_files(entries)
                call = await sandbox.commands.run(["/usr/local/bin/python", "/opt/aiws/entry.py", "execute"],
                    opts=RunCommandOpts(background=True, uid=10001, gid=10001, timeout=timedelta(seconds=limits["seconds"])))
                if not call.id or call.error:
                    raise SandboxPolicyError("无法确认隔离命令已派发。")
                command_id = call.id
                await save_ref(sandbox.id, command_id)
            while True:
                status = await sandbox.commands.get_command_status(command_id)
                if status.running is False:
                    if status.exit_code != 0 or status.error:
                        raise SandboxPolicyError("隔离脚本执行失败或超时。")
                    break
                await asyncio.sleep(0.5)
            call = await sandbox.commands.run(["/usr/local/bin/python", "/opt/aiws/entry.py", "collect"],
                opts=RunCommandOpts(uid=10000, gid=10000, timeout=timedelta(seconds=20)))
            if call.exit_code != 0 or call.error:
                raise SandboxPolicyError("隔离产物不符合资源或文件要求。")
            return await self._collect(sandbox, limits)
        finally:
            if sandbox:
                await sandbox.close()

    async def execute_session(self, *, job_id, plan, files, workspace, session_id, remaining, remote_id, command_id,
                              recovering, save_ref, validate_job=None, browser_credentials=None):
        limits = plan["limits"]
        sandbox = None
        try:
            if remote_id and (recovering or await self.session_alive(remote_id)):
                sandbox = await Sandbox.connect(remote_id, connection_config=self.config)
            else:
                async for candidates in self.list(job_id=job_id):
                    if candidates:
                        raise SandboxPolicyError("任务容器已存在，不能重复派发。")
                sandbox = await Sandbox.create(image=plan["image"], connection_config=self.config,
                    resource=self._resources(limits), entrypoint=["/usr/bin/sleep", "infinity"],
                    timeout=timedelta(seconds=max(1, remaining)),
                    metadata={"aiws.namespace": self.namespace, "aiws.job": job_id, "aiws.session": session_id})
            if not recovering:
                await save_ref(sandbox.id, None)
                helper = Path(__file__).with_name("session_entry.py").read_bytes()
                await sandbox.files.write_files([WriteEntry(path="/work/.aiws-session.py", data=helper, mode=444)])
                await self._session_helper(sandbox, "reset")
                await self._stage_session(sandbox, plan, files, workspace)
                await self._session_helper(sandbox, "stage")
                action, uid = "execute", 10001
                if plan.get("kernel_mode") == "restart":
                    action, uid = "kernel-restart", 0
                elif plan.get("kernel_mode") == "execute":
                    helper = Path(__file__).with_name("session_kernel.py").read_bytes()
                    await sandbox.files.write_files([WriteEntry(path="/work/.aiws-kernel.py", data=helper, mode=444)])
                    if (await self._session_helper(sandbox, "kernel")).text.strip() == "created":
                        await sandbox.files.write_files([WriteEntry(path="/work/.aiws-kernel-created", data="created", mode=444)])
                call = await self._session_helper(sandbox, action, timeout=limits["seconds"], background=True, uid=uid)
                if not call.id:
                    raise SandboxPolicyError("无法确认隔离命令已派发。")
                command_id = call.id
                await save_ref(sandbox.id, command_id)
            if plan.get("browser"):
                command_result = asyncio.create_task(self._wait_command(sandbox, command_id))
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
                await self._wait_command(sandbox, command_id)
            await self._session_helper(sandbox, "collect")
            result = await self._collect_session(sandbox, limits)
            if plan.get("kernel_mode"):
                marker = await self._read(sandbox.files, ".aiws-kernel-created", 16, root="/work")
                result["kernel_state"] = "restarted" if plan["kernel_mode"] == "restart" else "new" if marker else "reused"
            return result
        finally:
            if sandbox:
                await sandbox.close()

    @staticmethod
    async def _session_helper(sandbox, action, *, timeout=20, background=False, uid=0):
        result = await sandbox.commands.run(["/usr/local/bin/python", "-I", "/work/.aiws-session.py", action],
            opts=RunCommandOpts(uid=uid, gid=uid, timeout=timedelta(seconds=timeout), background=background))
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
    async def _stage_session(sandbox, plan, files, workspace):
        root = "/work/.aiws-stage"
        command = plan.get("invocation") or ["/usr/local/bin/python", "-I", "-B", "/work/task.py"]
        if plan.get("script_path"):
            command = ["/usr/local/bin/python", "-E", "-s", "-B", f"/work/skill/{plan['script_path']}"]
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
        entries = [("task.py", plan["code"]), ("limits.json", json.dumps(plan["limits"])),
                   ("session-command.json", json.dumps(command))]
        entries += [(name if name.startswith("skill/") else f"in/{name}", data) for name, data in files]
        entries += [(f"workspace/{workspace_path(path)}", data) for path, data in workspace.items()]
        directories = {str(Path(root, name).parent) for name, _ in entries if "/" in name}
        if directories:
            await sandbox.files.create_directories([WriteEntry(path=path, mode=755) for path in sorted(directories)])
        for name, data in entries:
            await sandbox.files.write_files([WriteEntry(path=f"{root}/{name}", data=data,
                mode=644 if name.startswith("workspace/") else 444)])

    async def _collect_session(self, sandbox, limits):
        root = "/work/.aiws-snapshot"
        manifest = json.loads(await self._read(sandbox.files, "manifest.json", 262144, root=root))
        groups = {}
        for group, remaining, count, validate in (("workspace", limits["input_bytes"], 256, workspace_path),
                ("out", limits["artifact_bytes"], 16, artifact_name)):
            rows = manifest[group]
            if not isinstance(rows, list) or len(rows) > count:
                raise SandboxPolicyError("隔离文件清单无效。")
            result = {}
            for index, item in enumerate(rows):
                name, size = validate(item["name"]), item["size"]
                if type(size) is not int or not 0 <= size <= remaining or name in result:
                    raise SandboxPolicyError("隔离文件清单超过限额或包含重复项。")
                data = await self._read(sandbox.files, f"{group}-{index}", size, root=root)
                if len(data) != size:
                    raise SandboxPolicyError("隔离文件大小发生变化。")
                result[name] = data
                remaining -= size
            groups[group] = result
        stdout = (await self._read(sandbox.files, "stdout", limits["output_bytes"], root=root)).decode("utf-8", errors="replace")
        return {"stdout": stdout, "artifacts": list(groups["out"].items()), "workspace": groups["workspace"]}

    @staticmethod
    async def _read(files, name, limit, *, root="/work/export"):
        buffer = bytearray()
        async with aclosing(await files.read_bytes_stream(f"{root}/{name}")) as chunks:
            async for chunk in chunks:
                if len(buffer) + len(chunk) > limit:
                    raise SandboxPolicyError("隔离产物超过传输预算。")
                buffer.extend(chunk)
        return bytes(buffer)

    async def _collect(self, sandbox, limits):
        manifest = json.loads(await self._read(sandbox.files, "manifest.json", 32_768))
        if not isinstance(manifest, list) or len(manifest) > 16:
            raise SandboxPolicyError("隔离产物清单无效。")
        artifacts, names, remaining = [], set(), limits["artifact_bytes"]
        for index, item in enumerate(manifest):
            name, size = artifact_name(item["name"]), item["size"]
            if name in names or type(size) is not int or not 0 < size <= remaining:
                raise SandboxPolicyError("隔离产物清单包含重复或超限文件。")
            data = await self._read(sandbox.files, str(index), size)
            if len(data) != size:
                raise SandboxPolicyError("隔离产物大小在传输中发生变化。")
            artifacts.append((name, data))
            names.add(name)
            remaining -= size
        stdout = (await self._read(sandbox.files, "stdout", limits["output_bytes"])).decode("utf-8", errors="replace")
        return {"stdout": stdout, "artifacts": artifacts}
