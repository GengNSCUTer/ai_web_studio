"use client";

import Link from "next/link";
import { useEffect, useState, type FormEvent } from "react";
import { request, time } from "@/lib/assistant";
import type { FollowupSpec } from "@/lib/schedules";
import { query, taskLink } from "@/lib/workspace";
import { useFeedback } from "./feedback";
import { FollowupMethods } from "./followup-methods";

const labels = {
  useful: "有用",
  handled: "已处理",
  snooze: "暂缓",
  revise: "修改条件",
  restrict: "撤回这条纠正的学习权限",
};
const results = {
  quiet: "无需提醒",
  prepare: "已备好草稿",
  notify: "建议查看",
  incomplete: "检查不完整",
  superseded: "已失效",
};
type Action = keyof typeof labels;
type Feedback = { action: Action; until?: string; criteria?: string; plan_only?: boolean };
type Check = {
  run_id: string;
  created_at: string;
  outcome: keyof typeof results;
  pending: boolean;
  handled: boolean;
  reason: string;
  actions: Action[];
  feedback: (Feedback & { created_at: string; version: number })[];
  events: {
    subject: string;
    version?: string;
    fact: string;
    condition: string;
    impact: string;
    next_step: string;
    evidence: { label: string; quote: string }[];
  }[];
  sources: {
    label: string;
    title: string;
    file_id: string | null;
    revision_id: string | null;
    url?: string | null;
  }[];
};
type Details = FollowupSpec & {
  task_id: string;
  version: number;
  enabled: boolean;
  learning_enabled: boolean;
  method_release_id: string | null;
  plan_status: string;
  pending_question: string;
  checks: Check[];
};

function Evidence({ check, project }: { check: Check; project: string }) {
  return check.events.map((event, i) => (
    <div key={i} className="grid gap-2 rounded-xl bg-[var(--soft-bg)] p-4">
      <strong>
        {event.subject} {event.version}
      </strong>
      <p>本次变化 · {event.fact}</p>
      <p>适用条件 · {event.condition}</p>
      <p>为什么相关 · {event.impact}</p>
      <p>下一步 · {event.next_step}</p>
      <details>
        <summary>查看原文</summary>
        {event.evidence.map(({ label, quote }, j) => {
          const source = check.sources.find((s) => s.label === label);
          if (source?.url?.startsWith("https://"))
            return (
              <div key={j} className="grid gap-2 py-2">
                <strong>{source.title}</strong>
                <blockquote className="whitespace-pre-wrap border-l-2 border-[var(--green)] pl-3 text-[var(--ink-strong)]">
                  {quote}
                </blockquote>
                <a
                  className="underline"
                  href={source.url}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  访问公开来源 · {source.url}
                </a>
                <small>网页可能已更新，以上为检查时的原文。</small>
              </div>
            );
          if (!source?.file_id || !source.revision_id)
            return <small key={j}>来源已不可核验。</small>;
          return (
            <div key={j} className="grid gap-2 py-2">
              <strong>{source.title}</strong>
              <blockquote className="whitespace-pre-wrap border-l-2 border-[var(--green)] pl-3 text-[var(--ink-strong)]">
                {quote}
              </blockquote>
              <small>检查时的修订 · {source.revision_id}</small>
              <div>
                <a
                  className="underline"
                  download
                  href={
                    "/api/backend/projects/" +
                    encodeURIComponent(project) +
                    "/files/" +
                    encodeURIComponent(source.file_id) +
                    "/download"
                  }
                >
                  下载当前文件
                </a>
                <small>当前文件可能已更新，以上引文保留检查时的内容。</small>
              </div>
            </div>
          );
        })}
      </details>
    </div>
  ));
}

