"""模型以本次任务的沙箱授权调度命令、读取和编辑工作副本。"""

import json

from app.schemas.plugins import SandboxBrowserPlan, SandboxExecutionRequest, SandboxSessionOperation
from app.services.sandbox_service import SandboxService
from app.services.plugin_service import PluginError
from app.services.tools.sandbox_keys import SANDBOX_PREVIEW_COMMIT
from app.services.tools.business_receipt import sandbox_job_outcome
from app.services.tools.schemas import ExternalSource, redact_sensitive_text


class SandboxToolProvider:
    def __init__(self, *, db, user_id, project_id):
        self.db, self.user_id, self.project_id = db, user_id, project_id
        self.run_id = None
        self.expected_release = None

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

    def submit(self, call, definition):
        params = dict(call.arguments)
        kind = definition.adapter.get("execution_kind") or params.pop("execution_type")
        task_id = self.task_id()
        if kind == "browser":
            session_id = params.get("session_id")
            request = {"session_id": session_id, "task_session": not session_id,
                       "execution": {"kind": kind, "plan": SandboxBrowserPlan(**params)}}
        else:
            scope = {key: params.pop(key) for key in ("file_ids", "session_id", "task_session", "runtime") if key in params}
            if definition.sandbox_session == "create" and task_id and not scope.get("session_id"):
                scope.setdefault("task_session", True)
            request = {**scope, "execution": {"kind": kind, **params}}
        payload = SandboxExecutionRequest(project_id=self.project_id, **request)
        job = self.service().submit_execution(self.user_id, payload, tool_key=call.tool_key,
            task_id=task_id, for_tool=True, independent_approval=definition.independent_approval,
            expected_release=self.expected_release)
        return sandbox_job_outcome(call, job["id"], job["status"], job["session_id"])

    def run(self, call, definition):
        if definition.requires_sandbox_worker:
            return self.submit(call, definition)
        if call.tool_key == "sandbox.jobs.get":
            return self.get_job(call)
        return self.workspace_action(call)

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
            elif key == SANDBOX_PREVIEW_COMMIT:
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

    def get_job(self, call):
        service = self.service()
        row = service.get(self.user_id, call.arguments['job_id'])
        if row.project_id != self.project_id:
            raise PluginError('任务不属于当前工作区。')
        if row.status == "succeeded":
            service.authorize_result(row)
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
        source = ExternalSource(source_type="sandbox_result", provider="sandbox", title="沙箱执行结果",
            display_text=text, metadata={"job_id": row.id, "status": row.status, "tool_key": call.tool_key,
                "artifact_names": [item["name"] for item in artifacts], "artifacts": artifacts})
        if row.session_id:
            source.metadata['session_id'] = row.session_id
        return [source], {"job_status": row.status, "session_id": row.session_id}
