"use client";

import { useEffect, useRef, useState } from "react";
import { request } from "@/lib/assistant";
import { chatRunFailureMessage } from "@/lib/chat-run-events";
import { describe, mergePage, type TimelinePage } from "./run-timeline-data";

const recordedAt = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});

function marker(type: string) {
  if (["succeeded", "tool_succeeded", "repair_repaired"].includes(type))
    return "bg-[var(--success-text)]";
  if (["waiting_tool", "retry_empty", "retry_busy", "repair_scheduled"].includes(type))
    return "bg-[var(--accent-strong)]";
  if (["failed", "expired", "interrupted", "tool_call_error", "tool_call_timeout", "repair_exhausted"].includes(type))
    return "bg-[var(--danger-text)]";
  return "bg-[var(--ink-muted)]";
}

export function RunTimeline({ run, latest }: { run: string; latest: number }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const [page, setPage] = useState<TimelinePage>();
  const active = useRef<AbortController | null>(null);
  useEffect(() => () => active.current?.abort(), []);

  async function load(after = 0) {
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setError(false);
    if (!after) setPage(undefined);
    try {
      const result = await request<TimelinePage>(
        `chat/runs/${encodeURIComponent(run)}/timeline?after=${after}`,
        undefined,
        "GET",
        controller.signal,
      );
      if (!controller.signal.aborted) setPage(mergePage(page, result, after));
    } catch {
      if (!controller.signal.aborted) {
        setPage(undefined);
        setError(true);
      }
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  const next = page?.next_after ?? (page && latest > page.last_event_id ? page.last_event_id : null);
  const action = "font-medium text-[var(--accent-strong)] hover:underline disabled:opacity-50";
  return (
    <div className="mt-2">
      <div className="flex items-center gap-4">
        <button
          type="button"
          className={action}
          aria-expanded={open}
          onClick={() => {
            if (open) {
              active.current?.abort();
              setPage(undefined);
            } else void load();
            setOpen(!open);
          }}
        >
          {open ? "收起运行轨迹" : "运行轨迹"}
        </button>
        {open && (
          <button type="button" disabled={busy} className={action} onClick={() => load()}>
            刷新轨迹
          </button>
        )}
      </div>
      {open && (
        <section aria-label="运行轨迹" aria-busy={busy} className="mt-2 grid gap-2 rounded-xl bg-[var(--soft-bg)] p-3">
          <p className="meta">只读查看，不会重新执行。仅显示关键节点，编号可能不连续。记录时间为北京时间，批量写入时可能晚于实际执行。</p>
          {error && <p role="alert">无法读取轨迹，请刷新或检查访问权限。</p>}
          {page && page.pruned_through > 0 && (
            <p>编号 {page.pruned_through} 及以前的记录已清理，轨迹不完整。</p>
          )}
          {page && !page.items.length && <p>当前范围暂无可显示的节点。</p>}
          {page && page.items.length > 0 && (
            <ol className="max-h-[38dvh] overflow-auto [overflow-wrap:anywhere]">
              {page.items.map((item) => (
                <li
                  key={item.sequence}
                  className="relative grid gap-x-3 pb-2 pl-5 last:pb-0 before:absolute before:top-2.5 before:-bottom-2.5 before:left-1 before:w-px before:bg-[var(--control-border)] last:before:hidden sm:grid-cols-[10rem_1fr]"
                >
                  <span aria-hidden className={"absolute top-1.5 left-px size-2 rounded-full " + marker(item.type)} />
                  <span className="meta tabular-nums">
                    #{item.sequence} · <time dateTime={item.created_at}>{recordedAt.format(new Date(item.created_at))}</time>
                  </span>
                  <span>
                    {describe(item)}
                    {item.error_code && <span className="ml-2 text-[var(--ink-soft)]">{chatRunFailureMessage(item.error_code)}</span>}
                  </span>
                </li>
              ))}
            </ol>
          )}
          {busy && <p role="status">读取轨迹…</p>}
          {next !== null && (
            <button type="button" className={action + " justify-self-start"} disabled={busy} onClick={() => load(next)}>
              {page?.next_after == null ? "查看新事件" : "加载后续节点"}
            </button>
          )}
        </section>
      )}
    </div>
  );
}
