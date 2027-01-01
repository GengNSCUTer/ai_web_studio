"use client";

import Link from "next/link";
import { taskLink } from "@/lib/workspace";
import { useEffect, useState } from "react";
import { request, time } from "@/lib/assistant";
import { useFeedback } from "./feedback";
import { FollowupSuggestion } from "./followup-suggestion";

const fields = { scope: "适用范围", steps: "操作步骤", exception: "例外" };
type Field = keyof typeof fields;
type Source = { run_id: string; version: number };
type Correction = Source & {
  criteria: string;
  task_id: string;
  task_title: string;
  created_at: string;
};
type Selection = Record<Field, string> & { user_condition?: string };
type Draft = {
  options: Record<Field, { key: string; text: string }[]>;
  selection: Selection;
  basis: string;
};
type Method = Draft & {
  release_id: string;
  version: string;
  title: string;
  sources: Source[];
  in_use: { task_id: string; title: string }[];
  rollback_version: string | null;
  available: boolean;
};
type Recommendation =
  | { kind: "repeat" | "related"; sources: Source[] }
  | { kind: "reuse"; release_id: string };
type Methods = {
  recommendation?: Recommendation | null;
  version: number;
  method_release_id: string | null;
  corrections: Correction[];
  methods: Method[];
};
const changes = "旧建议将退出待看，待查问题会清空，在途检查不会发布新建议。";
const sharing = "启用后，这段文字将作为你的补充条件随计划目标发给模型。";

function MethodText({
  draft,
  version,
  edit,
}: {
  draft: Draft;
  version?: string;
  edit?: (s: Selection) => void;
}) {
  const custom = draft.selection.scope === "custom";
  return (
    <div className="grid min-w-0 gap-2">
      {(Object.keys(fields) as Field[]).map((field) => {
        const key = draft.selection[field];
        const values = draft.options[field];
        return edit ? (
          <label key={field} className="min-w-0">
            {fields[field]}
            <select
              name={field}
              value={key}
              onChange={(e) => {
                const next = { ...draft.selection, [field]: e.target.value };
                if (next.scope !== "custom") delete next.user_condition;
                edit(next);
              }}
            >
              {values.map((item) => (
                <option key={item.key} value={item.key}>
                  {item.text}
                </option>
              ))}
            </select>
            <span className="mt-1 block text-xs sm:hidden">
              {values.find((item) => item.key === key)?.text}
            </span>
          </label>
        ) : (
          <p key={field} className={field === "scope" ? "font-semibold" : undefined}>
            {fields[field]} · {values.find((item) => item.key === key)?.text}
            {field === "scope" && <span className="tag ml-2">版本 {version}</span>}
          </p>
        );
      })}
      {custom && (
        <div className="grid min-w-0 gap-1 rounded-lg border p-3">
          {edit ? (
            <label className="grid min-w-0 gap-1">
              共同条件
              <input
                className="w-full min-w-0"
                placeholder="用一句话概括所选纠正的共同要求"
                maxLength={160}
                value={draft.selection.user_condition ?? ""}
                onChange={(e) => edit({ ...draft.selection, user_condition: e.target.value })}
              />
              <small>限一行，最多 160 字。请勿填写凭据、链接或个人信息。</small>
            </label>
          ) : (
            <p className="break-words">{draft.selection.user_condition}</p>
          )}
          <strong className="text-sm">{sharing}</strong>
        </div>
      )}
      <small>依据 · {custom ? "请核对所选纠正与共同条件，当前任务明确的例外优先。" : draft.basis}</small>
    </div>
  );
}

function sourceLabel(item: Correction) {
  return item.task_title + " · " + time(item.created_at) + " · 修订 " + item.version;
}

type Props = {
  project: string;
  url: string;
  version: number;
  open: boolean;
  onOpen: (open: boolean) => void;
  active: boolean;
  enabled: boolean;
  release: string | null;
  busy: boolean;
  lock: (busy: boolean) => void;
  refresh: (result?: { version?: number; error?: string }) => void;
};

