"""目录发行、审核和撤回。安装权限仍由 PluginService 校验。"""

import json
import os
import re

from sqlalchemy import Select, and_, or_, select

from app.models.plugin import PluginInstallation, PluginPublication, PluginRelease
from app.models.tool_config import McpServer, McpTool
from app.models.user import User
from app.services.runtime_lease import utcnow
from app.services.skill_bundle import load_skill_bundle
from app.services.skill_catalog import SkillCatalog
from app.services.tools.action_guard import contains_secret
from app.services.tools.catalog import ToolCatalog
from app.services.tools.sandbox_keys import SANDBOX_EXECUTE

PUBLIC_TOOLS = frozenset({"workspace.files.list", "workspace.files.search", "workspace.files.read",
                          "workspace.files.inspect_csv", "agent.artifacts.list", "agent.artifacts.read",
                          "web.exa.search", "web.exa.fetch", "web.tavily.search", "docs.context7.resolve", "docs.context7.query",
                          "github.repository.read", "github.issue.read", "github.pull_request.read", "feishu.docx.read"})
ACTIVE_RELEASES = ("approved", "private_ready")


class PluginMarketError(ValueError):
    pass


class PluginMarket:
    def __init__(self, db, *, followup_project=None):
        self.db = db
        self.followup_project = followup_project

    def finish(self):
        # 专属方法的发布、安装、授权与计划版本共用调用方的一次事务。
        if self.followup_project is None:
            self.db.commit()
        else:
            self.db.flush()

    @staticmethod
    def method_keys(user_id):
        return select(PluginPublication.plugin_key).where(
            PluginPublication.user_id == user_id, PluginPublication.followup_project_id.is_not(None))

    @staticmethod
    def can_review(user_id):
        return user_id in {value.strip() for value in os.getenv("AIWS_PLUGIN_REVIEWERS", "").split(",") if value.strip()}

    def _validate_mcp(self, user_id, keys):
        if not keys:
            raise PluginMarketError("请选择已经通过审核的只读 MCP 工具标识。")
        rows = self.db.execute(select(McpTool, McpServer).join(McpServer, McpServer.id == McpTool.server_id)
            .where(McpServer.user_id == user_id, McpTool.tool_key.in_(keys))).all()
        reviews = {tool.tool_key: [tool.onboarding_config_digest, tool.onboarding_contract_digest]
                   for tool, server in rows if tool.read_only and tool.risk_reviewed and tool.risk_level in {"low", "medium"}
                   and server.is_enabled and tool.is_enabled
                   and ToolCatalog._is_mcp_tool_onboarding_approved(tool=tool, server=server)}
        if set(keys) != set(reviews):
            raise PluginMarketError("所选工具必须属于本人、已启用并通过 MCP 只读审核。")
        return reviews

    def submit(self, user_id, payload, *, followup_sources=None):
        keys = list(dict.fromkeys(payload.tool_keys))
        if any(len(key) > 220 for key in keys) or any(contains_secret(value) for value in (
                payload.name, payload.description, payload.instructions, payload.output_contract)):
            raise PluginMarketError("工具标识过长或清单含凭据，请修改后提交。")
        reviews = {}
        if payload.kind == "mcp":
            if payload.visibility != "private":
                raise PluginMarketError("自带 MCP 连接仅支持私有导入。")
            reviews = self._validate_mcp(user_id, keys)
        elif (payload.visibility == "public" and not set(keys).issubset(PUBLIC_TOOLS)) or (
                payload.visibility == "private" and keys):
            raise PluginMarketError("私有 Skill 仅导入编排说明，公开 Skill 只能申请目录允许的只读工具。")
        if self.followup_project and (not followup_sources or payload.kind != "skill"
                                      or payload.visibility != "private" or keys):
            raise PluginMarketError("跟进方法仅允许私有无工具说明。")
        return self._submit(user_id, {**payload.model_dump(), "tool_keys": keys, "mcp_reviews": reviews},
                            followup_sources=followup_sources)

    def submit_bundle(self, user_id, name, content, *, version, visibility, source=None):
        slug, description, instructions, tools, entries, metadata = load_skill_bundle(name, content)
        if visibility not in {"public", "private"} or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,31}", version):
            raise PluginMarketError("Skill 版本或可见范围无效。")
        if len(tools) > 16 or not set(tools).issubset(PUBLIC_TOOLS | {SANDBOX_EXECUTE, "sandbox.jobs.get", "skills.resources.read"}):
            raise PluginMarketError("Skill 声明了当前市场不允许的工具。")
        if len(instructions) > 48_000 or any(len(entries[path].encode("utf-8")) > 65_536 for path in entries if path.startswith("scripts/")):
            raise PluginMarketError("Skill 说明或单个 Python 脚本超过可用预算，请拆分资源。")
        if any(contains_secret(value) for value in (description, instructions, json.dumps(metadata), *entries.values()) if isinstance(value, str)):
            raise PluginMarketError("Skill 内容可能含有凭据，请先移除。")
        if len(instructions) > SkillCatalog.MAX_IMPORTED_INSTRUCTION_CHARS - 1_024:
            entries["SKILL.md"] = instructions
            instructions = "先使用 skills.resources.read 读取 SKILL.md，按 next_offset 续读，再执行本次任务。"
        scripts = sorted(key for key in entries if key.startswith("scripts/"))
        optional = set()
        if scripts:
            optional.update({SANDBOX_EXECUTE, "sandbox.jobs.get"})
        if metadata.get("stdio_mcp"):
            optional.add("sandbox.mcp.call")
        if entries:
            optional.add("skills.resources.read")
        if len(set(tools) | optional) > 16:
            raise PluginMarketError("Skill 所需与可选工具合计最多 16 个。")
        return self._submit(user_id, {"slug": slug, "name": slug, "version": version, "kind": "skill",
            "visibility": visibility, "description": description, "instructions": instructions,
            "output_contract": "完成用户指定的交付，并据实说明工具结果。", "tool_keys": tools,
            "bundle": entries, "skill_metadata": metadata, "source": source,
            "optional_tool_keys": sorted(optional.difference(tools))}, review_required=True)

    def _submit(self, user_id, payload, *, review_required=False, followup_sources=None):
        key = f"market.{user_id.replace('-', '')}.{payload['slug']}"
        self.db.scalar(select(User.id).where(User.id == user_id).with_for_update())
        previous = self.db.execute(select(PluginPublication.visibility, PluginPublication.followup_project_id)
                                   .where(PluginPublication.plugin_key == key).limit(1)).first()
        if previous and previous.followup_project_id != self.followup_project:
            raise PluginMarketError("此标识已由其他范围的发行使用。")
        if previous and previous.visibility != payload["visibility"]:
            raise PluginMarketError("同一插件的新版须保持可见范围，更改范围请使用新的标识。")
        ready = payload["visibility"] == "private" and not review_required
        row = PluginPublication(user_id=user_id, plugin_key=key, version=payload["version"], visibility=payload["visibility"],
            status="private_ready" if ready else "pending_review", manifest_json=json.dumps(payload, ensure_ascii=False),
            published_at=utcnow() if ready else None, followup_project_id=self.followup_project,
            followup_sources=followup_sources)
        self.db.add(row)
        self.finish()
        return self.public(row, include_manifest=True)

    def review(self, user_id, release_id, payload):
        if contains_secret(payload.reason):
            raise PluginMarketError("审核说明不能包含凭据。")
        row = self.db.scalar(select(PluginPublication).where(PluginPublication.id == release_id).with_for_update())
        if not row or row.followup_project_id != self.followup_project:
            raise PluginMarketError("发行版本不存在。")
        owner_revoke = row.user_id == user_id and payload.decision == "revoke"
        if not owner_revoke and (not self.can_review(user_id) or row.user_id == user_id or (row.visibility != "public" and "bundle" not in json.loads(row.manifest_json))):
            raise PluginMarketError("只有独立审核员可以审核，作者可撤回自己的版本。")
        states = {"approve": ("pending_review",), "reject": ("pending_review",),
                  "revoke": (*ACTIVE_RELEASES, "pending_review")}
        if row.status not in states[payload.decision]:
            raise PluginMarketError("发行状态已变化，请刷新审核列表。")
        row.status = {"approve": "approved", "reject": "rejected", "revoke": "revoked"}[payload.decision]
        row.reviewer_id, row.review_reason = user_id, payload.reason
        if payload.decision == "approve":
            row.published_at = utcnow()
        self.finish()
        return self.public(row, include_manifest=True)

    @staticmethod
    def public(row, *, include_manifest=False):
        payload = json.loads(row.manifest_json)
        payload.pop("mcp_reviews", None)
        bundle = payload.pop("bundle", None)
        if bundle is not None:
            payload["bundle_paths"] = sorted(bundle)
        return {"id": row.id, "plugin_key": row.plugin_key, "version": row.version, "visibility": row.visibility,
                "status": row.status, "name": payload["name"], "kind": payload["kind"], "description": payload["description"],
                "review_reason": row.review_reason, **({"manifest": payload} if include_manifest else {})}

    def submissions(self, user_id):
        review = self.can_review(user_id)
        query = select(PluginPublication).where(PluginPublication.followup_project_id.is_(None), or_(PluginPublication.user_id == user_id,
            PluginPublication.status.in_(("pending_review", "approved")) if review else False))
        return {"can_review": review, "submissions": [{**self.public(row, include_manifest=True), "is_author": row.user_id == user_id}
            for row in self.db.scalars(query.order_by(PluginPublication.created_at.desc()).limit(100))]}

    def review_resource(self, user_id, release_id, path):
        row = self.db.get(PluginPublication, release_id)
        if not row or row.followup_project_id is not None or (row.user_id != user_id and not self.can_review(user_id)):
            raise PluginMarketError("无权访问 Skill 审核资源。")
        value = json.loads(row.manifest_json).get("bundle", {}).get(path)
        if value is None:
            raise PluginMarketError("Skill 审核资源不存在。")
        return value

    def _available_query(self, user_id) -> Select:
        if self.followup_project is not None:
            return select(PluginPublication).where(PluginPublication.followup_project_id == self.followup_project,
                PluginPublication.user_id == user_id, PluginPublication.visibility == "private",
                PluginPublication.status == "private_ready")
        return select(PluginPublication).where(PluginPublication.followup_project_id.is_(None), or_(
            and_(PluginPublication.status == "approved", PluginPublication.visibility == "public"),
            and_(PluginPublication.status.in_(("private_ready", "approved")), PluginPublication.user_id == user_id)))

    def active(self, user_id, key, release_id=None):
        query = self._available_query(user_id).where(PluginPublication.plugin_key == key)
        if release_id:
            query = query.where(PluginPublication.id == release_id)
        return self.db.scalar(query.order_by(PluginPublication.published_at.desc(), PluginPublication.id.desc()).limit(1))

    def visible(self, user_id):
        # 同一个插件在目录仅展示当前发布版本，已安装版本独立从安装快照取。
        query = self._available_query(user_id).order_by(PluginPublication.published_at.desc(), PluginPublication.id.desc())
        entries = {}
        for row in self.db.scalars(query.limit(300)):
            entries.setdefault(row.plugin_key, self.definition(row))
        return entries

    @staticmethod
    def definition(row):
        payload = json.loads(row.manifest_json)
        keys = [*payload["tool_keys"], *payload.get("optional_tool_keys", [])]
        scripts = sorted(key for key in payload.get("bundle", {}) if key.startswith("scripts/"))
        return {"plugin_key": row.plugin_key, "version": row.version, "name": payload["name"],
            "description": payload["description"], "skills": [row.plugin_key], "publication_id": row.id,
            "publication_kind": row.status, "source": "私有导入" if row.visibility == "private" else "审核发行",
            "review_status": "approved", "compatibility": payload.get("skill_metadata", {}).get("compatibility", "plugin-v1"),
            "dependencies": payload.get("skill_metadata", {}).get("dependencies", []), "domains": [],
            "scripts": scripts, "examples": [], "artifact_types": [], "tool_keys": keys,
            "permissions": ["调用当前账户已审核的只读 MCP"] if payload["kind"] == "mcp" else
                (["读取获授权的工作区资料"] if keys else ["应用声明式方法和输出格式"])
                + (["在用户明确授权后执行已审核的 Python 脚本"] if scripts else [])}

    @staticmethod
    def skill_record(row):
        payload = json.loads(row.manifest_json)
        bundle = sorted(payload.get("bundle", {}))
        instructions = [payload["instructions"] or "按当前用户原始目标执行。"]
        if bundle:
            runtime = payload.get("skill_metadata", {}).get("runtime", "office")
            instructions.append(f"Skill 标识 {row.plugin_key}，运行环境 {runtime}。审核包提供 {len(bundle)} 个资源。使用 skills.resources.read 用 path=@list 查询目录，按路径读取资源；仅在任务需要时调用 sandbox.execute，设置 execution_type=script 并传本 Skill 标识和已审核脚本路径。")
            if len("、".join(bundle)) <= 750:
                instructions.append("资源路径：" + "、".join(bundle))
        return {"skill_key": row.plugin_key, "version": row.version, "display_name": payload["name"],
            "description": payload["description"], "requires_project": True, "requires_tool_execution": bool(payload["tool_keys"]),
            "required_tool_keys": payload["tool_keys"], "optional_tool_keys": payload.get("optional_tool_keys", []),
            "instructions": instructions,
            "output_contract": [payload["output_contract"]], "source_kind": "market_private" if row.visibility == "private" else "market_reviewed"}

    def capabilities_current(self, user_id, row):
        payload = json.loads(row.manifest_json)
        if payload["kind"] != "mcp":
            return True
        try:
            return self._validate_mcp(user_id, payload["tool_keys"]) == payload["mcp_reviews"]
        except PluginMarketError:
            return False

    def installed_skills(self, user_id, *, key=None):
        query = (select(PluginInstallation, PluginRelease).join(PluginRelease, PluginRelease.id == PluginInstallation.release_id)
            .where(PluginInstallation.user_id == user_id, PluginInstallation.plugin_key.like("market.%"),
                   PluginRelease.user_id == user_id, PluginRelease.plugin_key == PluginInstallation.plugin_key))
        if self.followup_project is None:
            query = query.where(PluginInstallation.plugin_key.not_in(self.method_keys(user_id)))
        if key is not None:
            query = query.where(PluginInstallation.plugin_key == key)
        pairs = self.db.execute(query.execution_options(populate_existing=True)).all()
        result = {}
        for installation, release in pairs:
            manifest = json.loads(release.manifest_json)
            if not manifest.get("publication_id"):
                continue
            row = self.active(user_id, installation.plugin_key, manifest["publication_id"])
            if row and self.capabilities_current(user_id, row):
                result[row.plugin_key] = self.skill_record(row)
        return result
