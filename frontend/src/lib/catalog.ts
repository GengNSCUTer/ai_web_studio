import type { McpTool, SkillInstallation, ToolSettings } from "./types";
export function reviewed(tool: McpTool) {
  return (
    tool.onboarding_review_status === "approved" &&
    tool.read_only &&
    tool.risk_reviewed &&
    ["low", "medium"].includes(tool.risk_level)
  );
}
export function source(skill: SkillInstallation) {
  if (skill.source_kind === "personal_guide") return "guide";
  if (skill.source_kind?.startsWith("market_")) return "market";
  return "account";
}
export function toolEnabled(settings: ToolSettings, key: string) {
  return (
    settings.workspace_settings.find((s) => s.tool_key === key)?.is_enabled ??
    settings.tools.find((t) => t.tool_key === key)?.enabled_by_default ??
    false
  );
}