function Actions({
  check,
  criteria,
  previous,
  send,
}: {
  check: Check;
  criteria: string;
  previous?: Feedback;
  send: (feedback: Feedback) => void;
}) {
  const [edit, choose] = useState<"snooze" | "revise">();
  const [error, fail] = useState("");
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    if (edit === "revise") {
      const next = String(form.get("criteria") || "").trim();
      const planOnly = form.has("plan_only");
      const scopeChanged = previous?.criteria === criteria && !!previous.plan_only !== planOnly;
      if (!next) return fail("请填写新的完整提醒条件。");
      if (next === criteria && !scopeChanged)
        return fail(previous?.criteria === criteria
          ? "请修改提醒条件或使用范围。"
          : "请修改完整提醒条件。只有这次检查保存的条件仍在使用时，才能单独改变范围。");
      if (previous && !confirm(
        "确定将这次检查的纠正更新为新版本？\n" +
          (planOnly ? "仅用于本计划后续检查，不用于提炼方法。" : "这条纠正可在本工作区选作提炼方法的来源。") +
          (previous.plan_only ? "" : "\n引用旧版纠正的方法将失效，需要在使用它的计划中停用。"),
      )) return;
      send({
        action: edit,
        criteria: next,
        ...(planOnly || previous?.plan_only ? { plan_only: planOnly } : {}),
      });
    } else if (edit === "snooze") {
      const until = new Date(String(form.get("until")));
      if (!(until.getTime() > Date.now())) return fail("请选择未来的时间。");
      send({ action: edit, until: until.toISOString() });
    }
  }
  if (edit)
    return (
      <form onSubmit={submit}>
        {edit === "revise" ? (
          <>
            <label>
              新的完整提醒条件
              <textarea
                name="criteria"
                required
                maxLength={1000}
                defaultValue={criteria}
                rows={3}
              />
            </label>
            <label>
              <input type="checkbox" name="plan_only" defaultChecked={previous?.plan_only} />
              仅用于本计划，不用于提炼方法
            </label>
            <small>保存后，条件会持续用于本计划后续检查，直到再次修改。旧建议退出待看区。</small>
            {previous && !previous.plan_only && (
              <small>再次保存会让引用这次检查旧版纠正的方法失效。请在使用它的计划中停用后重新提炼。</small>
            )}
          </>
        ) : (
          <label>
            暂缓到（本机时间）
            <input type="datetime-local" required name="until" />
            <small>
              只暂缓这条建议中的全部变化。其他建议仍可处理，到期后须重新检查，不会重发旧建议。
            </small>
          </label>
        )}
        {error && <p role="alert">{error}</p>}
        <div className="tools">
          <button className="primary">
            {edit === "revise" ? "保存条件" : "确认暂缓"}
          </button>
          <button type="button" onClick={() => choose(undefined)}>
            取消
          </button>
        </div>
      </form>
    );
  return (
    <div className="tools">
      {check.actions.map((action) => (
        <button
          key={action}
          onClick={() => {
            if (action === "snooze" || action === "revise") {
              fail("");
              choose(action);
            } else if (action === "restrict") {
              if (confirm(
                "将这条纠正设为仅用于本计划？当前提醒条件保持不变。\n引用该纠正的方法会失效，使用它的计划需先停用方法才能继续检查。",
              )) send({ action });
            } else send({ action });
          }}
        >
          {labels[action]}
        </button>
      ))}
    </div>
  );
}

