"use client";

import { ToolDirectory, sections, type Section } from "./tool-directory";
import Link from "next/link";
import { PluginMarketPanel } from "@/components/plugin-market-panel";
import { useState } from "react";
import type { Project } from "@/lib/types";

type Preflight = { version:string; catalog_revision: string; permissions: string[]; dependencies: string[]; domains: string[]; missing_tool_keys: string[]; can_enable: boolean; can_install: boolean; notice: string };
type Plugin = { plugin_key: string; version: string; name: string; description: string; skills: string[];
  permissions: string[]; examples: string[]; artifact_types: string[]; scripts: string[]; installed_scripts?: string[]; tool_keys: string[];
  source: string; review_status: string; compatibility: string; is_installed: boolean;
  installed_version: string | null; installed_release_id: string | null; is_project_enabled: boolean; update_available: boolean; preflight: Preflight; publication_kind?: string };
export type PluginCenterData = { plugins: Plugin[]; sandbox: { available: boolean; reason: string | null; backend?: string; python_available?: boolean; runtimes?: string[] } };
export type ScriptJob = { id: string; project_id: string; code?: string | null; status: string; error: string | null;
  session_id?: string | null; task_session?: boolean; runtime_name?: string;
  script_arguments?: string[];
  files: { id: string; name: string; bytes: number }[]; limits: Record<string, string | number>;
  runtime: { available: boolean; reason: string | null }; notice: string;
  result: { stdout?: string; kernel_state?: string; artifacts: { name: string; bytes?: number; download_url: string }[] } | null };
type WorkspaceChanges = { version: number; status: string; changes: { path: string; operation: string; committable: boolean; diff?: string;
  bytes: number; before_sha256?: string; after_sha256?: string }[] };

async function api<T>(path: string, method = "GET", body?: unknown): Promise<T> {
  const form = body instanceof FormData;
  const response = await fetch(`/api/backend${path}`, { method,
    headers: form ? undefined : { "Content-Type": "application/json" },
    body: form ? body : body === undefined ? undefined : JSON.stringify(body) });
  if (!response.ok) {
    const result = await response.json().catch(() => ({}));
    throw new Error(typeof result.detail === "string" ? result.detail : `请求失败：${response.status}`);
  }
  return response.json() as Promise<T>;
}

const BUTTON = "rounded-xl border border-[var(--hairline)] px-3 py-2 text-sm disabled:cursor-not-allowed disabled:opacity-40 hover:bg-[var(--soft-bg)]";

