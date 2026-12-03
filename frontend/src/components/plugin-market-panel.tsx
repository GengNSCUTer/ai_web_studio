"use client";

import { useState } from "react";

type ReviewDecision = "approve" | "reject" | "revoke";
type Publication = {
  id: string;
  name: string;
  version: string;
  status: string;
  is_author: boolean;
  description: string;
  review_reason: string | null;
  manifest: { instructions: string; output_contract: string; tool_keys: string[]; optional_tool_keys?: string[]; bundle_paths?: string[];
    source?: { repository: string; directory: string; commit: string } | null;
    skill_metadata?: { runtime: string; dependencies: string[]; review_flags: string[] } };
};
type Submissions = { can_review: boolean; submissions: Publication[] };
type Manifest = {
  slug: string;
  name: string;
  version: string;
  visibility: "private" | "public";
  kind: "skill" | "mcp";
  description: string;
  instructions: string;
  output_contract: string;
};

const INITIAL: Manifest = { slug: "", name: "", version: "1.0.0", visibility: "private", kind: "skill",
  description: "", instructions: "", output_contract: "" };
const STATUS: Record<string, string> = { private_ready: "私有可安装", pending_review: "待审核", approved: "已发布",
  rejected: "审核未通过", revoked: "已撤回" };
const FIELD = "w-full rounded-lg border p-2 text-sm";

