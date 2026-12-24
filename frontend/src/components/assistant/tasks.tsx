import Link from "next/link";
import { taskLink } from "@/lib/workspace";
import { publicSourceName } from "@/lib/assistant-evidence";
import { SourceEvidence } from "./evidence";
import { useState, useEffect } from "react";
import {
  handedOff,
  newKey,
  actions,
  request,
  shanghai,
  schedules,
  statuses,
  time,
  type Task,
  type Grant,
  type ProjectChoice,
} from "@/lib/assistant";
import type { ProjectFile } from "@/lib/types";

export type Execute = (operation: () => Promise<void>) => void;
type Files = Pick<ProjectFile, "id" | "file_name">[];
export function useFiles(project: string, revision = 0) {
  const [result, set] = useState<{ project: string; files: Files | null }>();
  useEffect(() => {
    let ignore = false;
    if (project)
      request<Files>(`projects/${project}/files`)
        .then((files) => {
          if (!ignore) set({ project, files });
        })
        .catch(() => {
          if (!ignore) set({ project, files: null });
        });
    return () => {
      ignore = true;
    };
  }, [project, revision]);
  return result?.project === project ? result.files : undefined;
}
export function Create({
  draft,
  add,
  projects,
  execute,
  open,
  project,
  feishu,
}: {
  draft?: Task;
  add: (p: ProjectChoice) => void;
  projects: ProjectChoice[];
  execute: Execute;
  open: (id: string) => void;
  project: string;
  feishu: boolean;
}) {
  const [id, select] = useState(draft?.project_id || project);
  const [schedule, plan] = useState(draft?.schedule || "manual");
  const [version, reload] = useState(0);
  const [urls, setUrls] = useState(draft?.urls.join("\n") || "");
  const [report, target] = useState(draft?.report_file_id || "");
  const files = useFiles(id, version);
  const [key] = useState(newKey);
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        const form = new FormData(event.currentTarget);
        const read = (name: string) => String(form.get(name) ?? "").trim();
        execute(async () => {
          const task = await request<Task>(
            draft ? `personal-tasks/${draft.id}/confirm` : "personal-tasks",
            {
              project_id: id || null,
              title: read("title"),
              goal: read("goal"),
              schedule,
              at: read("at") || null,
              once_at: schedule === "once" ? shanghai(read("once")) : null,
              timezone: "Asia/Shanghai",
              file_ids: form.getAll("file"),
              report_file_id: read("report") || null,
              urls: read("urls").split(/\s+/).filter(Boolean),
              notify_feishu: form.has("notify"),
              idempotency_key: key,
            },
          );
          open(task.id);
        });
      }}
    >
      <label>
        任务名称
        <input
          required
          maxLength={200}
          defaultValue={draft?.title}
          name="title"
          placeholder="例如，每周项目简报"
        />
      </label>
      <label>
        任务目标
        <textarea
          required
          name="goal"
          maxLength={32000}
          defaultValue={draft?.goal}
          rows={4}
          placeholder="说明要处理的资料、步骤和期望结果…"
        />
      </label>
      <div className="pair">
        <label>
          工作区
          <select
            value={id}
            onChange={(e) => {
              select(e.target.value);
              target("");
            }}
          >
            <option value="">不关联工作区</option>
            {projects.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </label>
        <label>
          执行计划
          <select value={schedule} onChange={(e) => plan(e.target.value)}>
            {Object.entries(schedules).map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </select>
        </label>
      </div>
      <button
        type="button"
        onClick={() => {
          const name = prompt("输入新工作区名称")?.trim();
          if (name)
            execute(async () => {
              const p = await request<ProjectChoice>("projects", { name });
              add(p);
              select(p.id);
              target("");
            });
        }}
      >
        ＋ 新建工作区
      </button>
      {schedule !== "manual" && (
        <label>
          执行时间（北京时间）
          {schedule === "once" ? (
            <input
              required
              type="datetime-local"
              name="once"
              defaultValue={
                draft?.once_at
                  ? new Date(Date.parse(draft.once_at) + 28800000)
                      .toISOString()
                      .slice(0, 16)
                  : undefined
              }
            />
          ) : (
            <input
              required
              name="at"
              type="time"
              defaultValue={draft?.at || "09:00"}
            />
          )}
        </label>
      )}
      {id && (
        <section key={id}>
          {!files ? (
            <p>
              {files === null
                ? "文件读取失败，请重新选择工作区。"
                : "正在读取文件…"}
            </p>
          ) : (
            <>
              <details>
                <summary>输入文件 · {files.length} 个可选</summary>
                <div className="files">
                  {files.map((f) => (
                    <label key={f.id}>
                      <input
                        type="checkbox"
                        name="file"
                        value={f.id}
                        defaultChecked={draft?.file_ids.includes(f.id)}
                      />
                      {f.file_name}
                    </label>
                  ))}
                </div>
              </details>
              <label>
                目标报告文件（已有 .md）
                <select
                  name="report"
                  value={report}
                  onChange={(e) => target(e.target.value)}
                >
                  <option value="">仅返回结果</option>
                  {files
                    .filter((f) => f.file_name.toLowerCase().endsWith(".md"))
                    .map((f) => (
                      <option key={f.id} value={f.id}>
                        {f.file_name}
                      </option>
                    ))}
                </select>
              </label>
              <details>
                <summary>上传文件到此工作区</summary>
                <input
                  type="file"
                  aria-label="上传工作区文件"
                  onChange={(e) => {
                    const file = e.target.files?.[0];
                    if (!file) return;
                    e.target.value = "";
                    execute(async () => {
                      const data = new FormData();
                      data.append("files", file);
                      const [upload] = await request<object[]>("uploads", data);
                      const added = await request<ProjectFile>(
                        `projects/${id}/files`,
                        upload,
                      );
                      reload((v) => v + 1);
                      if (added.file_name.toLowerCase().endsWith(".md"))
                        target(added.id);
                    });
                  }}
                />
                <small>
                  上传后文件会保存在工作区。Markdown
                  文件会自动选作报告目标，可在上方更改。
                </small>
              </details>
            </>
          )}
        </section>
      )}
      <label>
        网页来源（选填，每行一个）
        <textarea
          rows={2}
          name="urls"
          value={urls}
          onChange={(event) => setUrls(event.target.value)}
          placeholder="https://…"
        />
      </label>
      {report && urls.trim() && (
        <p role="status" className="rounded-xl bg-[var(--soft-bg)] p-3">
          网页检索无法保证取得全文。只要有一项来源未能确认完整，助手就不能写入报告。请上传已核实的全文并勾选为输入文件，移除网页地址。若仅做网页调研，请将报告目标改为“仅返回结果”。
        </p>
      )}
      <label>
        <input
          type="checkbox"
          name="notify"
          defaultChecked={draft?.notify_feishu}
          disabled={!feishu}
        />
        飞书通知本人{!feishu && "（未配置）"}
      </label>
      <p className="muted">
        {schedule === "manual" ? "保存后需手动运行。" : "保存后按计划运行。"}
        写入报告和发送通知需审批或预授权。
      </p>
      <button
        className="primary"
        disabled={
          !!id &&
          (!files || (!!report && !files.some((file) => file.id === report)))
        }
      >
        {draft ? "确认并启用任务" : "创建任务"}
      </button>
      {draft && (
        <button
          type="button"
          className="danger"
          onClick={() => {
            if (confirm("取消此任务草稿？"))
              execute(async () => {
                await request(`personal-tasks/${draft.id}/cancel`, {});
                open(draft.id);
              });
          }}
        >
          取消草稿
        </button>
      )}
    </form>
  );
}
function Authorize({
  readOnly,
  task,
  report,
  execute,
  grants,
}: {
  task: Task;
  readOnly: boolean;
  report: string;
  execute: Execute;
  grants: Grant[];
}) {
  const [action, choose] = useState("");
  const [show, toggle] = useState(false);
  return (
    <section className="card">
      <div className="row">
        <h3>{readOnly ? "旧任务授权" : "任务预授权"}</h3>
        {!readOnly && task.status !== "cancelled" && (
          <button onClick={() => toggle(!show)}>
            {show ? "收起" : "＋ 新增授权"}
          </button>
        )}
      </div>
      {!readOnly && show && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            const data = new FormData(event.currentTarget);
            execute(async () => {
              const resource_id =
                action === "report.write"
                  ? task.report_file_id
                  : action === "feishu.notify"
                    ? "self"
                    : String(data.get("script")).trim();
              const expires_at = shanghai(String(data.get("expires")));
              const max_uses = Number(data.get("uses"));
              if (
                !confirm(
                  `允许「${task.title}」在 ${time(expires_at)} 前自动执行「${actions[action]}」最多 ${max_uses} 次？\n目标：${resource_id}`,
                )
              )
                return;
              await request("permission-grants", {
                task_id: task.id,
                action,
                resource_id,
                expires_at,
                max_uses,
              });
              toggle(false);
              choose("");
            });
          }}
        >
          <label>
            允许操作
            <select
              required
              value={action}
              onChange={(e) => choose(e.target.value)}
            >
              <option value="">请选择</option>
              {Object.entries(actions).map(([key, name]) => (
                <option
                  key={key}
                  value={key}
                  disabled={
                    key === "report.write"
                      ? !task.report_file_id
                      : key === "feishu.notify" && !task.notify_feishu
                  }
                >
                  {name}
                </option>
              ))}
            </select>
          </label>
          {action === "report.write" && <p>仅限 {report}</p>}
          {action === "sandbox.script" && (
            <label>
              技能、版本与脚本路径
              <input
                required
                name="script"
                placeholder="skill_key@release:path"
              />
            </label>
          )}
          <div className="pair">
            <label>
              截止时间（北京时间）
              <input required type="datetime-local" name="expires" />
            </label>
            <label>
              最多执行次数
              <input
                required
                type="number"
                name="uses"
                min={1}
                defaultValue={1}
              />
            </label>
          </div>
          <button className="primary">确认预授权</button>
        </form>
      )}
      {!grants.length && !show && <p className="muted">尚无预授权。</p>}
      {grants.map((g) => (
        <div className="entry" key={g.id}>
          <strong>
            {actions[g.action] || g.action} · {g.resource_id}
          </strong>
          <div className="row">
            <small>
              已用 {g.used}/{g.max_uses} 次 · {time(g.expires_at)} 到期
            </small>
            {g.revoked_at ? (
              "已撤销"
            ) : (
              <button
                onClick={() =>
                  execute(async () => {
                    await request(`permission-grants/${g.id}/revoke`, {});
                  })
                }
              >
                撤销
              </button>
            )}
          </div>
        </div>
      ))}
    </section>
  );
}
export function Detail({
  readOnly = false,
  task,
  execute,
  grants,
  projects,
}: {
  task: Task;
  execute: Execute;
  grants: Grant[];
  projects: ProjectChoice[];
  readOnly?: boolean;
}) {
  const frozen = readOnly || handedOff(task);
  const files = useFiles(task.project_id);
  const name = (id: string) => files?.find((f) => f.id === id)?.file_name || id;
  const report = task.report_file_id ? name(task.report_file_id) : "仅返回结果";
  function act(action: string) {
    if (action === "cancel" && !confirm("确定取消这项任务？取消后无法恢复。"))
      return;
    execute(async () => {
      await request(`personal-tasks/${task.id}/${action}`, {});
    });
  }
  return (
    <>
      <section className="card">
        <div className="row">
          <h3>{task.title}</h3>
          <span className="tag">{statuses[task.status]}</span>
        </div>
        {handedOff(task) && (
          <div>
            <p>计划已移交，此处保留旧运行报告和授权记录。</p>
            <Link
              href={taskLink("schedules", task.project_id || "none", {
                schedule: task.id,
              })}
            >
              查看移交后的计划 →
            </Link>
          </div>
        )}
        <p className="prose">{task.goal}</p>
        <small>
          {projects.find((p) => p.id === task.project_id)?.name} ·{" "}
          {schedules[task.schedule]} {task.at}{" "}
          {!frozen && task.next_run_at && " · 下次 " + time(task.next_run_at)}
          （北京时间）
        </small>
        {task.progress && <p>进度 · {task.progress}</p>}
        <details>
          <summary>来源与交付</summary>
          <p>输入文件 · {task.file_ids.map(name).join("、") || "无"}</p>
          <p>网页 · {task.urls.map(publicSourceName).join("、") || "无"}</p>
          <p>
            报告 ·{" "}
            {task.report_file_id ? (
              <a
                className="underline"
                download
                href={`/api/backend/projects/${task.project_id}/files/${task.report_file_id}/download`}
              >
                {report} ↓
              </a>
            ) : (
              report
            )}
            {task.notify_feishu && " · 飞书通知本人"}
          </p>
        </details>
        {!frozen && (
          <div className="tools">
            {task.status === "active" && (
              <>
                <button className="primary" onClick={() => act("run")}>
                  立即运行
                </button>
                <button onClick={() => act("pause")}>暂停</button>
              </>
            )}
            {task.status === "paused" && (
              <button onClick={() => act("resume")}>恢复</button>
            )}
            {task.status !== "cancelled" && (
              <button className="danger" onClick={() => act("cancel")}>
                取消任务
              </button>
            )}
          </div>
        )}
      </section>
      <Authorize
        readOnly={frozen}
        task={task}
        execute={execute}
        report={report}
        grants={grants.filter((g) => g.task_id === task.id)}
      />
      <section className="card">
        <h3>运行报告</h3>
        {!task.runs?.length && <p className="muted">暂无运行记录</p>}
        {task.runs?.map((run) => (
          <div key={run.id} className="entry">
            <small>
              {time(run.created_at)} · {statuses[run.status] || run.status}
            </small>
            {run.error && (
              <p className="prose text-[var(--danger-text)]">{run.error}</p>
            )}
            {run.summary && run.summary !== run.error && (
              <p className="prose">{run.summary}</p>
            )}
            {run.receipts?.map((item, i) =>
              item.status === "ok" &&
              ["read_file", "fetch"].includes(item.action) ? (
                <SourceEvidence
                  key={i}
                  data={item.data}
                  action={item.action}
                  fileName={
                    item.data.file_id ? name(item.data.file_id) : undefined
                  }
                />
              ) : null,
            )}
            {(!!run.receipts?.length ||
              run.usage?.model ||
              run.usage?.usage) && (
              <details>
                <summary>执行明细 · {run.receipts?.length || 0}</summary>
                {run.usage?.model && <p>模型 · {run.usage.model}</p>}
                {run.usage?.usage && (
                  <p>
                    Token · 输入 {run.usage.usage.input ?? "—"} / 输出{" "}
                    {run.usage.usage.output ?? "—"} / 合计{" "}
                    {run.usage.usage.total ?? "—"}
                  </p>
                )}
                {run.receipts?.map((item, index) => (
                  <div className="entry" key={index}>
                    <p>
                      {item.action} ·{" "}
                      {statuses[item.status] || item.status}{" "}
                    </p>
                    {item.data.revision_id && (
                      <small>
                        {item.action === "update_report" && item.data.unchanged
                          ? "内容未变化 · "
                          : ""}
                        修订 {item.data.revision_id}
                      </small>
                    )}
                    {item.data.job_id && (
                      <small>沙箱任务 {item.data.job_id}</small>
                    )}
                  </div>
                ))}
              </details>
            )}
          </div>
        ))}
      </section>
    </>
  );
}
