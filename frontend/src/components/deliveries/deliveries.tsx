"use client";
import { useEffect, useState } from "react";
import { request } from "@/lib/assistant";
import { reportState, privateFile, type Artifact } from "@/lib/deliveries";
import { ArtifactReader } from "./reader";
import { WorkspaceWrite } from "./workspace-write";

export function useArtifactMessages(
  conversation: string | null,
  latest: string | undefined,
  busy: boolean,
) {
  const [data, set] = useState<{ conversation: string; ids: Set<string> }>();
  const [error, fail] = useState("");
  useEffect(() => {
    if (!conversation || busy || !latest) return;
    let stale = false;
    void request<string[]>(
      "artifacts/message-ids?conversation_id=" +
        encodeURIComponent(conversation),
    )
      .then((ids) => {
        if (!stale) {
          set({ conversation, ids: new Set(ids) });
          fail("");
        }
      })
      .catch(() => {
        if (!stale) fail(conversation);
      });
    return () => {
      stale = true;
    };
  }, [conversation, latest, busy]);
  return {
    ids: data?.conversation === conversation ? data.ids : undefined,
    unavailable: error === conversation,
  };
}

type Props = {
  project: string | null;
  run?: string;
  message?: string;
  expected?: string[];
  collapsed?: boolean;
};
export function Deliveries({
  project,
  run,
  message,
  expected = [],
  collapsed = false,
}: Props) {
  const [open, expand] = useState(!collapsed);
  const [items, set] = useState<Artifact[]>();
  const [error, fail] = useState("");
  const [notice, tell] = useState("");
  const [revision, refresh] = useState(0);
  const [busy, lock] = useState(false);
  const scope = run
    ? "run_id=" + encodeURIComponent(run)
    : "assistant_message_id=" + encodeURIComponent(message || "");
  useEffect(() => {
    if (!open) return;
    let stale = false;
    void request<Artifact[]>("artifacts/deliveries?" + scope)
      .then((rows) => {
        if (
          rows.some(
            (item) =>
              item.project_id !== project ||
              (run && item.run_id !== run) ||
              !Array.isArray(item.deliveries),
          )
        )
          throw Error("交付范围已变化。");
        if (!stale) set(rows);
      })
      .catch(() => {
        if (!stale) fail("无法核验交付记录，请重新读取。");
      });
    return () => {
      stale = true;
    };
  }, [scope, revision, open, project, run]);
  function reload() {
    set(undefined);
    fail("");
    refresh((v) => v + 1);
  }
  async function execute(operation: () => Promise<unknown>) {
    if (busy) return;
    lock(true);
    tell("");
    try {
      await operation();
    } catch (e) {
      tell(e instanceof Error ? e.message : "操作未确认，请核对回执。");
    } finally {
      lock(false);
      reload();
    }
  }
  if (!open)
    return (
      <button
        type="button"
        className="mt-2 text-xs text-[var(--accent-strong)]"
        onClick={() => expand(true)}
      >
        查看本轮成果与交付记录
      </button>
    );
  if (run && items && !items.length && !expected.length && !notice) return null;
  const missing =
    items &&
    ((!run && items.length === 0) ||
      expected.some((id) => !items.some((item) => item.artifact_id === id)));
  return (
    <section
      className="mt-3 grid min-w-0 grid-cols-1 gap-2 text-[13px] leading-5 [overflow-wrap:anywhere]"
      aria-label="成果与交付"
      inert={busy}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <strong>成果与交付</strong>
        <button
          type="button"
          className="text-[var(--accent-strong)]"
          onClick={() => {
            tell("");
            reload();
          }}
        >
          重新核验
        </button>
      </div>
      {notice && <p role="alert">{notice}</p>}
      {error ? (
        <p role="alert">{error}</p>
      ) : !items ? (
        <p>正在核对交付记录…</p>
      ) : (
        <>
          {items[0]?.more_results && <p role="alert">本页仅列出部分成果。</p>}
          {missing && (
            <p role="alert">部分引用已失效或不在当前范围内，无法核验。</p>
          )}
          {items.map((item) => {
            const available = item.status === "available";
            const attachment = item.kind === "attachment";
            const outcome = reportState(item);
            return (
              <section
                key={item.artifact_id}
                className="grid min-w-0 grid-cols-1 gap-2 rounded-xl bg-[var(--soft-bg)] p-3"
              >
                {outcome && (
                  <div
                    role="status"
                    className={
                      "rounded-lg border-l-4 bg-[var(--control-bg)] p-3 " +
                      (outcome === "报告写回已核验"
                        ? "border-emerald-500"
                        : "border-amber-500")
                    }
                  >
                    <strong className="text-sm">{outcome}</strong>
                    {item.gaps?.map((gap, i) => (
                      <p key={i}>{gap}</p>
                    ))}
                    {!!item.gaps?.length && <p>仅生成草稿，未写入工作区。</p>}
                  </div>
                )}
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <strong>
                    {attachment
                      ? "私有附件 · " + (item.file_name || "未命名文件")
                      : "临时分析"}
                  </strong>
                  {attachment && available && item.download_url && (
                    <a
                      className="text-[var(--accent-strong)] hover:underline"
                      href={privateFile(item.artifact_id)}
                      download
                    >
                      下载私有附件
                    </a>
                  )}
                </div>
                <p className="text-[var(--ink-muted)]">
                  引用 · {item.artifact_id}
                  {item.total_chars != null
                    ? " · " + item.total_chars + " 字符"
                    : ""}
                </p>
                {available &&
                  item.reason &&
                  !item.deliveries.some(
                    (receipt) => receipt.status === "verified",
                  ) && <p role="alert">{item.reason}</p>}
                {!available ? (
                  <p role="alert">
                    无法核验 · {item.reason || "引用已失效或缺少读取凭证"}
                  </p>
                ) : (
                  <ArtifactReader
                    item={item}
                    onInvalid={(reason) =>
                      fail("回读失败，已停止使用本次结果。" + reason)
                    }
                  />
                )}
                {attachment && <WorkspaceWrite item={item} execute={execute} />}
              </section>
            );
          })}
        </>
      )}
    </section>
  );
}
