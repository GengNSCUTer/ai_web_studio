"""沙箱工具标识与旧持久化权限兼容。"""

SANDBOX_EXECUTE = "sandbox.execute"
LEGACY_SANDBOX_PYTHON = "sandbox.python.execute"
SANDBOX_PREVIEW_COMMIT = "sandbox.workspace.preview_commit"
LEGACY_SANDBOX_COMMIT = "sandbox.workspace.commit"


def setting_keys(tool_key, execution_kind=None):
    if tool_key == LEGACY_SANDBOX_PYTHON or (
        tool_key == SANDBOX_EXECUTE and execution_kind in {"code", "script"}
    ):
        return (SANDBOX_EXECUTE, LEGACY_SANDBOX_PYTHON)
    if tool_key in {SANDBOX_PREVIEW_COMMIT, LEGACY_SANDBOX_COMMIT}:
        return (SANDBOX_PREVIEW_COMMIT, LEGACY_SANDBOX_COMMIT)
    return (tool_key,)


def canonical_skill_tool_keys(keys):
    return list(dict.fromkeys(SANDBOX_EXECUTE if key == LEGACY_SANDBOX_PYTHON else key for key in keys))