export function FollowupMethods({
  project,
  url,
  version,
  open,
  onOpen,
  active,
  enabled,
  release,
  busy,
  lock,
  refresh,
}: Props) {
  const [data, show] = useState<Methods>();
  const [error, fail] = useState("");
  const [sources, select] = useState<Source[]>([]);
  const [draft, edit] = useState<Draft>();
  const [original, restore] = useState<Draft>();
  const [editing, setEditing] = useState<Method>();
  const notify = useFeedback();
  useEffect(() => {
    if (!enabled) return;
    let stale = false;
    void request<Methods>(url)
      .then((next) => {
        if (!stale) show(next);
      })
      .catch((e) => {
        if (!stale) fail(e.message);
      });
    return () => {
      stale = true;
    };
  }, [enabled, url, version]);

  function start(input?: Draft, method?: Method) {
    setEditing(method);
    restore(input);
    edit(input);
  }

  async function act(action: string, body: object, message?: string, condition?: string) {
    if (busy) return;
    lock(true);
    fail("");
    const payload = { action, expected_version: version, ...body };
    try {
      if (action === "preview") {
        const preview = await request<Draft>(url, payload);
        if (condition !== undefined) {
          preview.selection = { ...preview.selection, scope: "custom", user_condition: condition };
        }
        start(preview);
        return;
      }
      const next = await request<Methods>(url, payload);
      show(next);
      start();
      select([]);
      refresh({ version: next.version });
      if (message) notify(message);
    } catch (e) {
      refresh({ error: e instanceof Error ? e.message : "方法状态已变化，请刷新记录。" });
    } finally {
      lock(false);
    }
  }

  function change(action: "rollback" | "revoke" | "update", method: Method) {
    const intent =
      action === "rollback"
        ? "回退到版本 " + method.rollback_version
        : action === "update"
          ? "保存新版本"
          : "撤回全部版本";
    const plans = method.in_use.map((t) => "· " + t.title).join("\n");
    const effect = plans
      ? "以下计划将解除方法选择，恢复常规跟进，计划不会停止。\n" + plans + "\n" + changes
      : "目前没有计划使用该版本。";
    if (
      !confirm(
        "「" +
          method.title +
          "」当前为版本 " +
          method.version +
          "，确定" +
          intent +
          "？\n" +
          effect,
      )
    )
      return;
    void act(
      action,
      {
        release_id: method.release_id,
        affected_task_ids: method.in_use.map((t) => t.task_id),
        ...(action === "update" && { selection: draft?.selection }),
      },
      action === "revoke" ? "方法已撤回。" : "版本已变更，请重新选择在哪个计划使用。",
    );
  }

  const disable = (
    <button
      onClick={() => {
        if (confirm("停用当前计划的方法并恢复常规跟进？其他计划不受影响。" + changes))
          void act("disable", { release_id: release }, "已恢复常规跟进。");
      }}
    >
      停用此方法
    </button>
  );
  if (error) return <p role="alert">{error} 请刷新记录后核对。</p>;
  if (!enabled)
    return (
      <div className="tools" inert={busy}>
        <p>个人方法已关闭。请停用原方法，或联系管理员恢复后再检查。</p>
        {disable}
      </div>
    );
  if (!data) return null;
  if (data.version !== version || data.method_release_id !== release)
    return <small>方法或跟进状态已变化，请刷新记录。</small>;
  const current = data.methods.find((m) => m.release_id === release);
  const condition = current?.available && current.selection.scope === "custom"
    ? current.selection.user_condition
    : null;
  const canLearn = active && new Set(data.corrections.map((c) => c.run_id)).size >= 2;
  const selected = sources.flatMap((s) =>
    data.corrections.filter((c) => c.run_id === s.run_id && c.version === s.version),
  );
  const tip = canLearn && !release ? data.recommendation : null;
  const reuse = tip?.kind === "reuse" ? tip.release_id : null;
  const suggestions = tip && tip.kind !== "reuse" ? tip.sources : [];
  const evidence = suggestions.flatMap((s) =>
    data.corrections.filter((c) => c.run_id === s.run_id && c.version === s.version),
  );
  const repeated = tip?.kind === "repeat";
  const history = data.corrections.length > 0 && (
    <details>
      <summary>查看可复用的纠正与权限（{data.corrections.length}）</summary>
      <small>打开原检查可限制学习权限。查看记录不会自动选中纠正。</small>
      <div className="grid max-h-64 gap-2 overflow-y-auto">
        {data.corrections.map((item) => (
          <Link
            key={item.run_id}
            className="entry break-words"
            href={taskLink("schedules", project, { schedule: item.task_id, run: item.run_id })}
          >
            {sourceLabel(item)} · {item.criteria} → 查看原检查
          </Link>
        ))}
      </div>
    </details>
  );
  if (!canLearn && !data.methods.length && !release) return history;
  return (
    <section aria-label="个人方法" inert={busy}>
      {release && !current?.available && (
        <div className="tools">
          <p>所选方法的来源已失效或暂不可用。请先停用此方法再检查。可从最新的有效纠正重新提炼。</p>
          {disable}
        </div>
      )}
      <details
        open={open}
        onToggle={(event) => {
          if (event.target === event.currentTarget) onOpen(event.currentTarget.open);
        }}
      >
        <summary>
          个人方法 ·{" "}
          {current?.available
            ? "已选用「" + current.title + "」版本 " + current.version
            : release
              ? "需核对"
              : "未使用"}
          {tip && !draft && (
            <span className="tag ml-2">
              {reuse ? "已有相同条件" : repeated ? "发现重复条件" : "有相关纠正"}
            </span>
          )}
        </summary>
        <div className="grid min-w-0 gap-3 text-[var(--ink-strong)]">
          <small>仅在本工作区使用，当前提醒条件优先。方法不会增加联网、工具或写入权限。</small>
          {draft && active ? (
            <div className="grid min-w-0 gap-3 rounded-xl bg-[var(--soft-bg)] p-4">
              <strong>
                {editing
                  ? "编辑「" + editing.title + "」版本 " + editing.version
                  : "候选方法 · 尚未保存"}
              </strong>
              {open && !editing && !busy && selected.length >= 2 && selected.length === sources.length && (
                <FollowupSuggestion
                  key={draft.selection.scope}
                  url={url}
                  version={version}
                  selected={selected}
                  input={draft.selection.user_condition}
                  adopt={(user_condition) =>
                    edit({ ...draft, selection: { ...draft.selection, scope: "custom", user_condition } })
                  }
                  invalidate={() => {
                    show(undefined);
                    start();
                    select([]);
                    notify("方法或来源状态已变化，已放弃候选。请重新核对。");
                    refresh();
                  }}
                />
              )}
              <MethodText draft={draft} edit={(selection) => edit({ ...draft, selection })} />
              <small>保存到本工作区后，还需单独选择使用方法的计划。</small>
              <div className="tools">
                <button
                  className="primary"
                  disabled={
                    (draft.selection.scope === "custom" && !draft.selection.user_condition?.trim()) ||
                    (editing &&
                      editing.selection.user_condition === draft.selection.user_condition?.trim() &&
                      (Object.keys(fields) as Field[]).every(
                        (field) => editing.selection[field] === draft.selection[field],
                      ))
                  }
                  onClick={() =>
                    editing
                      ? change("update", editing)
                      : void act(
                          "save",
                          { sources, selection: draft.selection },
                          "方法已保存，尚未用于任何计划。",
                        )
                  }
                >
                  {editing ? "保存新版本" : "保存方法"}
                </button>
                <button onClick={() => edit(original)}>恢复原选项</button>
                <button onClick={() => start()}>{editing ? "取消编辑" : "放弃候选"}</button>
              </div>
            </div>
          ) : (
            <>
              {evidence.length >= 2 && evidence.length === suggestions.length && (
                <aside className="grid gap-2 rounded-xl bg-[var(--soft-bg)] p-4" aria-label="纠正建议">
                  <strong>
                    {repeated
                      ? `有 ${evidence.length} 次检查写下了相同条件`
                      : "本计划有两次纠正措辞相近，意思可能不同"}
                  </strong>
                  {evidence.map((item) => (
                    <div key={item.run_id} className="[overflow-wrap:anywhere]">
                      <small>{sourceLabel(item)}</small>
                      <p>{item.criteria}</p>
                    </div>
                  ))}
                  <small>
                    仅在本地核对。请排除临时安排、他人要求和相互冲突的条件。
                    {repeated ? "确认以后仍适用，再带入原文。" : "请自行归纳共同条件，或另外确认后交给模型提炼。"}
                  </small>
                  <button
                    onClick={() => {
                      if (repeated && !confirm("确认这是你以后仍适用的要求？只带入预览，不会发送或保存。")) return;
                      select(suggestions);
                      void act("preview", { sources: suggestions }, undefined, repeated ? evidence[0].criteria : "");
                    }}
                  >
                    {repeated ? "带入重复条件预览" : "一起核对这两条"}
                  </button>
                </aside>
              )}
              {data.methods.map((method) => (
                <div className="entry grid min-w-0 gap-2" key={method.release_id}>
                  {reuse === method.release_id && method.available && (
                    <strong>当前纠正与这个方法的共同条件完全相同，可核对后直接复用。</strong>
                  )}
                  {method.available ? (
                    <>
                      <MethodText draft={method} version={method.version} />
                      <details>
                        <summary>来源 · {method.sources.length} 次检查</summary>
                        {method.sources.map((s) => {
                          const c = data.corrections.find(
                            (c) => c.run_id === s.run_id && c.version === s.version,
                          );
                          return (
                            <small key={s.run_id}>
                              {c ? sourceLabel(c) + " · " + c.criteria : "该纠正已不可用"}
                            </small>
                          );
                        })}
                      </details>
                    </>
                  ) : (
                    <small>版本 {method.version} 或来源不可用。旧版纠正不会自动替换，请用有效纠正重新提炼。</small>
                  )}
                  <p>使用中的计划 · {method.in_use.map((t) => t.title).join("、") || "无"}</p>
                  <div className="tools">
                    {current === method && method.available && disable}
                    {active && method.available && (
                      <>
                        {!release && (
                          <button
                            className="primary"
                            onClick={() => {
                              if (
                                confirm(
                                  "仅在本计划使用「" +
                                    method.title +
                                    "」版本 " +
                                    method.version +
                                    "？" +
                                    (method.selection.user_condition
                                      ? "\n共同条件 · " + method.selection.user_condition + "\n" + sharing + "\n"
                                      : "") +
                                    changes,
                                )
                              )
                                void act(
                                  "enable",
                                  { release_id: method.release_id },
                                  "本计划已启用所选版本。",
                                );
                            }}
                          >
                            用于本计划
                          </button>
                        )}
                        <button onClick={() => start(method, method)}>编辑方法</button>
                        {method.rollback_version && (
                          <button onClick={() => change("rollback", method)}>
                            回退至 {method.rollback_version}
                          </button>
                        )}
                      </>
                    )}
                    <button className="danger" onClick={() => change("revoke", method)}>
                      撤回方法
                    </button>
                  </div>
                </div>
              ))}
              {canLearn && (
                <div className="grid gap-2">
                  <strong>从我的纠正中提炼方法</strong>
                  <small>
                    选择 2 至 8 次不同检查。每次只列出最新纠正，已限制为仅本计划的纠正不会列出。预览不会自动保存。
                    可选用稳定版或离线要求等快捷建议，也能亲自概括共同条件。
                  </small>
                  <div className="grid max-h-64 gap-2 overflow-y-auto">
                    {data.corrections.map((correction) => {
                      const { run_id, version } = correction;
                      const picked = sources.find((s) => s.run_id === run_id);
                      return (
                        <label key={run_id + ":" + version}>
                          <input
                            type="checkbox"
                            checked={picked?.version === version}
                            disabled={picked ? picked.version !== version : sources.length >= 8}
                            onChange={() =>
                              select(
                                picked
                                  ? sources.filter((s) => s !== picked)
                                  : [...sources, { run_id, version }],
                              )
                            }
                          />
                          {sourceLabel(correction)} · {correction.criteria}
                        </label>
                      );
                    })}
                  </div>
                  <div className="tools">
                    <button
                      disabled={sources.length < 2}
                      onClick={() => void act("preview", { sources })}
                    >
                      预览方法
                    </button>
                    <small>已选 {sources.length} 次检查</small>
                  </div>
                </div>
              )}
            </>
          )}
        </div>
      </details>
      {history}
      {!open && condition && (
        <div className="mt-1 min-w-0">
          <p className="[overflow-wrap:anywhere]">共同条件 · {condition}</p>
          <small>本次提醒条件中明确的例外优先，其他限制继续适用。</small>
        </div>
      )}
    </section>
  );
}
