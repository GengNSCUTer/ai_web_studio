"use client";

import { useEffect, useRef, useState } from "react";
import { request } from "@/lib/assistant";

type Cursor = { created_at: string; message_id: string };
type Hit = Cursor & { conversation_id: string; excerpt: string };
type Page = { items: Hit[]; next_cursor: Cursor | null };
type Props = {
  project: string;
  name: string;
  english: boolean;
  onOpen: (conversation: string, message: string) => void;
};

export function QuestionSearch({ project, name, english, onOpen }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const pending = useRef<AbortController | null>(null);
  const [keyword, edit] = useState("");
  const [page, show] = useState<Page | null>(null);
  const [busy, wait] = useState(false);
  const [failed, fail] = useState(false);
  const label = english ? "Find my sent questions" : "查找已发问题";

  useEffect(() => () => pending.current?.abort(), []);

  function reset(value: string) {
    pending.current?.abort();
    edit(value);
    show(null);
    wait(false);
    fail(false);
  }

  async function search(cursor?: Cursor) {
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    wait(true);
    fail(false);
    try {
      const result = await request<Page>("conversations/search-questions", {
        project_id: project, keyword: keyword.trim(), cursor,
      }, "POST", controller.signal);
      if (!controller.signal.aborted) show(result);
    } catch {
      if (!controller.signal.aborted) fail(true);
    } finally {
      if (!controller.signal.aborted) wait(false);
    }
  }

  return (
    <>
      <button type="button" onClick={() => dialog.current?.showModal()}
        className="rounded-lg px-2 py-1 text-xs text-white/80 hover:bg-white/10">
        {label}
      </button>
      <dialog ref={dialog} aria-label={label} onClose={() => reset("")}
        className="m-auto max-h-[85dvh] w-[min(34rem,94vw)] rounded-2xl bg-[var(--modal-bg)] p-4 text-sm text-[var(--ink-strong)] backdrop:bg-black/40">
        <div className="mb-2 flex justify-between gap-3">
          <h2 className="truncate font-semibold">{label} · {name}</h2>
          <button type="button" className="shrink-0" onClick={() => dialog.current?.close()}>
            {english ? "Close" : "关闭"}
          </button>
        </div>
        <p className="mb-3 text-xs text-[var(--ink-muted)]">
          {english ? "Exact text in your questions in this workspace. Select a result to open the original."
            : "只查本工作区内你发过的普通问题，按原文匹配。点击结果定位到原消息。"}
        </p>
        <form className="flex gap-2" onSubmit={(event) => {
          event.preventDefault();
          if (keyword.trim() && !busy) void search();
        }}>
          <input className="min-w-0 flex-1 rounded-lg border bg-[var(--control-bg)] p-2"
            aria-label={english ? "Question text" : "问题关键词"} autoComplete="off"
            placeholder={english ? "Enter a keyword" : "输入问题中的关键词"}
            value={keyword} maxLength={80} onChange={(event) => reset(event.target.value)} />
          <button className="primary-action rounded-lg px-3 disabled:opacity-50" disabled={!keyword.trim() || busy}>
            {english ? "Search" : "搜索"}
          </button>
        </form>
        <div aria-live="polite" className="mt-2">
          {busy && (english ? "Searching…" : "正在查找…")}
          {failed && (english ? "Search failed. Try again." : "搜索失败，请重试。")}
          {page && !busy && !failed && !page.items.length &&
            (english ? "No matches in this batch." : "这批问题中没有匹配项。")}
        </div>
        {page?.items.map(hit => (
          <button key={hit.message_id} type="button" disabled={busy}
            className="block w-full break-all rounded-lg border-b border-[var(--control-border)] p-3 text-left hover:bg-[var(--soft-bg)]"
            onClick={() => {
              dialog.current?.close();
              onOpen(hit.conversation_id, hit.message_id);
            }}>
            <time className="block text-xs text-[var(--ink-soft)]" dateTime={hit.created_at}>
              {new Date(hit.created_at).toLocaleString(english ? "en-US" : "zh-CN", {
                dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Shanghai",
              })}
            </time>
            {hit.excerpt}
          </button>
        ))}
        {page?.next_cursor && (
          <button className="mt-2 p-2 text-[var(--accent-strong)]" type="button" disabled={busy}
            onClick={() => void search(page.next_cursor ?? undefined)}>
            {english ? "Search older questions →" : "继续查更早的问题 →"}
          </button>
        )}
      </dialog>
    </>
  );
}
