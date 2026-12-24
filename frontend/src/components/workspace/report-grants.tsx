"use client";
import { useEffect, useState, type FormEvent } from "react";
import { request, time } from "@/lib/assistant";
import { grantState, type Grant, type Plan } from "@/lib/schedules";
export function ReportGrants({ plan, file }: { plan: Plan; file?: string }) {
  const path = "workspace/schedules/" + encodeURIComponent(plan.id) + "/grants";
  const [grants, set] = useState<Grant[]>();
  const [error, fail] = useState("");
  const [notice, tell] = useState("");
  const [busy, lock] = useState(false);
  const [version, reload] = useState(0);
  const [now, tick] = useState(0);
  useEffect(() => {
    let stale = false;
    void request<Grant[]>(path)
      .then((rows) => {
        if (stale) return;
        tick(Date.now());
        set(rows);
      })
      .catch(() => {
        if (!stale) fail("授权读取失败，请刷新后再核对状态。");
      });
    const timer = setInterval(() => tick(Date.now()), 15000);
    return () => {
      stale = true;
      clearInterval(timer);
    };
  }, [path, version]);
  async function act(url: string, payload: object, message: string) {
    if (busy) return;
    lock(true);
    fail("");
    tell("");
    try {
      await request(url, payload);
      tell(message);
    } catch (e) {
      fail(e instanceof Error ? e.message : "更改结果未知，请先核对授权。");
    } finally {
      set(undefined);
      reload((v) => v + 1);
      lock(false);
    }
  }
  function issue(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const max_uses = Number(data.get("uses"));
    const expiry = new Date(String(data.get("expiry")));
    if (
      !(expiry.getTime() > Date.now()) ||
      expiry.getTime() > Date.now() + 365 * 86400000
    ) {
      fail("请选择未来 365 天内的截止时间。");
      return;
    }
    if (
      !confirm(
        "允许此计划在 " +
          expiry.toLocaleString() +
          " 前替换「" +
          file +
          "」最多 " +
          max_uses +
          " 次？仅限本人接收，符合条件时不再逐次确认。",
      )
    )
      return;
    void act(
      path,
      {
        action: "report.replace",
        resource_id: plan.report_file_id,
        recipient: "self",
        max_uses,
        expires_at: expiry.toISOString(),
      },
      "已创建定向预授权。",
    );
  }
  return (
    <div className="grid min-w-0 gap-2 rounded-xl bg-[var(--soft-bg)] p-3">
      <strong>报告替换授权</strong>
      {notice && <p role="status">{notice}</p>}
      {error && <p role="alert">{error}</p>}
      {grants?.length === 0 && <p>暂无预授权。写回前将请求单次审批。</p>}
      {grants?.map((g) => (
        <div
          key={g.id}
          className="flex flex-wrap items-center justify-between gap-2"
        >
          <span>
            {grantState(g, now)} · 已用 {g.used}/{g.max_uses} 次 · 截止{" "}
            {time(g.expires_at)}
            <small>
              替换 ·{" "}
              {g.resource_id === plan.report_file_id && file
                ? file
                : g.resource_id}{" "}
              · 仅本人
            </small>
          </span>
          {grantState(g, now) === "有效" && (
            <button
              disabled={busy}
              onClick={() => {
                if (confirm("撤销此授权？后续写回需要重新核验权限。"))
                  void act(
                    path + "/" + encodeURIComponent(g.id) + "/revoke",
                    {},
                    "已撤销预授权。",
                  );
              }}
            >
              撤销授权
            </button>
          )}
        </div>
      ))}
      {plan.status === "active" &&
        file &&
        grants &&
        !grants.some((g) => grantState(g, now) === "有效") && (
          <details>
            <summary className="cursor-pointer">添加定向预授权</summary>
            <form
              className="mt-2 grid min-w-0 grid-cols-1 gap-2"
              onSubmit={issue}
            >
              <p>
                仅允许本计划向本人交付，替换「{file}
                」。缺失来源或权限变更时可能停止写入。
              </p>
              <label>
                最多替换次数
                <input
                  name="uses"
                  required
                  type="number"
                  min={1}
                  max={100}
                  defaultValue="1"
                />
              </label>
              <label>
                截止时间（本地时间，最长 365 天）
                <input
                  name="expiry"
                  required
                  type="datetime-local"
                  className="min-w-0 max-w-full"
                />
              </label>
              <button disabled={busy}>确认预授权</button>
            </form>
          </details>
        )}
    </div>
  );
}
