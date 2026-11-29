"""目录发行、审核和撤回。安装权限仍由 PluginService 校验。"""

import json
import os

from sqlalchemy import Select, and_, or_, select

from app.models.plugin import PluginInstallation, PluginPublication, PluginRelease
from app.models.tool_config import McpServer, McpTool
from app.models.user import User
from app.services.runtime_lease import utcnow
from app.services.tools.action_guard import SECRET
from app.services.tools.catalog import ToolCatalog

PUBLIC_TOOLS = frozenset({"workspace.files.list", "workspace.files.search", "workspace.files.read",
                          "workspace.files.inspect_csv", "agent.artifacts.list", "agent.artifacts.read"})
ACTIVE_RELEASES = ("approved", "private_ready")


class PluginMarketError(ValueError):
    pass


class PluginMarket:
    def __init__(self, db):
        self.db = db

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

    def submit(self, user_id, payload):
        keys = list(dict.fromkeys(payload.tool_keys))
        if any(len(key) > 220 for key in keys) or any(SECRET.search(value) for value in (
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
        key = f"market.{user_id.replace('-', '')}.{payload.slug}"
        self.db.scalar(select(User.id).where(User.id == user_id).with_for_update())
        existing_visibility = self.db.scalar(select(PluginPublication.visibility).where(PluginPublication.plugin_key == key).limit(1))
        if existing_visibility and existing_visibility != payload.visibility:
            raise PluginMarketError("同一插件的新版须保持可见范围，更改范围请使用新的标识。")
        row = PluginPublication(user_id=user_id, plugin_key=key, version=payload.version, visibility=payload.visibility,
            status="pending_review" if payload.visibility == "public" else "private_ready",
            manifest_json=json.dumps({**payload.model_dump(), "tool_keys": keys, "mcp_reviews": reviews}, ensure_ascii=False),
            published_at=utcnow() if payload.visibility == "private" else None)
        self.db.add(row)
        self.db.commit()
        return self.public(row, include_manifest=True)

    def review(self, user_id, release_id, payload):
        if SECRET.search(payload.reason):
            raise PluginMarketError("审核说明不能包含凭据。")
        row = self.db.scalar(select(PluginPublication).where(PluginPublication.id == release_id).with_for_update())
        if not row:
            raise PluginMarketError("发行版本不存在。")
        owner_revoke = row.user_id == user_id and payload.decision == "revoke"
        if not owner_revoke and (not self.can_review(user_id) or row.user_id == user_id or row.visibility != "public"):
            raise PluginMarketError("只有独立审核员可以审核公开发行，作者可撤回自己的版本。")
        states = {"approve": ("pending_review",), "reject": ("pending_review",),
                  "revoke": (*ACTIVE_RELEASES, "pending_review")}
        if row.status not in states[payload.decision]:
            raise PluginMarketError("发行状态已变化，请刷新审核列表。")
        row.status = {"approve": "approved", "reject": "rejected", "revoke": "revoked"}[payload.decision]
        row.reviewer_id, row.review_reason = user_id, payload.reason
        if payload.decision == "approve":
            row.published_at = utcnow()
        self.db.commit()
        return self.public(row, include_manifest=True)

    @staticmethod
    def public(row, *, include_manifest=False):
        payload = json.loads(row.manifest_json)
        payload.pop("mcp_reviews", None)
        return {"id": row.id, "plugin_key": row.plugin_key, "version": row.version, "visibility": row.visibility,
                "status": row.status, "name": payload["name"], "kind": payload["kind"], "description": payload["description"],
                "review_reason": row.review_reason, **({"manifest": payload} if include_manifest else {})}

    def submissions(self, user_id):
        review = self.can_review(user_id)
        query = select(PluginPublication).where(or_(PluginPublication.user_id == user_id,
            and_(PluginPublication.visibility == "public", PluginPublication.status.in_(("pending_review", "approved"))) if review else False))
        return {"can_review": review, "submissions": [{**self.public(row, include_manifest=True), "is_author": row.user_id == user_id}
            for row in self.db.scalars(query.order_by(PluginPublication.created_at.desc()).limit(100))]}

    @staticmethod
    def _available_query(user_id) -> Select:
        return select(PluginPublication).where(or_(
            and_(PluginPublication.status == "approved", PluginPublication.visibility == "public"),
            and_(PluginPublication.status == "private_ready", PluginPublication.user_id == user_id)))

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
        keys = payload["tool_keys"]
        return {"plugin_key": row.plugin_key, "version": row.version, "name": payload["name"],
            "description": payload["description"], "skills": [row.plugin_key], "publication_id": row.id,
            "publication_kind": row.status, "source": "私有导入" if row.visibility == "private" else "审核发行",
            "review_status": "approved", "compatibility": "plugin-v1", "dependencies": [], "domains": [],
            "scripts": [], "examples": [], "artifact_types": [], "tool_keys": keys,
            "permissions": ["调用当前账户已审核的只读 MCP"] if payload["kind"] == "mcp" else
                ["读取获授权的工作区资料"] if keys else ["应用声明式方法和输出格式"]}

    @staticmethod
    def skill_record(row):
        payload = json.loads(row.manifest_json)
        return {"skill_key": row.plugin_key, "version": row.version, "display_name": payload["name"],
            "description": payload["description"], "requires_project": True, "requires_tool_execution": bool(payload["tool_keys"]),
            "required_tool_keys": payload["tool_keys"], "optional_tool_keys": [],
            "instructions": [payload["instructions"] or "按当前用户原始目标执行。"],
            "output_contract": [payload["output_contract"]], "source_kind": "market_private" if row.visibility == "private" else "market_reviewed"}

    def capabilities_current(self, user_id, row):
        payload = json.loads(row.manifest_json)
        if payload["kind"] != "mcp":
            return True
        try:
            return self._validate_mcp(user_id, payload["tool_keys"]) == payload["mcp_reviews"]
        except PluginMarketError:
            return False

    def installed_skills(self, user_id):
        pairs = self.db.execute(select(PluginInstallation, PluginRelease).join(PluginRelease, PluginRelease.id == PluginInstallation.release_id)
            .where(PluginInstallation.user_id == user_id, PluginInstallation.plugin_key.like("market.%"),
                   PluginRelease.user_id == user_id, PluginRelease.plugin_key == PluginInstallation.plugin_key)).all()
        result = {}
        for installation, release in pairs:
            manifest = json.loads(release.manifest_json)
            if not manifest.get("publication_id"):
                continue
            row = self.active(user_id, installation.plugin_key, manifest["publication_id"])
            if row and self.capabilities_current(user_id, row):
                result[row.plugin_key] = self.skill_record(row)
        return result
