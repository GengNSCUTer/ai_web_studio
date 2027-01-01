"use client";
import { canReviewPlan } from "@/lib/parallel-analysis";
import { ParallelChoice } from "./parallel-choice";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import {
  newKey,
  request,
  statuses,
  time,
  type ProjectChoice,
} from "@/lib/assistant";
import { ReportGrants } from "./report-grants";
import { FollowupPanel } from "./followup-panel";
import { FollowupInbox } from "./followup-inbox";
import { deliveries, planTiming, inFlight, type Plan } from "@/lib/schedules";
import { taskLink, query, belongs } from "@/lib/workspace";
import { useFiles } from "../assistant/tasks";
import { useFeedback } from "./feedback";
const path = "workspace/schedules";
type Page = {
  items: Plan[];
  next_cursor?: string | null;
  followup_enabled?: boolean;
};
function runUrl(project: string, id: string) {
  return taskLink("runs", project, { source: "chat", run: id });
}
export function SchedulePanel({
  parallelEnabled,
  project,
  id,
  selectedRun,
  cursor,
  projects,
}: {
  parallelEnabled: boolean;
  project: string;
  id?: string;
  selectedRun?: string;
  cursor?: string;
  projects: ProjectChoice[];
}) {
  const [page, setPage] = useState<Page>();
  const [error, fail] = useState("");
  const [revision, refresh] = useState(0);
  useEffect(() => {
    let stale = false;
    let timer: number | undefined;
    async function load() {
      if (id) {
        const plan = await request<Plan>(path + "/" + encodeURIComponent(id));
        if (
          !belongs(project, plan.project_id) ||
          (plan.delivery === "followup" &&
            (!plan.project_id || project !== plan.project_id))
        )
          throw Error("当前范围内没有该计划。");
        return { items: [plan] };
      }
      return request<Page>(path + "?" + query({ project_id: project, cursor }));
    }
    function update() {
      void load()
        .then((data) => {
          if (!stale) {
            setPage(data);
            fail("");
            const plan = data.items[0];
            if (id && plan.delivery === "followup" && inFlight(plan))
              timer = window.setTimeout(update, document.hidden ? 10000 : 2000);
          }
        })
        .catch((e) => {
          if (!stale) fail(e.message);
        });
    }
    update();
    return () => {
      stale = true;
      window.clearTimeout(timer);
    };
  }, [id, cursor, project, projects, revision]);
  const home = taskLink("schedules", project);
  const name = (plan: Plan) =>
    projects.find((p) => p.id === plan.project_id)?.name ||
    (plan.project_id ? "原工作区" : "无项目");
  return (
    <div className="assistant panel">
      <div className="list">
        {id || cursor ? (
          <Link href={home}>← 全部计划</Link>
        ) : (
          <p>
            在聊天输入框写下目标，选择「保存计划」即可创建草稿。已有任务的原授权仍可在「旧计划与授权」查看。
          </p>
        )}
        {error ? (
          <p role="alert">{error}</p>
        ) : !page ? (
          <p>加载中…</p>
        ) : id ? (
          <ScheduleDetail
            key={page.items[0].id}
            selectedRun={selectedRun}
            refresh={() => refresh((r) => r + 1)}
            parallelEnabled={parallelEnabled}
            plan={page.items[0]}
            name={name(page.items[0])}
          />
        ) : (
          <>
            {page.followup_enabled &&
              !cursor &&
              project &&
              project !== "none" && (
                <FollowupInbox
                  key={project}
                  project={project}
                  plans={page.items}
                />
              )}
            {!page.items.length && <p>当前范围内暂无计划。</p>}
            {page.items.map((plan) => (
              <Link
                key={plan.id}
                className="card row"
                href={taskLink(
                  "schedules",
                  plan.delivery === "followup"
                    ? plan.project_id || "none"
                    : project,
                  { schedule: plan.id },
                )}
              >
                <span>
                  {plan.title}
                  <small>
                    {name(plan)} ·{" "}
                    {plan.delivery === "followup" && "持续跟进 · "}
                    {planTiming(plan)}
                  </small>
                </span>
                <span className="tag">{statuses[plan.status]}</span>
              </Link>
            ))}
            {page.next_cursor && (
              <Link
                href={taskLink("schedules", project, {
                  cursor: page.next_cursor,
                })}
              >
                下一页 →
              </Link>
            )}
          </>
        )}
      </div>
    </div>
  );
}
function ScheduleDetail({
  plan,
  name,
  parallelEnabled,
  refresh,
  selectedRun,
}: {
  plan: Plan;
  name: string;
  parallelEnabled: boolean;
  refresh: () => void;
  selectedRun?: string;
}) {
  const parallelChoice = useRef<HTMLInputElement>(null);
  const followup = plan.delivery === "followup";
  const disabled = followup && !plan.followup_enabled;
  const allowParallel =
    !followup && canReviewPlan(parallelEnabled, plan) && !inFlight(plan);
  const manualKey = useRef("");
  const [busy, lock] = useState(false);
  const [error, fail] = useState("");
  const notify = useFeedback();
  const router = useRouter();
  const scope = plan.project_id || "none";
  const draft = plan.status === "draft";
  const active = plan.status === "active";
  const once = draft && plan.schedule === "once";
  async function act(action: string) {
    if (busy) return;
    const parallel =
      action === "run" && allowParallel && parallelChoice.current?.checked;
    if (
      action === "cancel" &&
      !confirm(
        followup
          ? "确定停止跟进？停止后不能恢复，未完成的检查不会发布新建议。历史记录仍保留。"
          : "确定取消计划？将停止未来触发，在途运行需单独停止。",
      )
    )
      return;
    if (
      action === "run" &&
      !confirm(
        followup
          ? "检查一次所选资料？可能调用模型。结果仅本人可见，不会替你执行。"
          : parallel
            ? "确认仅本次并行审阅？最多增加 3 次模型请求，可能产生费用。"
            : "立即在后台运行一次？本次试跑不会改变下一次触发时间。",
      )
    )
      return;
    if (parallelChoice.current) parallelChoice.current.checked = false;
    lock(true);
    fail("");
    const url = path + "/" + encodeURIComponent(plan.id) + "/" + action;
    try {
      if (action === "run") {
        manualKey.current ||= newKey();
        const data = await request<{ run_id: string }>(url, {
          idempotency_key: manualKey.current,
          ...(parallel && { parallel_analysis: true }),
        });
        if (followup) {
          manualKey.current = "";
          if (selectedRun)
            router.replace(
              taskLink("schedules", scope, { schedule: plan.id }),
              { scroll: false },
            );
          refresh();
        } else router.push(runUrl(scope, data.run_id));
        return;
      }
      const result = await request<Plan>(url, {});
      notify("计划" + statuses[result.status]);
      refresh();
    } catch (e) {
      fail(e instanceof Error ? e.message : "操作失败");
      refresh();
    } finally {
      lock(false);
    }
  }
  return (
    <>
      <section className="card">
        <div className="row">
          <h3>{plan.title}</h3>
          <span className="tag">{statuses[plan.status]}</span>
        </div>
        <p>
          {followup && "持续跟进 · "}
          {planTiming(plan)}
        </p>
        {followup && !draft ? (
          <details>
            <summary>计划范围</summary>
            <div className="grid gap-2 text-[var(--ink-strong)]">
              <PlanScope plan={plan} name={name} />
            </div>
          </details>
        ) : (
          <PlanScope plan={plan} name={name} />
        )}
        {disabled && <p>持续跟进已停用。历史记录仍可查看。</p>}
        {plan.progress && <p>{plan.progress}</p>}
        {once && (
          <p role="alert">确认时已过执行时间，默认补跑一次。超过配置的补跑宽限期时，计划会暂停，恢复后需手动运行。</p>
        )}
        {error && <p role="alert">{error}</p>}
        {allowParallel && !busy && (
          <ParallelChoice input={parallelChoice} />
        )}
        <div className="tools" inert={busy}>
          {draft && (
            <button
              className="primary"
              disabled={disabled}
              onClick={() => act("confirm")}
            >
              确认并启用计划
            </button>
          )}
          {active && (
            <>
              <button
                className="primary"
                disabled={disabled || inFlight(plan)}
                onClick={() => act("run")}
              >
                {followup ? "检查一次" : "立即试跑"}
              </button>
              <button onClick={() => act("pause")}>暂停计划</button>
            </>
          )}
          {plan.status === "paused" && (
            <button disabled={disabled} onClick={() => act("resume")}>
              恢复计划
            </button>
          )}
          {plan.status !== "cancelled" && (
            <button className="danger" onClick={() => act("cancel")}>
              {followup ? "停止跟进" : "取消计划"}
            </button>
          )}
        </div>
        {inFlight(plan) && (
          <small role="status">
            {followup
              ? "检查进行中，结束后自动更新。暂停或停止后，这次检查不会发布建议。"
              : "已有在途运行。暂停或取消计划不会停止本次运行。"}
          </small>
        )}
      </section>
      {followup && !draft && plan.project_id && (
        <FollowupPanel
          key={[
            selectedRun,
            plan.status,
            plan.recent_runs?.[0]?.run_id,
            inFlight(plan),
          ].join("/")}
          task={plan.id}
          project={plan.project_id}
          selectedRun={selectedRun}
          refreshPlan={refresh}
          active={active && !disabled}
        />
      )}
      {!!plan.recent_runs?.length && (
        <section className="card">
          <h3>最近运行（北京时间）</h3>
          {plan.recent_runs.map((r) => (
            <Link
              key={r.run_id}
              className="row entry"
              href={runUrl(scope, r.run_id)}
            >
              {r.scheduled_at ? "定时" : "手动"} ·{" "}
              {time(r.scheduled_at || r.created_at)}{" "}
              <span className="tag">{statuses[r.status] || r.status}</span>
            </Link>
          ))}
        </section>
      )}
    </>
  );
}