export function PluginMarketPanel({ api, busy, buttonClass, act, reloadCatalog }: {
  api: <T>(path: string, method?: string, body?: unknown) => Promise<T>;
  busy: boolean;
  buttonClass: string;
  act: (action: () => Promise<void>) => Promise<void>;
  reloadCatalog: () => Promise<void>;
}) {
  const [draft, setDraft] = useState<Manifest>(INITIAL);
  const [tools, setTools] = useState("");
  const [data, setData] = useState<Submissions | null>(null);
  const [resources, setResources] = useState<Record<string, string>>({});
  const [reasons, setReasons] = useState<Record<string, string>>({});
  const prefix = "/plugins/market/submissions";
  const reload = async () => setData(await api<Submissions>(prefix));
  const field = <K extends keyof Manifest>(name: K, value: Manifest[K]) => setDraft((current) => ({ ...current, [name]: value }));
  const review = (id: string, decision: ReviewDecision) => void act(async () => {
    await api(`${prefix}/${id}/review`, "POST", { decision, reason: reasons[id] });
    await Promise.all([reload(), reloadCatalog()]);
  });

  return <details className="rounded-2xl border border-[var(--hairline)] p-5" onToggle={(event) => {
    if (event.currentTarget.open && !data && !busy) void act(reload);
  }}>
    <summary className="cursor-pointer font-semibold">导入私有插件或提交公开发行</summary>
    <form className="mt-4 flex flex-wrap items-end gap-3" onSubmit={(event) => {
      event.preventDefault();
      const form = event.currentTarget;
      const payload = new FormData(form);
      void act(async () => {
        const file = payload.get("bundle");
        if (!(file instanceof File) || !file.size || file.size > 2 * 1024 * 1024) throw new Error("请选择不超过 2 MiB 的 SKILL.md 或 ZIP。");
        await api("/plugins/market/skills/import", "POST", payload);
        form.reset();
        await reload();
      });
    }}>
      <label>Skill 包<input name="bundle" type="file" accept=".md,.zip" required className={FIELD} /></label>
      <label>审核版本<input name="version" defaultValue="1.0.0" maxLength={32} required className={FIELD} /></label>
      <label>发布范围<select name="visibility" className={FIELD} defaultValue="private">
        <option value="private">审核后仅自己安装</option><option value="public">审核后公开</option>
      </select></label>
      <button disabled={busy} className={buttonClass}>提交 Skill 包审核</button>
    </form>
    <form className="mt-4 flex flex-wrap items-end gap-3" onSubmit={(event) => {
      event.preventDefault();
      const form = event.currentTarget;
      const payload = Object.fromEntries(new FormData(form));
      void act(async () => {
        await api("/plugins/market/skills/github", "POST", payload); form.reset(); await reload();
      });
    }}>
      <label>GitHub 仓库<input name="repository" type="url" required maxLength={300} placeholder="https://github.com/owner/repo" className={FIELD} /></label>
      <label>Skill 目录<input name="directory" maxLength={240} placeholder="例如 skills/example" className={FIELD} /></label>
      <label>分支、标签或提交<input name="ref" maxLength={120} className={FIELD} /></label>
      <label>发行版本<input name="version" defaultValue="1.0.0" maxLength={32} required className={FIELD} /></label>
      <label>导入可见范围<select name="visibility" defaultValue="private" className={FIELD}>
        <option value="private">审核后仅自己安装</option><option value="public">审核后公开</option>
      </select></label>
      <button disabled={busy} className={buttonClass}>从 GitHub 导入并送审</button>
    </form>
    <form className="mt-4 grid gap-3 sm:grid-cols-2" onSubmit={(event) => {
      event.preventDefault();
      void act(async () => {
        const tool_keys = draft.kind === "mcp" || draft.visibility === "public" ? tools.split(/[,\s]+/).filter(Boolean) : [];
        await api(prefix, "POST", { ...draft, tool_keys });
        setDraft(INITIAL); setTools("");
        await Promise.all([reload(), reloadCatalog()]);
      });
    }}>
      <label>可见范围<select className={FIELD} value={draft.visibility} onChange={(event) => {
        const visibility = event.target.value as Manifest["visibility"];
        setDraft((current) => ({ ...current, visibility, kind: visibility === "public" ? "skill" : current.kind }));
      }}><option value="private">仅我的账户</option><option value="public">提交审核后公开</option></select></label>
      <label>类型<select className={FIELD} value={draft.kind} onChange={(event) => field("kind", event.target.value as Manifest["kind"])}>
        <option value="skill">声明式 Skill</option>{draft.visibility === "private" ? <option value="mcp">已审核的只读 MCP</option> : null}
      </select></label>
      <label>插件名称<input required maxLength={128} className={FIELD} value={draft.name} onChange={(event) => field("name", event.target.value)} /></label>
      <label>插件标识<input required pattern="[a-z][a-z0-9\-]{1,39}" placeholder="例如 feedback-report" className={FIELD} value={draft.slug} onChange={(event) => field("slug", event.target.value)} /></label>
      <label>版本<input required maxLength={32} className={FIELD} value={draft.version} onChange={(event) => field("version", event.target.value)} /></label>
      <label>说明<input required maxLength={1000} className={FIELD} value={draft.description} onChange={(event) => field("description", event.target.value)} /></label>
      <label className="sm:col-span-2">执行说明<textarea maxLength={2000} className={FIELD} value={draft.instructions} onChange={(event) => field("instructions", event.target.value)} /></label>
      {draft.kind === "skill" ? <label className="text-xs">从 Markdown 导入执行说明<input type="file" accept=".md,.txt" className={FIELD} onChange={(event) => {
        const file = event.target.files?.[0];
        if (!file) return;
        void act(async () => {
          if (file.size > 8000) throw new Error("执行说明最多 2000 字符。");
          const content = await file.text();
          if (content.length > 2000) throw new Error("执行说明最多 2000 字符。");
          field("instructions", content);
        });
      }} /></label> : null}
      <label className="sm:col-span-2">输出格式<textarea required maxLength={1200} className={FIELD} value={draft.output_contract} onChange={(event) => field("output_contract", event.target.value)} /></label>
      {draft.kind === "mcp" || draft.visibility === "public" ? <label className="sm:col-span-2">
        {draft.kind === "mcp" ? "工具设置中已审核的只读工具标识" : "可选的只读工作区工具标识"}
        <input required={draft.kind === "mcp"} className={FIELD} placeholder="以逗号分隔" value={tools} onChange={(event) => setTools(event.target.value)} />
      </label> : null}
      <div><button disabled={busy} className={buttonClass}>{draft.visibility === "public" ? "提交公开发行审核" : "导入私有插件"}</button></div>
    </form>
    <section className="mt-4 space-y-2">
      <button type="button" disabled={busy} className={buttonClass} onClick={() => void act(reload)}>刷新发行状态</button>
      {data?.submissions.map((item) => <article key={item.id} className="rounded-lg border border-[var(--hairline)] p-3 text-sm">
        <p>{item.name} · v{item.version} · {STATUS[item.status] ?? item.status}</p>
        <p className="mt-1 text-xs">{item.description}</p>
        {item.manifest.source ? <p className="mt-1 break-all text-xs">{item.manifest.source.repository} · {item.manifest.source.directory || "/"} · {item.manifest.source.commit}</p> : null}
        {item.manifest.skill_metadata ? <p className="mt-1 text-xs">
          镜像 {item.manifest.skill_metadata.runtime}
          {item.manifest.skill_metadata.dependencies.length ? ` · 依赖 ${item.manifest.skill_metadata.dependencies.join("、")}` : ""}
          {item.manifest.skill_metadata.review_flags.length ? ` · 待复核 ${item.manifest.skill_metadata.review_flags.join("、")}` : ""}
        </p> : null}
        {item.manifest.bundle_paths?.length ? <details className="mt-2"><summary>审查包内资源和脚本</summary>
          <p className="mt-2 text-xs">可选工具：{item.manifest.optional_tool_keys?.join("、") || "无"}</p>
          {item.manifest.bundle_paths.map((path) => {
            const key = `${item.id}/${path}`;
            const url = `${prefix}/${item.id}/resource?path=${encodeURIComponent(path)}`;
            return /\.(png|jpe?g|webp|pdf|docx|pptx|xlsx|parquet)$/i.test(path)
              ? <a key={path} className="block underline" href={`/api/backend${url}`} download>{path}</a>
              : <details key={path} className="mt-2" onToggle={(event) => {
                if (!event.currentTarget.open || key in resources || busy) return;
                void act(async () => {
                  const result = await api<{ content: string }>(url);
                  setResources((previous) => ({ ...previous, [key]: result.content }));
                });
              }}><summary>{path}</summary><pre className="max-h-64 overflow-auto whitespace-pre-wrap text-xs">{resources[key]}</pre></details>;
          })}
        </details> : null}
        {item.review_reason ? <p className="mt-1 text-xs">{item.review_reason}</p> : null}
        {!item.is_author && data.can_review ? <details className="mt-2 text-xs">
          <summary>待审工具与说明</summary>
          <p className="mt-1">{item.manifest.tool_keys.join("、") || "无工具权限"}</p>
          <p className="mt-1 whitespace-pre-wrap">{item.manifest.instructions}</p>
          <p className="mt-1 whitespace-pre-wrap">{item.manifest.output_contract}</p>
        </details> : null}
        {((data.can_review && !item.is_author && item.status === "pending_review") ||
            (["approved", "private_ready", "pending_review"].includes(item.status) && item.is_author) ||
            (data.can_review && item.status === "approved")) ? <div className="mt-2 flex flex-wrap gap-2">
          <input aria-label={`审核说明 ${item.name}`} maxLength={500} placeholder="说明" value={reasons[item.id] ?? ""}
            className="rounded-lg border p-2 text-sm" onChange={(event) => setReasons({ ...reasons, [item.id]: event.target.value })} />
          {data.can_review && !item.is_author && item.status === "pending_review" ? <>
            <button type="button" disabled={busy || !reasons[item.id]?.trim()} className={buttonClass} onClick={() => review(item.id, "approve")}>审核通过</button>
            <button type="button" disabled={busy || !reasons[item.id]?.trim()} className={buttonClass} onClick={() => review(item.id, "reject")}>拒绝</button>
          </> : null}
          {item.is_author || item.status === "approved" ? <button type="button" disabled={busy || !reasons[item.id]?.trim()} className={buttonClass} onClick={() => review(item.id, "revoke")}>撤回</button> : null}
        </div> : null}
      </article>)}
    </section>
  </details>;
}
