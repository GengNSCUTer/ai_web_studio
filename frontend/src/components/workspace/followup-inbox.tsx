"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { request, time } from "@/lib/assistant";
import type { Plan } from "@/lib/schedules";
import { query, taskLink } from "@/lib/workspace";

type Inbox = {
  items: {
    task_id: string;
    title: string;
    run_id: string;
    created_at: string;
    reason: string;
  }[];
  next_cursor: string | null;
};

export function FollowupInbox({
  project,
  plans,
}: {
  project: string;
  plans: Plan[];
}) {
  const [page, show] = useState<Inbox | null>();
  const [cursor, move] = useState<string>();
  const [attempt, refresh] = useState(0);
  useEffect(() => {
    function reload() {
      move(undefined);
      refresh((n) => n + 1);
    }
    window.addEventListener("focus", reload);
    return () => window.removeEventListener("focus", reload);
  }, []);
  // 工作区的“刷新”会重新获取计划列表，此时也要复核待看建议的权限。
  useEffect(() => {
    let stale = false;
    void request<Inbox>(
      "workspace/followups?" + query({ project_id: project, cursor }),
    )
      .then((result) => {
        if (!stale) show(result);
      })
      .catch(() => {
        if (!stale) show(null);
      });
    return () => {
      stale = true;
    };
  }, [project, plans, cursor, attempt]);
  return (
    <section className="card" aria-label="待看建议">
      <h3>待看建议</h3>
      {page === undefined && <p>正在核对建议…</p>}
      {page === null && <p role="alert">待看建议读取失败，请刷新后再试。</p>}
      {page && !page.items.length && <p>当前工作区暂无待看建议。</p>}
      {page?.items.map((item) => (
        <Link
          className="entry block"
          key={item.run_id}
          href={taskLink("schedules", project, {
            schedule: item.task_id,
            run: item.run_id,
          })}
        >
          <div className="row">
            <strong>{item.title}</strong>
            <small>{time(item.created_at)}</small>
          </div>
          <p>{item.reason}</p>
          <span className="text-[var(--green)]">查看建议与原文 →</span>
        </Link>
      ))}
      {(cursor || page?.next_cursor) && (
        <div className="tools">
          {cursor && (
            <button onClick={() => move(undefined)}>返回最新建议</button>
          )}
          {page?.next_cursor && (
            <button onClick={() => move(page.next_cursor || undefined)}>
              更早的建议 →
            </button>
          )}
        </div>
      )}
    </section>
  );
}
