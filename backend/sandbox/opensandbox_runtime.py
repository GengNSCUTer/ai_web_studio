"""仅 Worker 使用官方 SDK；容器只能访问独立 VM 的数据面。"""

import asyncio
from contextlib import aclosing
from datetime import timedelta
import ipaddress
import json
import os
import re
from urllib.parse import urlsplit

import httpx
from opensandbox import Sandbox
from opensandbox.config import ConnectionConfig
from opensandbox.manager import SandboxManager
from opensandbox.models.execd import RunCommandOpts
from opensandbox.models.filesystem import WriteEntry
from opensandbox.models.sandboxes import SandboxFilter

from app.services.sandbox_policy import SandboxPolicyError, artifact_name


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
                or not api_key or not re.fullmatch(r"(?:[^\s]+@)?sha256:[a-f0-9]{64}", self.image)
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
                sandbox = await Sandbox.create(image=self.image, connection_config=self.config,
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

    @staticmethod
    async def _read(files, name, limit):
        buffer = bytearray()
        async with aclosing(await files.read_bytes_stream(f"/work/export/{name}")) as chunks:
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
