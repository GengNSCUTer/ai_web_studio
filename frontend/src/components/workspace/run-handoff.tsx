"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { request, RequestError } from "@/lib/assistant";
import type { ChatRunSnapshot } from "@/lib/chat-run-events";
import { taskLink } from "@/lib/workspace";
import { finishHandoff, handoffKey, reserveHandoff } from "@/lib/handoff-request";

type FileRef = { id: string; name: string };
type Preview = {
  project_id: string;
  goal: string;
  files: FileRef[];
  pending_files: FileRef[];
};

function fileList(value: unknown): value is FileRef[] {
  return Array.isArray(value) && value.every((file) =>
    typeof file?.id === "string" && file.id && typeof file.name === "string" && file.name);
}

function Files({ label, files }: { label: string; files: FileRef[] }) {
  return (
    <div>
      <p className="meta">{label}</p>
      <ul className="mt-1 flex flex-wrap gap-2">
        {files.map((file) => (
          <li className="rounded-lg bg-[var(--soft-bg)] px-2 py-1" key={file.id}>{file.name}</li>
        ))}
        {!files.length && <li>无</li>}
      </ul>
    </div>
  );
}

export function RunHandoff({ run, project }: { run: string; project: string }) {
  const [preview, setPreview] = useState<Preview & { key: string; pending: string | null }>();
  const [created, setCreated] = useState<ChatRunSnapshot>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const active = useRef<AbortController | null>(null);
  useEffect(() => () => active.current?.abort(), []);

  async function submit(action: "preview" | "confirm" | "separate") {
    const confirm = action !== "preview";
    if (active.current || created || (confirm && !preview)) return;
    if (action === "separate" && !window.confirm("上次请求可能已创建任务。确定另开一个会话并承担额外模型费用吗？")) return;
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setError("");
    const path = "chat/runs/" + encodeURIComponent(run) + "/handoff";
    try {
      const account = await fetch("/api/session/me", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(20000)]),
      });
      const user = account.ok && await account.json();
      if (!user?.id || typeof user.id !== "string" || (preview && preview.key !== handoffKey(user.id, project, run))) {
        setPreview(undefined);
        setError("登录状态已变化，请刷新后核对账号。");
        return;
      }
      const key = handoffKey(user.id, project, run);
      if (!confirm || !preview) {
        const data = await request<Preview>(path, undefined, "GET", controller.signal);
        if (data.project_id !== project || typeof data.goal !== "string" || !data.goal ||
            !fileList(data.files) || !data.files.length || !fileList(data.pending_files)) {
          setError("续办范围已变化，请刷新运行记录。");
          return;
        }
        try {
          setPreview({ ...data, key, pending: sessionStorage.getItem(key) });
        } catch {
          setError("无法读取标签页存储，请允许存储并核对已有任务后再试。");
        }
        return;
      }
      let requestId: string;
      try {
        requestId = reserveHandoff(key, preview.pending, action === "separate");
      } catch {
        setPreview(undefined);
        setError("无法核对或保存续办请求，本次未提交。请检查标签页存储和已有任务后重试。");
        return;
      }
      setPreview({ ...preview, pending: requestId });
      const result = await request<ChatRunSnapshot>(
        path,
        { confirmed: true, client_request_id: requestId },
        "POST",
        controller.signal,
      );
      if (!result?.id || !result.conversation_id || result.id === run)
        throw Error("未能确认新任务，请重试以核对结果。");
      if (controller.signal.aborted) return;
      setCreated(result);
      try {
        finishHandoff(key, requestId);
      } catch {
        setError("已创建任务，但未能清除重试标识。请通过下方链接查看。");
      }
    } catch (e) {
      if (controller.signal.aborted) return;
      if (e instanceof RequestError && [401, 403, 404, 409].includes(e.status)) {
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
        {error && <span role="alert">{error}</span>}
        <Link href={"/chat?conversation=" + encodeURIComponent(created.conversation_id)}>打开新会话 →</Link>
        <Link href={taskLink("runs", project, { source: "chat", run: created.id })}>查看新运行 →</Link>
      </div>
    );

  return (
    <section aria-label="续办文件任务" className="mt-3 grid gap-2 [overflow-wrap:anywhere]">
      {!preview ? (
        <button type="button" disabled={busy} onClick={() => submit("preview")}
          className="justify-self-start rounded-xl border border-[var(--control-border)] px-4 py-2 font-medium text-[var(--accent-strong)]">
          {busy ? "正在核对…" : "在新会话中继续"}
        </button>
      ) : (
        <div className="grid gap-3 rounded-xl border border-[var(--control-border)] p-4">
          <h3 className="font-semibold">确认在新会话中继续</h3>
          <p className="max-h-40 overflow-auto whitespace-pre-wrap">{preview.goal}</p>
          <Files label="先复核已读文件" files={preview.files} />
          <Files label="待补读文件" files={preview.pending_files} />
          <p className="text-[var(--ink-soft)]">
            仅读取上述工作区文件，原目标中明确排除的文件不会读取。不继承原会话的聊天记录和授权。确认后会调用模型，可能产生费用。
          </p>
          {preview.pending && !busy && (
            <p>上次创建结果尚未确认。重试会沿用同一请求，若已创建将返回已有任务。</p>
          )}
          <div className="flex flex-wrap items-center gap-3">
            <button type="button" disabled={busy} onClick={() => submit("confirm")}
              className="rounded-xl bg-[var(--accent-strong)] px-4 py-2 font-medium text-white disabled:opacity-60">
              {busy ? "正在创建…" : preview.pending ? "重试确认" : "确认并开始"}
            </button>
            {preview.pending && !busy && (
              <button type="button" className="px-3 py-2" onClick={() => submit("separate")}>另开一个会话</button>
            )}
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