export function PluginCenter({ initialData, projects, initialJob = null, initialSession }: { initialData: PluginCenterData | null; projects: Project[]; initialJob?: ScriptJob | null; initialSession?: string }) {
  const [section, select] = useState<Section>("plugins");
  const [filter, search] = useState("");
  const [version, refresh] = useState(0);
  const query = filter.trim().toLowerCase();
  const [data, setData] = useState(initialData);
  const [projectId, setProjectId] = useState(initialJob?.project_id ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(initialData ? null : "插件目录加载失败，请刷新。");
  const [notice, setNotice] = useState("");
  const [preview, setPreview] = useState<{ plugin: Plugin; check: Preflight } | null>(null);
  const [files, setFiles] = useState<{ id: string; file_name: string; parsed_text: string | null }[]>([]);
  const [selectedFiles, setSelectedFiles] = useState<string[]>([]);
  const [job, setJob] = useState<ScriptJob | null>(initialJob);
  const [sessionId, setSessionId] = useState(initialJob?.session_id ?? initialSession ?? "");
  const [taskSession, setTaskSession] = useState(false);
  const [runtime, setRuntime] = useState("office");
  const [kernelMode, setKernelMode] = useState("");
  const [changes, setChanges] = useState<WorkspaceChanges | null>(null);
  const [code, setCode] = useState('from pathlib import Path\nimport json, statistics\nmean = statistics.mean([12, 8, 20, 16])\nprint("平均值：", mean)\nPath("/work/out/result.json").write_text(json.dumps({"mean": mean}))');
  const [selectedScript, setSelectedScript] = useState("");
  const [scriptArguments, setScriptArguments] = useState("");
  const [saveIndex, setSaveIndex] = useState<number | null>(null);
  const [submission, setSubmission] = useState({ name: "", kind: "skill", source_url: "" });

  async function act(action: () => Promise<void>) {
    if (busy) return;
    setBusy(true); setError(null); setNotice("");
    try { await action(); } catch (e) { setError(e instanceof Error ? e.message : "操作失败"); }
    finally { setBusy(false); }
  }
  async function reload(id = projectId) {
    const result = await api<PluginCenterData>(`/plugins${id ? `?project_id=${encodeURIComponent(id)}` : ""}`);
    setData(result);
    refresh(v => v + 1);
    setPreview(null);
    setSelectedScript("");
    setScriptArguments("");
  }
  async function changeProject(id: string) {
    setData(null);
    setNotice("");
    setProjectId(id); setFiles([]); setSelectedFiles([]); setJob(null); setPreview(null); setSelectedScript(""); setSaveIndex(null);
    setSessionId(""); setChanges(null); setKernelMode(""); setScriptArguments("");
    await reload(id);
    if (id) setFiles(await api(`/projects/${id}/files`));
  }
  const scripts =
    data?.plugins
      .filter(
        (plugin) =>
          plugin.is_project_enabled && plugin.review_status === "approved",
      )
      .flatMap((plugin) =>
        (plugin.installed_scripts ?? []).map((path) => ({
          path,
          skill: plugin.plugin_key,
          name: plugin.name + " v" + plugin.installed_version,
        })),
      ) ?? [];
  const visible = data?.plugins.filter(
    (plugin) =>
      (section !== "scripts" ||
        plugin.scripts.length ||
        plugin.installed_scripts?.length) &&
      [
        plugin.name,
        plugin.plugin_key,
        plugin.description,
        ...plugin.scripts,
        ...(plugin.installed_scripts ?? []),
        ...plugin.tool_keys,
      ]
        .join(" ")
        .toLowerCase()
        .includes(query),
  );
  const script = scripts[Number(selectedScript) - 1];

  return (
    <main className="min-h-screen bg-[var(--page-bg)] px-4 py-8 text-[var(--ink-strong)] sm:px-8">
      <div className="mx-auto max-w-6xl space-y-6 [overflow-wrap:anywhere]">
        <header className="flex flex-wrap items-center justify-between gap-4">
          <div>
            <h1 className="text-2xl font-semibold">插件中心</h1>
            <p className="mt-2 text-sm text-[var(--ink-muted)]">
              选择工作区，查看可用工具和版本。安装、启用与文件写入分别授权。
            </p>
          </div>
          <nav className="flex flex-wrap gap-3 text-sm">
            <Link href="/chat">对话</Link>
            <Link href="/tasks">任务中心</Link>
            <Link href="/settings?tab=tools">工具设置</Link>
          </nav>
        </header>
        <div className="flex flex-wrap items-center gap-3 rounded-2xl border border-[var(--hairline)] p-4">
          <label htmlFor="plugin-project">当前工作区</label>
          <select
            id="plugin-project"
            value={projectId}
            disabled={busy}
            className="max-w-full rounded-lg border p-2 text-sm"
            onChange={(e) => void act(() => changeProject(e.target.value))}
          >
            <option value="">账号范围 / 无项目</option>
            {projects.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
          <button
            className={BUTTON}
            disabled={busy}
            onClick={() => void act(() => reload())}
          >
            刷新状态
          </button>
        </div>
        {error ? (
          <p
            role="alert"
            className="rounded-xl border border-red-200 bg-red-50 p-3 text-sm text-red-800"
          >
            {error}
          </p>
        ) : null}
        {notice ? (
          <p
            role="status"
            className="rounded-xl bg-[var(--soft-bg)] p-3 text-sm"
          >
            {notice}
          </p>
        ) : null}
        <div className="flex flex-wrap items-center gap-2">
          {Object.entries(sections).map(([key, label]) => (
            <button
              key={key}
              disabled={busy}
              aria-pressed={section === key}
              className={
                BUTTON +
                " aria-pressed:bg-[var(--accent-strong)] aria-pressed:text-white"
              }
              onClick={() => {
                select(key as Section);
                setPreview(null);
                search("");
                setNotice("");
                setError(null);
              }}
            >
              {label}
            </button>
          ))}
          <input
            type="search"
            aria-label="搜索当前分类"
            value={filter}
            onChange={(e) => search(e.target.value)}
            placeholder="搜索名称或标识"
            className="min-w-0 rounded-xl border border-[var(--hairline)] p-2 text-sm sm:ml-auto"
          />
        </div>
        {section === "plugins" || section === "scripts" ? (
          <section className="grid grid-cols-1 gap-4 md:grid-cols-2">
            {!visible?.length && <p>当前分类暂无匹配的发行版本。</p>}
            {visible?.map((plugin) => (
              <article
                key={plugin.plugin_key}
                className="min-w-0 rounded-2xl border border-[var(--hairline)] p-5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h2 className="font-semibold">{plugin.name}</h2>
                  <span className="text-xs">
                    {plugin.review_status === "revoked"
                      ? "已撤回"
                      : plugin.publication_kind === "private_ready"
                        ? "私有"
                        : "已审核"}{" "}
                    · v{plugin.version}
                  </span>
                </div>
                <p className="mt-3 text-sm leading-6">{plugin.description}</p>
                <p className="mt-2 text-xs text-[var(--ink-muted)]">
                  {plugin.source} · {plugin.compatibility}
                </p>
                {!!plugin.artifact_types.length && (
                  <p className="mt-2 text-xs">
                    产物 · {plugin.artifact_types.join(" / ")}
                  </p>
                )}
                {!!plugin.scripts.length && (
                  <p className="mt-2 text-xs">
                    发行脚本 · {plugin.scripts.join("、")}
                  </p>
                )}
                {plugin.installed_release_id && (
                  <p className="mt-2 text-xs">
                    安装发行 · {plugin.installed_release_id}
                  </p>
                )}
                {!!plugin.installed_scripts?.length && (
                  <p className="mt-2 text-xs">
                    已安装脚本 · {plugin.installed_scripts.join("、")}
                  </p>
                )}
                <details className="mt-3 text-sm">
                  <summary className="cursor-pointer">
                    能力、权限与使用示例
                  </summary>
                  <div className="mt-2 space-y-2 break-words text-xs leading-5">
                    <p>Skill：{plugin.skills.join("、")}</p>
                    <p>工具：{plugin.tool_keys.join("、")}</p>
                    <p>声明权限：{plugin.permissions.join("、")}</p>
                    {plugin.examples.map((e) => (
                      <p key={e}>示例：{e}</p>
                    ))}
                  </div>
                </details>
                {plugin.preflight.missing_tool_keys.length ? (
                  <p className="mt-3 text-xs text-amber-800">
                    待配置：{plugin.preflight.missing_tool_keys.join("、")}
                  </p>
                ) : null}
                <p className="mt-3 text-xs">
                  {plugin.is_installed
                    ? `已安装 ${plugin.installed_version}；${plugin.is_project_enabled ? "当前工作区已启用" : "当前工作区未启用"}`
                    : "未安装"}
                </p>
                <div className="mt-3 flex flex-wrap gap-2">
                  <button
                    className={BUTTON}
                    disabled={
                      busy ||
                      plugin.is_installed ||
                      plugin.review_status === "revoked"
                    }
                    onClick={() =>
                      void act(async () =>
                        setPreview({
                          plugin,
                          check: await api(
                            `/plugins/${plugin.plugin_key}/preflight${projectId ? `?project_id=${projectId}` : ""}`,
                          ),
                        }),
                      )
                    }
                  >
                    安装预检
                  </button>
                  {plugin.is_installed ? (
                    <>
                      <button
                        className={BUTTON}
                        disabled={
                          busy ||
                          !projectId ||
                          (!plugin.is_project_enabled &&
                            !plugin.preflight.can_enable)
                        }
                        onClick={() =>
                          void act(async () => {
                            await api(
                              `/plugins/${plugin.plugin_key}/project`,
                              "PUT",
                              {
                                project_id: projectId,
                                enabled: !plugin.is_project_enabled,
                                expected_release_id:
                                  plugin.installed_release_id,
                              },
                            );
                            await reload();
                            setNotice(
                              "项目启用已更新。可在对话中选择 Skill，写入文件需额外授权。",
                            );
                          })
                        }
                      >
                        {plugin.is_project_enabled ? "停用项目" : "在项目启用"}
                      </button>
                      <button
                        className={BUTTON}
                        disabled={
                          busy ||
                          !plugin.update_available ||
                          plugin.review_status === "revoked"
                        }
                        onClick={() =>
                          void act(async () =>
                            setPreview({
                              plugin,
                              check: await api(
                                `/plugins/${plugin.plugin_key}/preflight${projectId ? `?project_id=${encodeURIComponent(projectId)}` : ""}`,
                              ),
                            }),
                          )
                        }
                      >
                        升级预检
                      </button>
                      <button
                        className={BUTTON}
                        disabled={busy}
                        onClick={() =>
                          void act(async () => {
                            await api(
                              `/plugins/${plugin.plugin_key}/rollback`,
                              "POST",
                            );
                            await reload();
                            setNotice("已回滚，需重新审核并启用项目。");
                          })
                        }
                      >
                        回滚
                      </button>
                      <button
                        className={BUTTON}
                        disabled={busy}
                        onClick={() =>
                          void act(async () => {
                            await api(
                              `/plugins/${plugin.plugin_key}`,
                              "DELETE",
                            );
                            await reload();
                          })
                        }
                      >
                        卸载
                      </button>
                    </>
                  ) : null}
                </div>
              </article>
            ))}
          </section>
        ) : (
          <ToolDirectory
            key={projectId + ":" + version}
            section={section}
            project={projectId}
            filter={query}
            act={act}
            busy={busy}
            reload={reload}
          />
        )}
        {preview ? (
          <section
            ref={(node) => {
              node?.scrollIntoView({ block: "nearest" });
            }}
            aria-label="安装预检"
            className="rounded-2xl border-2 border-[var(--accent-strong)] p-5"
          >
            <h2 className="font-semibold">
              {preview.plugin.is_installed ? "确认升级" : "确认安装"} ·{" "}
              {preview.plugin.name} v{preview.check.version}
            </h2>
            <p className="mt-2 text-sm">
              权限：{preview.check.permissions.join("、")}
            </p>
            <p className="mt-2 text-sm">
              依赖：{preview.check.dependencies.join("、") || "无动态依赖"}
              ；联网域名：{preview.check.domains.join("、") || "脚本不联网"}
            </p>
            {!!preview.check.missing_tool_keys.length && (
              <p className="mt-2 text-sm" role="alert">
                待配置 · {preview.check.missing_tool_keys.join("、")}
              </p>
            )}
            <p className="mt-2 text-sm">{preview.check.notice}</p>
            <div className="mt-3 flex gap-3">
              <button
                className={BUTTON}
                disabled={busy || !preview.check.can_install}
                onClick={() =>
                  void act(async () => {
                    await api(
                      `/plugins/${preview.plugin.plugin_key}/${preview.plugin.is_installed ? "upgrade" : "install"}`,
                      "POST",
                      { expected_revision: preview.check.catalog_revision },
                    );
                    setPreview(null);
                    await reload();
                    setNotice(
                      "已安装审核版本，请单独启用工作区并在会话选择 Skill。",
                    );
                  })
                }
              >
                确认安装审核版本
              </button>
              <button className={BUTTON} onClick={() => setPreview(null)}>
                取消
              </button>
            </div>
          </section>
        ) : null}
        <details
          key={section}
          open={section === "scripts" || Boolean(initialJob || initialSession)}
          className="rounded-2xl border border-[var(--hairline)] p-5"
        >
          <summary className="cursor-pointer font-semibold">
            OpenSandbox · 隔离工作区
          </summary>
        <p className="mt-2 text-sm">{data?.sandbox.available ? "隔离执行 Worker 就绪" : data?.sandbox.reason || "运行环境状态未知"}</p>
        {scripts.length ? <label className="mt-3 block text-sm">代码来源
          <select value={selectedScript} disabled={busy} onChange={(event) => { setSelectedScript(event.target.value); setJob(null); }} className="max-w-full rounded-lg border p-2">
            <option value="">编写 Python 代码</option>
            {scripts.map((entry, index) => <option key={`${entry.skill}/${entry.path}`} value={index + 1}>{entry.name} / {entry.path}</option>)}
          </select></label> : null}
        {!script ? <label className="mt-3 block text-sm">本次 Python 代码<textarea aria-label="本次 Python 代码" value={code} disabled={busy} maxLength={65536} onChange={(event) => { setCode(event.target.value); setJob(null); }} className="mt-2 min-h-48 w-full rounded-lg border p-3 font-mono text-xs" /></label> : null}
        {script ? <label className="mt-3 block text-sm">脚本参数（每行一个）<textarea value={scriptArguments} disabled={busy}
          onChange={(event) => { setScriptArguments(event.target.value); setJob(null); }} className="mt-2 w-full rounded-lg border p-2 font-mono text-xs" /></label> : null}
        <p className="mt-2 text-xs">从 /work/in 读取编号后的授权原件副本，将 PDF、PPTX、XLSX、PNG 或文本产物写到 /work/out。</p>
        {sessionId ? <p className="mt-2 text-sm">任务工作区已授权。后续步骤在 /work/workspace 继续编辑文件。</p> :
          <label className="mt-2 flex items-center gap-2 text-sm"><input type="checkbox" checked={taskSession} disabled={busy}
            onChange={(event) => { setTaskSession(event.target.checked); setJob(null); }} />授权本次任务的后续隔离步骤</label>}
        {!sessionId && !script && (data?.sandbox.runtimes?.length ?? 0) > 1 ? <label className="mt-2 block text-sm">运行环境
          <select value={runtime} disabled={busy} onChange={(event) => { setRuntime(event.target.value); setJob(null); }} className="max-w-full rounded-lg border p-2">
            {data?.sandbox.runtimes?.map((name) => <option value={name} key={name}>{name}</option>)}
          </select></label> : null}
        {sessionId && !script ? <label className="mt-2 block text-sm">Python 执行模式
          <select value={kernelMode} disabled={busy} onChange={(event) => setKernelMode(event.target.value)} className="max-w-full rounded-lg border p-2">
            <option value="">独立进程</option><option value="execute">继续 Python Kernel</option><option value="restart">重启 Python Kernel</option>
          </select></label> : null}
        <div className="mt-3 max-h-48 space-y-2 overflow-auto">{files.map((file) => <label key={file.id} className="flex items-center gap-2 text-sm">
          <input type="checkbox" checked={selectedFiles.includes(file.id)} disabled={busy || !!sessionId} onChange={(event) => {
            setJob(null);
            setSelectedFiles((old) => event.target.checked ? [...old, file.id] : old.filter((id) => id !== file.id));
          }} />{file.file_name}
        </label>)}</div>
        <button className={`${BUTTON} mt-3`} disabled={busy || !projectId || (!script && !code.trim()) || !data?.sandbox.available} onClick={() => void act(async () => {
          setSaveIndex(null); setChanges(null);
          setJob(await api("/plugins/sandbox/python/preview", "POST", { project_id: projectId,
            ...(sessionId ? { session_id: sessionId } : { file_ids: selectedFiles, task_session: taskSession, ...(!script ? { runtime } : {}) }),
            ...(script ? { skill_key: script.skill, script_path: script.path, script_arguments: scriptArguments.split("\n").filter(Boolean) } : {
              code: kernelMode === "restart" ? "pass" : code, ...(sessionId && kernelMode ? { kernel_mode: kernelMode } : {})
            }) }));
        })}>{sessionId ? "执行下一步" : "预览本次执行授权"}</button>
        {job ? <div className="mt-4 space-y-2 rounded-xl bg-[var(--soft-bg)] p-4 text-sm">
          <p>任务状态：{job.status}</p><p>授权副本：{job.files.map((file) => file.name).join("、") || "无"}</p>
          {job.code ? <details open><summary>待执行代码</summary><pre className="max-h-72 overflow-auto whitespace-pre-wrap text-xs">{job.code}</pre></details> : null}
          {job.script_arguments?.length ? <p className="break-all text-xs">参数 {JSON.stringify(job.script_arguments)}</p> : null}
          {job.result?.stdout ? <pre className="max-h-48 overflow-auto whitespace-pre-wrap text-xs">{job.result.stdout}</pre> : null}
          {job.result?.kernel_state ? <p className="text-xs">Python Kernel · {({ new: "新建", reused: "继续运行", restarted: "已重启" })[job.result.kernel_state]}</p> : null}
          <p className="text-xs">{job.notice}</p>{job.error ? <p role="alert">{job.error}</p> : null}
          <div className="flex flex-wrap gap-2">
            <button className={BUTTON} disabled={busy || !job.runtime.available || job.status !== "awaiting_approval"} onClick={() => void act(async () => {
              const confirmed = await api<ScriptJob>(`/plugins/sandbox/${job.id}/confirm`, "POST", { approved: true });
              setJob(confirmed); if (confirmed.session_id) setSessionId(confirmed.session_id);
            })}>{job.task_session ? "批准任务范围与本次执行" : "批准本次隔离执行"}</button>
            <button className={BUTTON} disabled={busy} onClick={() => void act(async () => setJob(await api(`/plugins/sandbox/jobs/${job.id}`)))}>刷新任务</button>
            <button className={BUTTON} disabled={busy || ["succeeded", "failed", "cancelled"].includes(job.status)} onClick={() => void act(async () => setJob(await api(`/plugins/sandbox/${job.id}/cancel`, "POST")))}>取消任务</button>
          </div>
          {job.result?.artifacts.map((artifact, index) => <div key={artifact.name} className="flex flex-wrap items-center gap-3">
            <a href={artifact.download_url} className="underline" download>下载 {artifact.name}</a>
            {index === saveIndex ? <>
              <button className={BUTTON} disabled={busy} onClick={() => void act(async () => {
                await api(`/plugins/sandbox/jobs/${job.id}/artifacts/${index}/save`, "POST");
                setSaveIndex(null); setNotice(`已保存 ${artifact.name} 到当前工作区。`);
              })}>确认保存</button>
              <button className={BUTTON} disabled={busy} onClick={() => setSaveIndex(null)}>取消保存</button>
            </> : <button className={BUTTON} disabled={busy} onClick={() => setSaveIndex(index)}>保存到工作区</button>}
          </div>)}
        </div> : null}
        {sessionId ? <div className="mt-4 space-y-2">
          <button className={BUTTON} disabled={busy} onClick={() => void act(async () => {
            setChanges(await api(`/plugins/sandbox/sessions/${encodeURIComponent(sessionId)}/changes`));
          })}>预览工作区变更</button>{" "}
          <button className={BUTTON} disabled={busy} onClick={() => void act(async () => {
            await api(`/plugins/sandbox/sessions/${encodeURIComponent(sessionId)}`, "DELETE");
            setSessionId(""); setChanges(null); setNotice("已撤销任务授权并删除工作副本。");
          })}>撤销沙箱授权</button>
          {changes ? <div className="space-y-2 text-sm">
            {changes.changes.map((change) => <details key={change.path} className="rounded-lg border p-2">
              <summary>{({ create: "新增", modify: "修改", delete: "删除" })[change.operation] ?? change.operation} {change.path}{change.committable ? "" : " · 仅保留在沙箱"}</summary>
              {change.diff ? <pre className="mt-1 max-h-72 overflow-auto whitespace-pre-wrap text-xs">{change.diff}</pre> :
                <dl className="mt-1 break-all text-xs">
                  {change.before_sha256 ? <><dt>原文件 SHA-256</dt><dd className="font-mono">{change.before_sha256}</dd></> : null}
                  {change.after_sha256 ? <><dt>新文件 SHA-256 · {change.bytes} 字节</dt><dd className="font-mono">{change.after_sha256}</dd></> : null}
                </dl>}
            </details>)}
            {changes.status === "committed" ? <p>变更已提交。</p> : !changes.changes.length ? <p>当前没有文件变更。</p> :
              <button className={BUTTON} disabled={busy || changes.changes.some((change) => !change.committable)} onClick={() => void act(async () => {
                setChanges(await api(`/plugins/sandbox/sessions/${encodeURIComponent(sessionId)}/commit`, "POST", { approved: true, version: changes.version }));
              })}>确认提交以上变更</button>}
          </div> : null}
        </div> : null}
      </details>
      <PluginMarketPanel api={api} busy={busy} buttonClass={BUTTON} act={act} reloadCatalog={reload} />
      <form className="rounded-2xl border border-[var(--hairline)] p-5" onSubmit={(e) => { e.preventDefault(); void act(async () => { const result = await api<{ notice: string }>("/plugins/submissions", "POST", submission); setNotice(result.notice); }); }}>
        <h2 className="font-semibold">外部来源待审核</h2><p className="mt-2 text-sm">登记供人工审核的 Skill、MCP 或脚本链接。声明式插件的正式发行在上方提交。</p>
        <div className="mt-3 flex flex-wrap gap-2"><input aria-label="来源名称" required maxLength={128} className="min-w-0 max-w-full rounded-lg border p-2 text-sm" placeholder="名称" value={submission.name} onChange={(e) => setSubmission({ ...submission, name: e.target.value })} />
          <select aria-label="来源类型" className="rounded-lg border p-2 text-sm" value={submission.kind} onChange={(e) => setSubmission({ ...submission, kind: e.target.value })}><option value="skill">Skill</option><option value="mcp">MCP</option><option value="script">脚本</option></select>
          <input aria-label="HTTPS 来源" type="url" required className="min-w-0 flex-1 rounded-lg border p-2 text-sm" placeholder="https://..." value={submission.source_url} onChange={(e) => setSubmission({ ...submission, source_url: e.target.value })} />
          <button className={BUTTON} disabled={busy}>登记待审核来源</button></div>
      </form>
    </div>
  </main>);
}
