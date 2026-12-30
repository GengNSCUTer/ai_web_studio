"use client";

import { useEffect, useState, type FormEvent } from "react";
import { request, time } from "@/lib/assistant";
import type { FollowupSpec } from "@/lib/schedules";
import { query } from "@/lib/workspace";
import { useFeedback } from "./feedback";
import { FollowupMethods } from "./followup-methods";

const labels = {
  useful: "有用",
  handled: "已处理",
  snooze: "暂缓",
  revise: "修改条件",
};
const results = {
  quiet: "无需提醒",
  prepare: "已备好草稿",
  notify: "建议查看",
  incomplete: "检查不完整",
  superseded: "已失效",
};
type Action = keyof typeof labels;
type Feedback = { action: Action; until?: string; criteria?: string };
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
  snooze_until: string | null;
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
  send,
}: {
  check: Check;
  criteria: string;
  send: (feedback: Feedback) => void;
}) {
  const [edit, choose] = useState<"snooze" | "revise">();
  const [error, fail] = useState("");
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    if (edit === "revise") {
      const next = String(form.get("criteria") || "").trim();
      if (!next || next === criteria) return fail("请填写新的完整提醒条件。");
      send({ action: edit, criteria: next });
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
          <label>
            新的完整提醒条件
            <textarea
              name="criteria"
              required
              maxLength={1000}
              defaultValue={criteria}
              rows={3}
            />
            <small>保存后按新条件检查，旧建议退出待看区。</small>
          </label>
        ) : (
          <label>
            暂缓到（本机时间）
            <input type="datetime-local" required name="until" />
            <small>
              暂缓期间不再提醒。到期后需要重新检查，不会重发旧建议。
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
      notify(
        feedback.action === "useful"
          ? "已记录有用，建议仍待处理。"
          : "跟进已更新",
      );
    } catch (e) {
      fail(e instanceof Error ? e.message : "请重新核对最新的检查结果。");
      refreshPlan();
      show(undefined);
      reload((n) => n + 1);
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
        <button
          disabled={busy}
          onClick={() => {
            fail("");
            show(undefined);
            reload((n) => n + 1);
          }}
        >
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
          {details.snooze_until && (
            <p>
              暂缓至北京时间 {time(details.snooze_until)}，到期后须重新检查。
            </p>
          )}
          {(details.learning_enabled || details.method_release_id) && (
            <FollowupMethods
              key={readUrl + ":" + details.version}
              open={methodsOpen}
              onOpen={setMethodsOpen}
              url={base + "/methods" + scope}
              version={details.version}
              active={active && details.plan_status === "active"}
              enabled={details.learning_enabled}
              release={details.method_release_id}
              busy={busy}
              lock={lock}
              refresh={() => reload((n) => n + 1)}
            />
          )}
          {!details.checks.length && <small>暂无已完成的检查。</small>}
          {ordered.map((check, index) => {
            const body = (
              <div className="grid gap-3">
                <p>{check.reason}</p>
                <Evidence check={check} project={project} />
                {check.feedback.map((f) => (
                  <small key={f.version}>
                    {time(f.created_at)} · {labels[f.action]}
                    {f.criteria && " · " + f.criteria}
                    {f.until && "至 " + time(f.until)}
                  </small>
                ))}
                {active && details.enabled && check.actions.length > 0 && (
                  <div inert={busy}>
                    <Actions
                      key={details.version}
                      check={check}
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
