"""模型只能提出待批准的代码；查询结果同样限制到当前用户与项目。"""

import json

from app.schemas.plugins import SandboxCodePreviewCreate
from app.services.sandbox_service import SandboxService
from app.services.plugin_service import PluginError
from app.services.tools.schemas import ExternalSource


class SandboxPythonProvider:
    def __init__(self, *, db, user_id, project_id):
        self.db, self.user_id, self.project_id = db, user_id, project_id

    def service(self):
        if not self.db or not self.user_id or not self.project_id:
            raise PluginError('通用代码执行需要当前用户和工作区。')
        return SandboxService(self.db)

    def preview(self, arguments):
        return self.service().preview_code(self.user_id, SandboxCodePreviewCreate(
            project_id=self.project_id, code=arguments.get('code'), skill_key=arguments.get('skill_key'),
            script_path=arguments.get('script_path'), file_ids=arguments.get('file_ids', [])))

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
        if entry is None or not path.startswith(("assets/", "references/")):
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
        return [source], {"job_status": row.status}
