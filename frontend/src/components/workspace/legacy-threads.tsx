"use client";
import { useState, useRef, useEffect } from "react";
import { request, time, statuses } from "@/lib/assistant";

type Thread = {
  thread_id: string;
  title: string;
  updated_at: string;
  can_continue: boolean;
  blocked_reason: string | null;
  gap_count: number;
  conversation_id: string | null;
};
type Entry = {
  id: string;
  role: string;
  content: string;
  gap: boolean;
  run_status: string;
};
type Page<T> = { items: T[]; next_cursor: string | null };
const root = "assistant/threads";

export function LegacyThreads({
  project,
  initialThread,
}: {
  project: string;
  initialThread?: string;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [open, setOpen] = useState(Boolean(initialThread));
  const [thread, select] = useState(initialThread || "");
  useEffect(() => {
    if (open) ref.current?.showModal();
  }, [open]);
  return (
    <>
      <button
        onClick={() => setOpen(true)}
        className="mt-2 rounded-xl py-2 text-sm"
      >
        旧助手对话
      </button>
      <dialog
        ref={ref}
        onClose={() => {
          setOpen(false);
          select("");
        }}
        aria-label="旧助手对话"
        className="m-auto max-h-[86dvh] w-xl rounded-2xl bg-[var(--panel-bg)] p-5 text-sm text-[var(--ink-strong)] backdrop:bg-black/40"
      >
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-lg font-semibold">旧助手对话</h2>
          <button
            className="rounded-xl px-3 py-2"
            onClick={() => ref.current?.close()}
          >
            关闭
          </button>
        </div>
        {open && (
          <History
            key={thread}
            project={project}
            thread={thread}
            select={select}
          />
        )}
      </dialog>
    </>
  );
}
function History({
  project,
  thread,
  select,
}: {
  project: string;
  thread: string;
  select: (id: string) => void;
}) {
  const [attempt, retry] = useState(0);
  const [rows, setRows] = useState<Thread[]>([]);
  const [entries, setEntries] = useState<Entry[]>([]);
  const [meta, setMeta] = useState<Thread>();
  const [cursor, more] = useState("");
  const [next, setNext] = useState<string | null>(null);
  const [busy, setBusy] = useState(true);
  const [error, fail] = useState("");
  const path = "assistant/thread-";
  useEffect(() => {
    let stale = false;
    const params = new URLSearchParams({ limit: "20" });
    if (cursor) params.set("cursor", cursor);
    if (!thread && project) params.set("project_id", project);
    async function load() {
      if (!thread) {
        const data = await request<Page<Thread>>(root + "?" + params);
        if (stale) return;
        setRows((old) => old.concat(data.items));
        setNext(data.next_cursor);
      } else {
        const data = await request<Page<Entry> & { thread: Thread }>(
          path +
            "messages?thread_id=" +
            encodeURIComponent(thread) +
            "&" +
            params,
        );
        if (stale) return;
        setMeta(data.thread);
        setEntries((old) => data.items.concat(old));
        setNext(data.next_cursor);
      }
    }
    void load()
      .catch((e) => {
        if (!stale) fail(e.message);
      })
      .finally(() => {
        if (!stale) setBusy(false);
      });
    return () => {
      stale = true;
    };
  }, [cursor, path, project, thread, attempt]);
  async function resume() {
    setBusy(true);
    fail("");
    try {
      const { conversation_id } = await request<{ conversation_id: string }>(
        path + "continue?thread_id=" + encodeURIComponent(thread),
        {},
      );
      location.assign(
        "/chat?conversation=" + encodeURIComponent(conversation_id),
      );
    } catch (e) {
      fail(e instanceof Error ? e.message : "续聊失败");
      setBusy(false);
    }
  }
  const loadMore = next && (
    <button
      disabled={busy}
      onClick={() => {
        setBusy(true);
        more(next);
      }}
      className="my-2 rounded-lg border p-2"
    >
      {thread ? "更早的消息" : "更多对话"}
    </button>
  );
  return (
    <div className="space-y-3 [overflow-wrap:anywhere]">
      {thread ? (
        <>
          <button onClick={() => select("")}>← 对话列表</button>
          {meta && (
            <>
              <h3 className="font-semibold">{meta.title}</h3>
              <p>
                {meta.blocked_reason ||
                  (meta.gap_count
                    ? "仅导入完整问答，缺失轮次仍可在此查看。"
                    : "续聊会保留原始记录。")}
              </p>
              <button
                className="primary-action rounded-xl px-3 py-2 disabled:opacity-50"
                disabled={busy || !meta.can_continue || !!meta.blocked_reason}
                onClick={resume}
              >
                {meta.conversation_id ? "打开续聊会话" : "在聊天中继续"}
              </button>
            </>
          )}
          {loadMore}
          {entries.map((item) => (
            <div key={item.id} className="rounded-xl bg-[var(--soft-bg)] p-3">
              <small>
                {item.role === "assistant" ? "助手" : "我"} ·{" "}
                {statuses[item.run_status] || item.run_status}
                {item.gap ? " · 记录不完整" : ""}
              </small>
              <p className="mt-1 whitespace-pre-wrap">{item.content}</p>
            </div>
          ))}
        </>
      ) : (
        <>
          {rows.map((t) => (
            <button
              key={t.thread_id}
              className="block w-full rounded-xl p-3 text-left"
              onClick={() => select(t.thread_id)}
            >
              {t.title}
              <small className="block opacity-70">
                {time(t.updated_at)} {t.conversation_id ? "已续聊" : ""}
              </small>
            </button>
          ))}
          {loadMore}
          {!busy && !rows.length && !error && <p>当前范围内暂无旧对话。</p>}
        </>
      )}
      {busy && <p>加载中…</p>}
      {error && (
        <p role="alert">
          {error}{" "}
          {!meta && !rows.length && (
            <button
              onClick={() => {
                fail("");
                setBusy(true);
                retry((n) => n + 1);
              }}
            >
              重试
            </button>
          )}
        </p>
      )}
    </div>
  );
}
