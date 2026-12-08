"""读取当前安装版本的 Skill 资源。"""

import json

from app.services.plugin_service import PluginError, PluginService
from app.services.tools.schemas import ExternalSource


class SkillResourceProvider:
    def __init__(self, *, db, user_id, project_id):
        self.db, self.user_id, self.project_id = db, user_id, project_id

    def run(self, call):
        if not self.db or not self.user_id or not self.project_id:
            raise PluginError("Skill 资源需要工作区上下文。")
        service = PluginService(self.db)
        key, path = call.arguments["skill_key"], call.arguments["path"]
        installation, manifest = service.require_enabled(self.user_id, key, self.project_id)
        publication = service.publication(self.user_id, manifest)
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
