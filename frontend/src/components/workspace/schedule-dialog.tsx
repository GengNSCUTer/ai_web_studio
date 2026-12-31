"use client";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { newKey, request } from "@/lib/assistant";
import { taskLink } from "@/lib/workspace";
import { ResearchPolicy } from "./public-research";
import {
  deliveries,
  researchInput,
  days,
  frequencies,
  type Frequency,
  type Plan,
} from "@/lib/schedules";
import { useFiles } from "../assistant/tasks";

const field =
  "mt-1 w-full rounded-lg border border-[var(--control-border)] bg-[var(--control-bg)] p-2";
const zones = Intl.supportedValuesOf?.("timeZone") ?? ["Asia/Shanghai"];

type Props = {
  goal: string;
  conversation: string | null;
  project: string | null;
  projectName?: string;
  close: () => void;
  onDisableResearch: () => void;
};
export function ScheduleDialog({
  goal,
  conversation,
  project,
  projectName,
  close,
  onDisableResearch,
}: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const files = useFiles(project || "");
  const [network, connect] = useState(false);
  const [delivery, choose] = useState("conversation");
  const [enabledProject, enable] = useState<string>();
  const followup = delivery === "followup";
  const available = !!project && enabledProject === project;
  const [frequency, change] = useState<Frequency>("manual");
  const [goalText, editGoal] = useState(goal);
  // 计划与普通消息的长度限制不同。保留原文，按服务端的 Unicode 字符数检查。
  const tooLong = goalText.length > 32000 && Array.from(goalText.trim()).length > 32000;
  const [busy, lock] = useState(false);
  const [error, fail] = useState("");
  const pending = useRef({ payload: "", key: "" });
  useEffect(() => {
    dialog.current?.showModal();
  }, []);
  useEffect(() => {
    if (!project) return;
    let stale = false;
    void request<{ followup_enabled?: boolean }>(
      "workspace/schedules?limit=1&project_id=" + encodeURIComponent(project),
    )
      .then((page) => {
        if (!stale && page.followup_enabled) enable(project);
      })
      .catch(() => {
        // 无计划权限或后端未升级时，保留原有交付方式。
      });
    return () => {
      stale = true;
    };
  }, [project]);
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || tooLong) return;
    const data = new FormData(event.currentTarget);
    fail("");
    lock(true);
    try {
      if (followup && !available) throw Error("当前工作区未开启持续跟进。");
      const file_ids = data.getAll("file");
      if (file_ids.length > 64) throw Error("最多选择 64 份输入文件。");
      const payload = {
        title: data.get("title"),
        goal: data.get("goal"),
        ...researchInput(data, file_ids),
        project_id: project,
        source_conversation_id: conversation,
        file_ids,
        schedule: frequency,
        timezone: data.get("timezone") || "Asia/Shanghai",
        at: data.get("at"),
        once_at:
          frequency === "once" ? String(data.get("once")) + "+08:00" : null,
        weekday: frequency === "weekly" ? Number(data.get("weekday")) : null,
      };
      const body = JSON.stringify(payload);
      if (pending.current.payload !== body)
        pending.current = { payload: body, key: newKey() };
      const draft = await request<Plan>("workspace/schedules", {
        ...payload,
        idempotency_key: pending.current.key,
      });
      location.assign(
        taskLink("schedules", project || "none", { schedule: draft.id }),
      );
    } catch (e) {
      fail(e instanceof Error ? e.message : "保存失败，请重试。");
      lock(false);
    }
  }
  return (
    <dialog
      ref={dialog}
      aria-label="保存计划"
      onClose={close}
      onCancel={(e) => {
        if (busy) e.preventDefault();
      }}
      className="m-auto max-h-[90dvh] w-xl rounded-2xl bg-[var(--modal-bg)] p-5 text-sm text-[var(--ink-strong)] backdrop:bg-black/40"
    >
      <div className="mb-4 flex items-center justify-between">
        <h2 className="text-xl font-semibold">保存计划草稿</h2>
        <button disabled={busy} onClick={close}>
          关闭
        </button>
      </div>
      <form onSubmit={save} className="grid grid-cols-1 gap-3">
        <label>
          计划名称
          <input
            className={field}
            required
            name="title"
            maxLength={200}
            defaultValue={goal.slice(0, 48).split("\n")[0]}
          />
        </label>
        <label>
          目标
          <textarea
            className={field}
            name="goal"
            required
            rows={2}
            value={goalText}
            onChange={(event) => editGoal(event.target.value)}
            aria-invalid={tooLong}
          />
          {tooLong && (
            <span role="alert" className="text-[var(--danger-text)]">
              计划目标最多 32000 个字符。已保留原文，请缩短后再保存。
            </span>
          )}
        </label>
        <div className="rounded-xl bg-[var(--soft-bg)] p-3 leading-6">
          <strong>{projectName || "无项目"}</strong>
          <p>只读取勾选的工作区文本。聊天附件、公开主题和权限不会自动带入。</p>
          {project && (
            <details>
              <summary className="cursor-pointer">选择输入文件</summary>
              {files?.map((f) => (
                <label key={f.id} className="block break-all">
                  <input type="checkbox" name="file" value={f.id} />{" "}
                  {f.file_name}
                </label>
              ))}
              {!files?.length && (
                <p>
                  {files === null
                    ? "文件列表读取失败"
                    : files === undefined
                      ? "加载中…"
                      : "暂无可选文件"}
                </p>
              )}
            </details>
          )}
        </div>
        {project && (
          <ResearchPolicy
            key={project}
            project={project}
            onDisable={() => {
              connect(false);
              onDisableResearch();
            }}
          >
            <label>
              <input
                type="checkbox"
                name="network"
                checked={network}
                onChange={(e) => connect(e.target.checked)}
              />{" "}
              本计划使用公开来源
            </label>
            {network && (
              <>
                <label>
                  允许检索的公开主题
                  <input
                    className={field}
                    required
                    name="public_query"
                    maxLength={160}
                  />
                </label>
                <label>
                  补充公开链接（可选）
                  <textarea
                    className={field}
                    name="urls"
                    rows={2}
                    placeholder="每行一个 HTTPS 链接，最多 8 个"
                  />
                </label>
              </>
            )}
          </ResearchPolicy>
        )}
        <label>
          交付方式
          <select
            name="delivery"
            className={field}
            value={delivery}
            onChange={(e) => {
              choose(e.target.value);
              if (e.target.value === "followup") {
                connect(false);
                if (frequency === "once") change("manual");
              }
            }}
          >
            {Object.entries(deliveries).map(
              ([key, label]) =>
                (key !== "report" || project) &&
                (key !== "followup" || available) && (
                  <option key={key} value={key}>
                    {label}
                  </option>
                ),
            )}
          </select>
        </label>
        {followup && (
          <>
            <label>
              什么变化值得提醒
              <textarea
                className={field}
                name="criteria"
                required
                maxLength={1000}
                rows={2}
                placeholder="例如，稳定版支持离线识别中文表格时提醒我"
              />
            </label>
            <label>
              上次判断（可选）
              <textarea
                className={field}
                name="prior_decision"
                maxLength={1000}
                rows={2}
                placeholder="当时为什么没有采用这个方案？"
              />
            </label>
            <label>
              <input type="checkbox" name="calendar_review" /> 按计划时区复核日期条件
            </label>
            <small>
              例如，在截止日前三天提醒我。跨日后首次检查即使资料未变也会调用模型，可能产生额外费用。不会增加触发次数。
            </small>
            <p className="text-[var(--ink-soft)]">
              {network
                ? "搜索只使用填写的公开主题。请勿在主题或链接中包含私人信息。"
                : "仅检查勾选的本地资料。"}
              建议仅本人可见，不代为执行。
            </p>
          </>
        )}
        {delivery === "report" && (
          <label>
            替换目标（需审批或有效预授权）
            <select required name="target" className={field} defaultValue="">
              <option value="">请选择已有的 .md 报告</option>
              {files
                ?.filter((f) => /\.md$/i.test(f.file_name))
                .map((f) => (
                  <option key={f.id} value={f.id}>
                    {f.file_name} · {f.id.slice(0, 8)}
                  </option>
                ))}
            </select>
            <small>
              缺少目标时，请先在工作区上传 Markdown 文件。目标不能同时用作输入。
            </small>
          </label>
        )}
        <div className={frequency === "weekly" ? "grid grid-cols-2 gap-3" : ""}>
          <label>
            执行频率
            <select
              className={field}
              value={frequency}
              onChange={(e) => change(e.target.value as Frequency)}
            >
              {Object.entries(frequencies)
                .filter(([id]) => !followup || id !== "once")
                .map(([id, label]) => (
                  <option key={id} value={id}>
                    {label}
                  </option>
                ))}
            </select>
          </label>
          {frequency === "weekly" && (
            <label>
              星期
              <select className={field} name="weekday">
                {days.map((day, i) => (
                  <option key={day} value={i}>
                    {day}
                  </option>
                ))}
              </select>
            </label>
          )}
        </div>
        {frequency === "once" ? (
          <label>
            执行日期与时间（北京时间 UTC+08:00）
            <input
              className={field}
              required
              type="datetime-local"
              name="once"
            />
          </label>
        ) : (
          (frequency !== "manual" || followup) && (
            <div className={frequency === "manual" ? "" : "grid grid-cols-[minmax(0,1fr)_auto] gap-3"}>
              <label>
                时区（IANA）
                <input
                  className={field}
                  required
                  name="timezone"
                  list="schedule-zones"
                  defaultValue="Asia/Shanghai"
                />
                <datalist id="schedule-zones">
                  {zones.map((zone) => (
                    <option value={zone} key={zone} />
                  ))}
                </datalist>
              </label>
              {frequency !== "manual" && (
                <label>
                  执行时间
                  <input
                    className={field}
                    type="time"
                    name="at"
                    required
                    defaultValue="09:00"
                  />
                </label>
              )}
            </div>
          )
        )}
        <div className="sticky -bottom-5 grid gap-2 bg-[var(--modal-bg)] pt-3 pb-4">
          {error && (
            <p className="text-[var(--danger-text)]" role="alert">
              {error}
            </p>
          )}
          <button disabled={busy || tooLong} className="primary-action rounded-xl p-3 disabled:opacity-50">
            {busy ? "正在保存…" : "保存草稿并预览"}
          </button>
          <small>保存后需在任务中心确认才会生效。</small>
        </div>
      </form>
    </dialog>
  );
}
