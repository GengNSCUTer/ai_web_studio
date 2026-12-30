"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { request, RequestError } from "@/lib/assistant";
import type { ChatRunSnapshot } from "@/lib/chat-run-events";
import { taskLink } from "@/lib/workspace";

type Preview = {
  project_id: string;
  goal: string;
  files: { id: string; name: string }[];
};

export function RunHandoff({ run, project }: { run: string; project: string }) {
  const [preview, setPreview] = useState<Preview>();
  const [created, setCreated] = useState<ChatRunSnapshot>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const active = useRef<AbortController | null>(null);
  const requestId = useRef("");
  useEffect(() => () => active.current?.abort(), []);

  async function submit(confirm: boolean) {
    if (active.current || created || (confirm && !preview)) return;
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setError("");
    const path = "chat/runs/" + encodeURIComponent(run) + "/handoff";
    try {
      if (!confirm) {
        const data = await request<Preview>(path, undefined, "GET", controller.signal);
        if (data.project_id !== project || !data.goal || !data.files?.length)
          throw Error("续办范围已变化，请刷新运行记录。");
        setPreview(data);
        return;
      }
      // 响应丢失时，重复提交同一确认只能找回原先创建的运行。
      requestId.current ||= crypto.randomUUID();
      const result = await request<ChatRunSnapshot>(
        path,
        { confirmed: true, client_request_id: requestId.current },
        "POST",
        controller.signal,
      );
      if (!result?.id || !result.conversation_id || result.id === run)
        throw Error("未能确认新任务，请重试以核对结果。");
      setCreated(result);
    } catch (e) {
      if (controller.signal.aborted) return;
      if (e instanceof RequestError && [404, 409].includes(e.status)) {
        setPreview(undefined);
        setError("原任务、文件版本或权限已变化，请返回工作区核对。");
      } else {
        setError(e instanceof RequestError ? e.message : confirm
          ? "尚未确认创建结果，请重试以核对同一次请求。"
          : "暂时无法核对任务，请重试。");
      }
    } finally {
      active.current = null;
      setBusy(false);
    }
  }

  if (created)
    return (
      <div className="run-links my-3">
        <span role="status" className="text-[var(--ink-strong)]">已创建续办任务</span>
        <Link href={"/chat?conversation=" + encodeURIComponent(created.conversation_id)}>打开新会话 →</Link>
        <Link href={taskLink("runs", project, { source: "chat", run: created.id })}>查看新运行 →</Link>
      </div>
    );

  return (
    <section aria-label="续办文件任务" className="mt-3 grid gap-2">
      {!preview ? (
        <button type="button" disabled={busy} onClick={() => submit(false)}
          className="justify-self-start rounded-xl border border-[var(--control-border)] px-4 py-2 font-medium text-[var(--accent-strong)]">
          {busy ? "正在核对…" : "在新会话中继续"}
        </button>
      ) : (
        <div className="grid gap-3 rounded-xl border border-[var(--control-border)] p-4">
          <h3 className="font-semibold">确认在新会话中继续</h3>
          <p className="max-h-40 overflow-auto whitespace-pre-wrap">{preview.goal}</p>
          <div>
            <p className="meta">将先复核已读文件</p>
            <ul className="mt-1 flex flex-wrap gap-2">
              {preview.files.map((file) => (
                <li className="rounded-lg bg-[var(--soft-bg)] px-2 py-1" key={file.id}>{file.name}</li>
              ))}
            </ul>
          </div>
          <p className="text-[var(--ink-soft)]">
            只读核对原目标中的工作区文件，不继承原会话的聊天记录和授权。确认后会调用模型，可能产生费用。
          </p>
          <div className="flex flex-wrap items-center gap-3">
            <button type="button" disabled={busy} onClick={() => submit(true)}
              className="rounded-xl bg-[var(--accent-strong)] px-4 py-2 font-medium text-white disabled:opacity-60">
              {busy ? "正在创建…" : error ? "重试确认" : "确认并开始"}
            </button>
            <button type="button" disabled={busy} className="px-3 py-2" onClick={() => {
              setPreview(undefined);
              setError("");
            }}>取消</button>
          </div>
        </div>
      )}
      {error && <p className="rounded-lg p-2" role="alert">{error}</p>}
    </section>
  );
}