export function FollowupPanel({
  task,
  project,
  active,
  selectedRun,
  refreshPlan,
}: {
  task: string;
  project: string;
  active: boolean;
  selectedRun?: string;
  refreshPlan: () => void;
}) {
  const base = "workspace/schedules/" + encodeURIComponent(task) + "/followup";
  const scope = "?" + query({ project_id: project });
  const readUrl =
    base + "?" + query({ project_id: project, run_id: selectedRun });
  const [record, show] = useState<Details>();
  const details = record?.task_id === task ? record : undefined;
  const [error, fail] = useState("");
  const [busy, lock] = useState(false);
  const [attempt, reload] = useState(0);
  const [methodsOpen, setMethodsOpen] = useState(false);
  const notify = useFeedback();
  useEffect(() => {
    let stale = false;
    void request<Details>(readUrl)
      .then((next) => {
        if (next.task_id !== task) throw Error("当前工作区没有该跟进。");
        if (!stale) show(next);
      })
      .catch((e) => {
        if (!stale) fail(e.message);
      });
    return () => {
      stale = true;
    };
  }, [readUrl, task, attempt]);

  function refresh(result?: { version?: number; error?: string }) {
    // 方法启停会改变跟进版本。新记录到达前，不再允许编辑旧数据。
    fail(result?.error ?? "");
    if (result?.version === undefined || result.version !== details?.version) show(undefined);
    reload((n) => n + 1);
  }

  async function send(run_id: string, feedback: Feedback) {
    if (busy || !details) return;
    lock(true);
    fail("");
    try {
      const next = await request<Details>(base + "/feedback" + scope, {
        run_id,
        expected_version: details.version,
        ...feedback,
      });
      if (next.task_id !== task) throw Error("当前工作区没有该跟进。");
      show(next);
      if (next.plan_status !== "active") refreshPlan();
      notify({
        useful: "已记录有用，建议仍待处理。",
        handled: "这条建议已处理。",
        snooze: "仅暂缓了这条建议，到期后须重新检查。",
        revise: "已保存提醒条件和使用范围。",
        restrict: "已撤回这条纠正的学习权限，当前提醒条件未变。",
      }[feedback.action]);
    } catch (e) {
      refreshPlan();
      refresh({ error: e instanceof Error ? e.message : "请重新核对最新的检查结果。" });
    } finally {
      lock(false);
    }
  }
  const checks = details?.checks ?? [];
  const selected = checks.find((check) => check.run_id === selectedRun);
  const ordered = selected
    ? [selected, ...checks.filter((check) => check !== selected)]
    : checks;
  return (
    <section className="card" aria-label="跟进记录" aria-busy={busy}>
      <div className="row">
        <h3>跟进记录</h3>
        {selectedRun && (
          <Link href={taskLink("schedules", project, { schedule: task })}>
            返回最新记录
          </Link>
        )}
        <button disabled={busy} onClick={() => { refreshPlan(); refresh(); }}>
          刷新记录
        </button>
      </div>
      {error && <p role="alert">{error}</p>}
      {!details && !error && <p>读取检查结果…</p>}
      {details && (
        <>
          <p className="prose">提醒条件 · {details.criteria}</p>
          {details.prior_decision && (
            <p className="prose">上次判断 · {details.prior_decision}</p>
          )}
          {details.pending_question && (
            <p>待查问题 · {details.pending_question}</p>
          )}
          {selected && <small>所选检查已置顶。上方显示的是当前计划条件。</small>}
          {(details.learning_enabled || details.method_release_id) && (
            <FollowupMethods
              key={readUrl + ":" + details.version}
              project={project}
              open={methodsOpen}
              onOpen={setMethodsOpen}
              url={base + "/methods" + scope}
              version={details.version}
              active={active && details.plan_status === "active"}
              enabled={details.learning_enabled}
              release={details.method_release_id}
              busy={busy}
              lock={lock}
              refresh={refresh}
            />
          )}
          {!details.checks.length && <small>暂无已完成的检查。</small>}
          {ordered.map((check, index) => {
            const previous = check.feedback.findLast((f) => f.action === "revise");
            const until = check.feedback.findLast((f) => f.action === "snooze")?.until;
            const body = (
              <div className="grid gap-3">
                <p>{check.reason}</p>
                <Evidence check={check} project={project} />
                {check.feedback.map((f) => (
                  <small key={f.version}>
                    {time(f.created_at)} · {labels[f.action]}
                    {f.action === "revise" && " · 修订 " + f.version}
                    {f.plan_only && " · 仅用于本计划"}
                    {f.action === "revise" && f !== previous && " · 已被新修订替代"}
                    {f.criteria && " · " + f.criteria}
                    {f.until && "至 " + time(f.until)}
                  </small>
                ))}
                {until && <small>仅此建议暂缓。到期后以重新检查的结果为准。</small>}
                {check.pending && <small>「有用」只记录评价。「已处理」和「暂缓」只影响这条建议。</small>}
                {check.actions.length > 0 && ((active && details.enabled) || check.actions.includes("restrict")) && (
                  <div inert={busy}>
                    <Actions
                      key={details.version}
                      check={check}
                      previous={previous}
                      criteria={details.criteria}
                      send={(feedback) => void send(check.run_id, feedback)}
                    />
                  </div>
                )}
              </div>
            );
            const title = (
              <>
                {time(check.created_at)} · {results[check.outcome]}
                {check === selected && " · 所选检查"}
                {check.handled && " · 已处理"}
                {until && " · 暂缓至 " + time(until)}
                {previous && " · " + (previous.plan_only ? "已限制复用" : "有纠正记录")}
              </>
            );
            return check.pending || index === 0 ? (
              <article className="entry grid gap-3" key={check.run_id}>
                <div className="row">
                  <strong>{title}</strong>
                  {check.pending && <span className="tag">待看</span>}
                </div>
                {body}
              </article>
            ) : (
              <details key={check.run_id} className="entry">
                <summary>{title}</summary>
                {body}
              </details>
            );
          })}
        </>
      )}
    </section>
  );
}