function PlanScope({ plan, name }: { plan: Plan; name: string }) {
  const files = useFiles(plan.project_id || "");
  const draft = plan.status === "draft";
  const followup = plan.delivery === "followup";
  const scope = plan.project_id || "none";
  return (
    <>
      {(!followup || draft || plan.title !== plan.goal) && (
        <p className="whitespace-pre-wrap">目标 · {plan.goal}</p>
      )}
      <p>
        {name} · {plan.file_ids.length ? "已选输入文件" : "不读取项目文件"}
      </p>
      {plan.file_ids.map((id) => (
        <small key={id}>
          {files?.find((f) => f.id === id)?.file_name || id}
        </small>
      ))}
      <p>
        {plan.network
          ? "公开主题 · " + plan.public_query
          : "仅本地资料 · 不联网"}
      </p>
      {plan.urls?.map((url, i) => (
        <small key={i}>
          来源 {i + 1} · {url.split(/[?#]/)[0]}
        </small>
      ))}
      <p>
        交付 · {deliveries[plan.delivery]}
        {plan.report_file_id &&
          " · " +
            (files?.find((f) => f.id === plan.report_file_id)?.file_name ||
              "目标待核对") +
            " · " +
            plan.report_file_id}
      </p>
      <small>
        启用计划不会授予额外权限。
        {plan.delivery === "report"
          ? "替换前需审批或有效预授权。请在运行详情核对缺失来源、审批和写回回执。"
          : "不会写入工作区文件。"}
      </small>
      {followup && (
        <div className="rounded-xl bg-[var(--soft-bg)] p-3">
          {draft && (
            <>
              <p className="prose">提醒条件 · {plan.followup_spec?.criteria}</p>
              {plan.followup_spec?.prior_decision && (
                <p className="prose">
                  上次判断 · {plan.followup_spec.prior_decision}
                </p>
              )}
            </>
          )}
          {plan.followup_spec?.calendar_review && (
            <p>
              按 {plan.timezone} 复核日期条件。跨日后首次检查可能产生额外模型费用。
            </p>
          )}
          <p>仅本人查看，不会替你执行。可随时暂停或停止跟进。</p>
        </div>
      )}
      {plan.report_file_id && !draft && (
        <ReportGrants
          key={plan.id}
          plan={plan}
          file={files?.find((f) => f.id === plan.report_file_id)?.file_name}
        />
      )}
      <div className="flex gap-4 text-[var(--accent-strong)]">
        {!plan.source_conversation_id && <span>来源 · 新对话草稿</span>}
        {plan.source_conversation_id && (
          <Link
            href={
              "/chat?conversation=" +
              encodeURIComponent(plan.source_conversation_id)
            }
          >
            来源会话
          </Link>
        )}
        {plan.conversation_id && (
          <Link
            href={
              "/chat?conversation=" + encodeURIComponent(plan.conversation_id)
            }
          >
            专属会话
          </Link>
        )}
      </div>
      {plan.handoff && (
        <Link href={taskLink("plans", scope, { task: plan.id })}>
          查看移交前的运行记录与授权 →
        </Link>
      )}
    </>
  );
}
