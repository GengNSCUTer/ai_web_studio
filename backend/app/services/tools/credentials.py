from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.core.config import settings
from app.repositories.tool_config_repo import ToolConfigRepository
from app.services.secret_service import SecretService


@dataclass
class ToolCredential:
    provider_key: str
    api_key: str | None
    source: str
    is_enabled: bool


class ToolCredentialResolver:
    def __init__(self, db: Session | None = None, *, allow_env_fallback: bool | None = None) -> None:
        self.db = db
        self.repo = ToolConfigRepository(db) if db else None
        self.secrets = SecretService()
        self.allow_env_fallback = (
            settings.allow_env_tool_credential_fallback
            if allow_env_fallback is None
            else allow_env_fallback
        )

    def resolve(self, *, user_id: str | None, provider_key: str) -> ToolCredential:
        if self.repo and user_id:
            credential = self.repo.get_credential(user_id, provider_key)
            if credential:
                if not credential.is_enabled:
                    return ToolCredential(
                        provider_key=provider_key,
                        api_key=None,
                        source="user_disabled",
                        is_enabled=False,
                    )
                api_key = self.secrets.decrypt(credential.api_key)
                if not api_key:
                    env_key = self._env_api_key(provider_key)
                    return ToolCredential(
                        provider_key=provider_key,
                        api_key=env_key,
                        source=self._env_source(provider_key, env_key),
                        is_enabled=bool(env_key),
                    )
                return ToolCredential(
                    provider_key=provider_key,
                    api_key=api_key,
                    source="user",
                    is_enabled=True,
                )

        env_key = self._env_api_key(provider_key)
        return ToolCredential(
            provider_key=provider_key,
            api_key=env_key,
            source=self._env_source(provider_key, env_key),
            is_enabled=bool(env_key),
        )

    def _env_api_key(self, provider_key: str) -> str | None:
        if not self.allow_env_fallback:
            return None
        return self._raw_env_api_key(provider_key)

    def _env_source(self, provider_key: str, env_key: str | None) -> str:
        if env_key:
            return "env"
        if not self.allow_env_fallback and self._raw_env_api_key(provider_key):
            return "env_fallback_disabled"
        return "missing"

    @staticmethod
    def _raw_env_api_key(provider_key: str) -> str | None:
        if provider_key == "tavily":
            return settings.tavily_api_key.strip() or None
        if provider_key == "amap":
            return settings.amap_api_key.strip() or None
        if provider_key == "exa":
            return settings.exa_api_key.strip() or None
        if provider_key == "context7":
            return settings.context7_api_key.strip() or None
        if provider_key == "mineru":
            return settings.mineru_api_token.strip() or None
        return None

    def is_tool_enabled_for_workspace(self, *, project_id: str | None, tool_key: str, execution_kind=None) -> bool:
        if not self.repo or not project_id:
            return True
        from app.services.tools.sandbox_keys import SANDBOX_EXECUTE

        setting = self.repo.get_workspace_setting(project_id, tool_key)
        if not setting:
            return True
        return setting.is_enabled and (tool_key != SANDBOX_EXECUTE or execution_kind not in {"code", "script"}
                                       or setting.sandbox_code_enabled)

    def get_workspace_permission_mode(self, *, project_id: str | None) -> str:
        repo = getattr(self, "repo", None)
        if not repo or not project_id:
            return "ask"
        policy = repo.get_workspace_policy(project_id)
        if not policy or policy.permission_mode not in {"read_only", "ask", "full_workspace"}:
            return "ask"
        return policy.permission_mode
