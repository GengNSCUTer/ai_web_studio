"""模型以本次任务的沙箱授权调度命令、读取和编辑工作副本。"""

import json

from app.schemas.plugins import SandboxBrowserPlan, SandboxCodePreviewCreate, SandboxSessionOperation
from app.services.sandbox_service import SandboxService
from app.services.plugin_service import PluginError
from app.services.sandbox_policy import runtime_command
from app.services.tools.schemas import ExternalSource, redact_sensitive_text


class SandboxPythonProvider:
    def __init__(self, *, db, user_id, project_id):
        self.db, self.user_id, self.project_id = db, user_id, project_id
        self.run_id = None

    def service(self):
        if not self.db or not self.user_id or not self.project_id:
            raise PluginError('通用代码执行需要当前用户和工作区。')
        return SandboxService(self.db)

    def task_id(self):
        from app.services.tools.business_receipt import current_business_invocation

        current = current_business_invocation.get()
        return current[0].claim.run_id if current else self.run_id

    def session(self, service, session_id, *, lock):
        row = service.workspace.lock(self.user_id, session_id, task_id=self.task_id(), for_tool=True, lock=lock)
        if row.project_id != self.project_id:
            raise PluginError("沙箱会话不属于当前工作区。")
        return row

    def preview(self, arguments, tool_key='sandbox.python.execute'):
        service = self.service()
        session_id = arguments.get('session_id')
        session = self.session(service, session_id, lock=False) if session_id else None
        command, browser, mcp, code = None, None, None, arguments.get('code')
        skill_key, script_path = arguments.get('skill_key'), arguments.get('script_path')
        if tool_key == 'sandbox.execute':
            if not session:
                raise PluginError('受控命令需要当前任务已批准的沙箱会话。')
            scope = json.loads(session.authorization_json)
            command = runtime_command(scope['runtime'], arguments['program'], arguments['arguments'])
            code = 'pass'
        elif tool_key == 'sandbox.browser.run':
            browser = SandboxBrowserPlan.model_validate(arguments).model_dump(exclude={'session_id'})
            code = 'pass'
        elif tool_key == 'sandbox.mcp.call':
            if not session or not (skill := json.loads(session.authorization_json).get('skill')):
                raise PluginError('stdio MCP 必须来自当前会话已授权的 Skill。')
            skill_key = skill['key']
            _, manifest = service.plugins.require_enabled(self.user_id, skill_key, self.project_id)
            release = service.plugins.publication(self.user_id, manifest)
            approved = json.loads(release.manifest_json).get('skill_metadata', {}) if release else {}
            server = approved.get('stdio_mcp') or {}
            script_path = server.get('server')
            if not script_path or arguments['tool'] not in server.get('tools', ()):
                raise PluginError('该 stdio MCP 工具未列入已审核版本的权限清单。')
            mcp = {'server': script_path, 'tool': arguments['tool'], 'arguments': arguments['arguments']}
        return service.preview_code(self.user_id, SandboxCodePreviewCreate(
            project_id=self.project_id, code=code, skill_key=skill_key,
            script_path=script_path, script_arguments=arguments.get('script_arguments', []),
            file_ids=arguments.get('file_ids', []), session_id=session_id,
            task_session=arguments.get('task_session', False), runtime=arguments.get('runtime'), kernel_mode=arguments.get('kernel_mode')),
            tool_key=tool_key, invocation=command, browser=browser, mcp=mcp)

    def workspace_action(self, call):
        from app.services.tools.business_receipt import link_business_receipt, lock_business_receipt

        service = self.service()
        params, key = call.arguments, call.tool_key
        if key == 'sandbox.jobs.cancel':
            receipt = lock_business_receipt(self.db, key)
            row = service.get(self.user_id, params['job_id'], lock=True)
            if row.project_id != self.project_id or not row.session_id:
                raise PluginError('只可取消当前任务授权下的沙箱命令。')
            self.session(service, row.session_id, lock=False)
            link_business_receipt(receipt, 'sandbox_cancel', row.id)
            result = service.cancel(self.user_id, row.id)
            self.db.commit()
            details = {'job_id': row.id, 'status': result['status']}
        else:
            writes = {'sandbox.files.write': 'write', 'sandbox.files.patch': 'patch', 'sandbox.files.delete': 'delete'}
            operation = writes.get(key)
            receipt = lock_business_receipt(self.db, key) if operation else None
            row = self.session(service, params['session_id'], lock=bool(operation))
            if operation:
                details = service.workspace.apply_operation(row, SandboxSessionOperation(operation=operation, **params))
                link_business_receipt(receipt, 'sandbox_workspace', row.id)
                self.db.commit()
            elif key == 'sandbox.files.list':
                details = {'files': service.workspace.list_files(row), 'session_id': row.id, 'version': row.workspace_version}
            elif key == 'sandbox.files.read':
                details = service.workspace.read_file(row, params['path'], params.get('offset', 0))
                details['content'] = redact_sensitive_text(details['content'])
            elif key == 'sandbox.workspace.commit':
                details = service.workspace.preview(row)
                for change in details['changes']:
                    if 'diff' in change:
                        change['diff'] = redact_sensitive_text(change['diff'])
                details['confirm_url'] = f'/plugins?session={row.id}'
            else:
                raise PluginError('沙箱工具不受支持。')
            details['session_id'] = row.id
        description = details.get('content') or json.dumps(details, ensure_ascii=False)
        return [ExternalSource('sandbox_workspace', 'sandbox', '沙箱工作区', description,
                               metadata={'tool_key': key, 'session_id': row.session_id if key == 'sandbox.jobs.cancel' else row.id,
                                         'version': details.get('version'), 'raw': details})], details

    def read_skill_resource(self, call):
        service = self.service()
        key, path = call.arguments["skill_key"], call.arguments["path"]
        installation, manifest = service.plugins.require_enabled(self.user_id, key, self.project_id)
        publication = service.plugins.publication(self.user_id, manifest)
        bundle = json.loads(publication.manifest_json).get("bundle", {}) if publication else {}
        if path == "@list":
            entries = "\n".join(sorted(bundle))
            return [ExternalSource("skill_resource", "skills", "Skill 资源目录", entries,
                                   metadata={"skill_key": key, "release_id": installation.release_id})], {}
        entry = bundle.get(path)
        if entry is None or not (path.startswith(("assets/", "references/")) or path in {
                "SKILL.md", "LICENSE", "LICENSE.txt", "README.md", "requirements.txt", "pyproject.toml"}):
            raise PluginError("当前启用版本没有此 Skill 资源。")
        if not isinstance(entry, str):
            return [ExternalSource("skill_resource", "skills", path,
                "二进制模板。运行本 Skill 的已审核 Python 脚本时可在 /work/skill/ 下访问。",
                metadata={"skill_key": key, "release_id": installation.release_id})], {}
        offset = call.arguments.get("offset", 0)
        page = entry[offset:offset + 6000]
        cursor = offset + len(page) if offset + len(page) < len(entry) else None
        return [ExternalSource("skill_resource", "skills", path, page,
                               metadata={"skill_key": key, "release_id": installation.release_id, "next_offset": cursor})], {"next_offset": cursor}

    async def run(self, call):
        service = self.service()
        row = service.get(self.user_id, call.arguments['job_id'])
        if row.project_id != self.project_id:
            raise PluginError('任务不属于当前工作区。')
        if row.status == "succeeded":
            service.authorize(row)
        result = service.public(row)["result"] or {}
        text = f"沙箱任务状态：{row.status}。"
        artifacts = result.get("artifacts", [])
        if row.status == "succeeded":
            if kernel := result.get("kernel_state"):
                text += f" Python Kernel: {kernel}。"
            stdout = result.get("stdout", "")
            offset = call.arguments.get("stdout_offset", 0)
            if stdout:
                page = stdout[offset:offset + 4096]
                text += "\n" + page
                if offset + len(page) < len(stdout):
                    text += f"\n还有日志，使用 stdout_offset={offset + len(page)} 继续读取。"
            for item in artifacts:
                text += f"\n[{item['name']}]({item['download_url']})"
        elif row.error:
            text += "\n" + row.error
        source = ExternalSource(source_type="sandbox_result", provider="sandbox", title="Python 隔离执行结果",
            display_text=text, metadata={"job_id": row.id, "status": row.status, "tool_key": call.tool_key,
                "artifact_names": [item["name"] for item in artifacts], "artifacts": artifacts})
        if row.session_id:
            source.metadata['session_id'] = row.session_id
        return [source], {"job_status": row.status, "session_id": row.session_id}
