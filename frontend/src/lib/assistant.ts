import type { Evidence } from "./assistant-evidence";
export type Connection = {
  enabled: boolean;
  parallel_analysis?: boolean;
  team_mode?: boolean;
  last_event_id?: number;
};
export type ProjectChoice = { id: string; name: string };
export type Task = {
  handoff?: boolean;
  scheduler?: "workspace" | "legacy";
  conversation_id?: string | null;
  id: string;
  title: string;
  goal: string;
  project_id: string;
  status: string;
  schedule: string;
  at: string | null;
  timezone: string;
  once_at?: string;
  file_ids: string[];
  urls: string[];
  report_file_id: string | null;
  notify_feishu: boolean;
  progress?: string;
  runs?: {
    id: string;
    status: string;
    usage?: {
      model?: string;
      usage?: { input?: number; output?: number; total?: number };
    };
    receipts?: {
      action: string;
      status: string;

      data: Evidence;
    }[];
    summary: string;
    error: string;
    created_at: string;
  }[];
};
export type Grant = {
  id: string;
  task_id: string;
  action: string;
  resource_id: string;
  expires_at: string;
  max_uses: number;
  used: number;
  revoked_at: string | null;
};
export type Letter = {
  project_id?: string | null;
  thread_id?: string | null;
  id: string;
  task_id: string;
  kind: string;
  status: string;
  title: string;
  body: string;
  created_at: string;
};

export class RequestError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

export async function request<T>(
  path: string,
  body?: object,
  method = "POST",
  signal?: AbortSignal,
): Promise<T> {
  const timeout = AbortSignal.timeout(20000);
  const res = await fetch("/api/backend/" + path, {
    cache: "no-store",
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    ...(body && {
      method,
      ...(body instanceof FormData
        ? { body }
        : {
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          }),
    }),
  });
  const data = await res.json().catch(() => null);
  if (!res.ok)
    throw new RequestError(
      typeof data?.detail === "string"
        ? data.detail
        : typeof data?.detail?.message === "string"
          ? data.detail.message
          : res.status === 401
            ? "登录已过期，请刷新页面。"
            : `请求失败（${res.status}），请检查输入后重试。`,
      res.status,
    );
  if (!body && data === null) throw Error("服务暂时不可用，请稍后重试。");
  return data;
}
export const time = (value?: string | null) =>
  value
    ? new Date(value).toLocaleString("zh-CN", {
        timeZone: "Asia/Shanghai",
        month: "numeric",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      })
    : "—";
export const schedules: Record<string, string> = {
  manual: "手动",
  once: "单次",
  daily: "每天",
  weekdays: "周一至周五",
};
export const actions: Record<string, string> = {
  "report.write": "写入报告",
  "feishu.notify": "飞书通知本人",
  "sandbox.script": "运行指定脚本",
};
export const statuses: Record<string, string> = {
  ok: "成功",
  denied: "已拒绝",
  error: "异常",
  expired: "已过期",
  partial: "部分交付",
  ready: "已生成",
  sent: "已发送",
  revoked: "已撤回",
  unknown: "状态未知",
  draft: "待确认草稿",
  approval: "待审批",
  tool: "工具执行中",
  active: "已启用",
  paused: "已暂停",
  pending: "待处理",
  queued: "排队中",
  running: "执行中",
  waiting: "等待中",
  waiting_approval: "待审批",
  succeeded: "成功",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
  canceled: "已取消",
  approved: "已批准",
  rejected: "已拒绝",
  done: "已完成",
  scheduled: "已计划",
  idle: "待运行",
};
export const newKey = () =>
  Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) =>
    n.toString(16).padStart(2, "0"),
  ).join("");

export function handedOff(task?: Task) {
  return task?.handoff === true || task?.scheduler === "workspace";
}

export function canRevokeGuide(letter: Pick<Letter, "kind" | "status">) {
  return letter.kind === "skill" && letter.status === "approved";
}
