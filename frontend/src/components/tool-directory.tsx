"use client";
import { useEffect, useState } from "react";
import { request } from "@/lib/assistant";
import { reviewed, source, toolEnabled } from "@/lib/catalog";
import type { ToolSettings } from "@/lib/types";
import { ResearchPolicy } from "./workspace/public-research";
export const sections = {
  plugins: "插件发行",
  builtin: "内置工具",
  mcp: "已审核 MCP",
  skills: "Skill 与说明",
  scripts: "发行脚本",
};
export type Section = keyof typeof sections;
const card =
  "min-w-0 rounded-2xl border border-[var(--hairline)] p-4 text-sm leading-6 [overflow-wrap:anywhere]";
const button =
  "rounded-xl border border-[var(--hairline)] px-3 py-1.5 text-sm disabled:opacity-50 hover:bg-[var(--soft-bg)]";
const wrap = "mt-3 flex flex-wrap gap-2";
type Props = {
  section: Section;
  project: string;
  filter: string;
  reload: () => Promise<void>;
  busy: boolean;
  act: (fn: () => Promise<void>) => Promise<void>;
};
export function ToolDirectory({
  section,
  project,
  filter,
  act,
  busy,
  reload,
}: Props) {
  const [settings, set] = useState<ToolSettings>();
  const [error, fail] = useState(false);
  useEffect(() => {
    let stale = false;
    const query = project ? "?project_id=" + encodeURIComponent(project) : "";
    void request<ToolSettings>("tools/settings" + query)
      .then((data) => {
        if (!stale) set(data);
      })
      .catch(() => {
        if (!stale) fail(true);
      });
    return () => {
      stale = true;
    };
  }, [project]);
  if (error) return <p role="alert">无法加载工具，请刷新状态。</p>;
  if (!settings) return <p>正在核对当前范围…</p>;
  const match = (...values: string[]) =>
    values.join(" ").toLowerCase().includes(filter);
  const change = (path: string, method: string, enabled?: boolean) =>
    void act(async () => {
      await request(
        path,
        enabled === undefined ? {} : { is_enabled: enabled },
        method,
      );
      await reload();
    });
  const mcpKeys = new Set(settings.mcp_tools.map((t) => t.tool_key));
  const builtin = settings.tools.filter(
    (t) =>
      !mcpKeys.has(t.tool_key) &&
      t.source_type !== "mcp" &&
      match(t.display_name, t.tool_key, t.description),
  );
  const mcp = settings.mcp_tools.filter(
    (t) => reviewed(t) && match(t.display_name, t.tool_key, t.server_key || ""),
  );
  const skills = settings.skills.filter((s) =>
    match(s.display_name, s.skill_key, s.description),
  );
  return (
    <section className="grid grid-cols-1 gap-4 md:grid-cols-2">
      {section === "builtin" && (
        <>
          <div className="md:col-span-2">
            {project ? (
              <ResearchPolicy key={project} project={project} />
            ) : (
              <p>选择工作区后可调整工具和公开研究开关。</p>
            )}
          </div>
          {builtin.map((t) => {
            const enabled = toolEnabled(settings, t.tool_key);
            return (
              <article key={t.tool_key} className={card}>
                <h3 className="font-semibold">{t.display_name}</h3>
                <p>{t.description}</p>
                <small>
                  {t.tool_key} · {t.read_only ? "只读" : "涉及操作"} ·
                  随系统更新
                </small>
                <div className={wrap}>
                  {project ? (
                    <button
                      className={button}
                      disabled={busy}
                      onClick={() =>
                        change(
                          "tools/workspaces/" +
                            encodeURIComponent(project) +
                            "/" +
                            encodeURIComponent(t.tool_key),
                          "PATCH",
                          !enabled,
                        )
                      }
                    >
                      {enabled ? "在此工作区停用" : "在此工作区启用"}
                    </button>
                  ) : (
                    <span>默认{enabled ? "开启" : "关闭"}</span>
                  )}
                  {t.credential_required && <span>需要服务凭据</span>}
                </div>
              </article>
            );
          })}
          {!builtin.length && <p>暂无匹配的内置工具。</p>}
        </>
      )}
      {section === "mcp" && (
        <>
          {mcp.map((t) => {
            const server = settings.mcp_servers.find(
              (s) => s.id === t.server_id,
            );
            return (
              <article key={t.id} className={card}>
                <h3 className="font-semibold">{t.display_name}</h3>
                <p>{t.description_override || t.description}</p>
                <small>
                  {server?.name} ·{" "}
                  {server?.project_id ? "当前工作区" : "账号范围"} · 只读
                </small>
                <details>
                  <summary className="cursor-pointer">核对审核版本</summary>
                  <p>{t.tool_key}</p>
                  <p>合同摘要 · {t.onboarding_contract_digest}</p>
                  <p>配置摘要 · {t.onboarding_config_digest}</p>
                </details>
                {!server?.is_enabled && <p>服务未启用，请检查工具设置。</p>}
                <div className={wrap}>
                  <button
                    className={button}
                    disabled={busy || (!t.is_enabled && !server?.is_enabled)}
                    onClick={() =>
                      change(
                        "tools/mcp-tools/" + encodeURIComponent(t.id),
                        "PATCH",
                        !t.is_enabled,
                      )
                    }
                  >
                    {t.is_enabled ? "停用 MCP" : "启用 MCP"}
                  </button>
                </div>
              </article>
            );
          })}
          {!mcp.length && <p>当前范围没有匹配的已审核只读 MCP。</p>}
          <p className="text-sm md:col-span-2">
            在「工具设置」配置并审核服务。可在下方提交只读 MCP
            插件，通过「插件发行」安装和管理版本。
          </p>
        </>
      )}
      {section === "skills" && (
        <>
          {skills.map((s) => {
            const path = "tools/skills/" + encodeURIComponent(s.skill_key);
            const kind = source(s);
            return (
              <article key={s.skill_key} className={card}>
                <h3 className="font-semibold">{s.display_name}</h3>
                <p>{s.description}</p>
                <small>
                  {s.source_publisher || s.source_kind} · {s.skill_key} · v
                  {s.version}
                </small>
                <p>
                  {s.is_ready
                    ? "当前可用"
                    : s.unavailable_reason || "当前不可用"}
                </p>
                <details>
                  <summary className="cursor-pointer">说明与依赖</summary>
                  {s.instructions.map((line, i) => (
                    <p key={i} className="whitespace-pre-wrap">
                      {line}
                    </p>
                  ))}
                  <p>{s.risk_declaration}</p>
                  {!!s.required_tool_keys.length && (
                    <p>依赖 · {s.required_tool_keys.join("、")}</p>
                  )}
                </details>
                {kind === "guide" ? (
                  <>
                    <p>
                      本人批准的说明 ·{" "}
                      {project ? "仅当前工作区" : "仅无项目会话"} · 不含执行权限
                    </p>
                    {s.source_run_id && (
                      <small>来源运行 · {s.source_run_id}</small>
                    )}
                    <div className={wrap}>
                      <button
                        className={button}
                        disabled={busy || !s.source_inbox_id}
                        onClick={() => {
                          if (
                            s.source_inbox_id &&
                            confirm("撤销这份批准说明？")
                          )
                            change(
                              "inbox/" +
                                encodeURIComponent(s.source_inbox_id) +
                                "/revoke",
                              "POST",
                            );
                        }}
                      >
                        撤销说明
                      </button>
                    </div>
                  </>
                ) : kind === "market" ? (
                  <p>请在「插件发行」管理版本和项目范围。</p>
                ) : (
                  <>
                    <p>
                      账号范围 ·{" "}
                      {s.is_installed
                        ? "已安装 v" + s.installed_version
                        : "未安装"}
                    </p>
                    <div className={wrap}>
                      {!s.is_installed ? (
                        <button
                          className={button}
                          disabled={busy}
                          onClick={() => change(path, "PUT", false)}
                        >
                          安装 Skill
                        </button>
                      ) : (
                        <>
                          <button
                            className={button}
                            disabled={
                              busy ||
                              (!s.is_enabled && !!s.missing_tool_keys.length)
                            }
                            onClick={() => {
                              if (
                                !s.update_available ||
                                confirm(
                                  "此操作会同步更新至当前审核版本，继续？",
                                )
                              )
                                change(path, "PUT", !s.is_enabled);
                            }}
                          >
                            {s.is_enabled ? "停用 Skill" : "启用 Skill"}
                          </button>
                          {s.update_available && (
                            <button
                              className={button}
                              disabled={busy}
                              onClick={() => change(path + "/upgrade", "POST")}
                            >
                              升级 Skill
                            </button>
                          )}
                          <button
                            className={button}
                            disabled={busy}
                            onClick={() => {
                              if (confirm("回滚至上一可用 Skill 版本？"))
                                change(path + "/rollback", "POST");
                            }}
                          >
                            回滚 Skill
                          </button>
                        </>
                      )}
                    </div>
                  </>
                )}
              </article>
            );
          })}
          {!skills.length && <p>暂无匹配的 Skill。</p>}
        </>
      )}
    </section>
  );
}
