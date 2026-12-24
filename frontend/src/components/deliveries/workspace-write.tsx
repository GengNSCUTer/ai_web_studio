"use client";
import { useState } from "react";
import { request } from "@/lib/assistant";
import { decideApproval, previewApproval } from "@/lib/approval";
import { receiptStatus, type Artifact, type Receipt } from "@/lib/deliveries";
import { useFiles } from "../assistant/tasks";

const link =
  "font-medium text-[var(--accent-strong)] hover:underline disabled:opacity-50";
const labels: Record<Receipt["status"], string> = {
  pending: "待审批",
  verified: "写回已核验",
  expired: "审批已过期",
  rejected: "已拒绝",
  conflict: "版本冲突",
  unverified: "写回证据不足",
};
type Target = { file_id: string; file_name: string; revision_id: string };
type Execute = (op: () => Promise<unknown>) => Promise<void>;
function Replace({ item, execute }: { item: Artifact; execute: Execute }) {
  const files = useFiles(item.project_id || "");
  const [id, choose] = useState("");
  const [target, set] = useState<Target>();
  const [error, fail] = useState("");
  const [loading, lock] = useState(false);
  const path = "artifacts/" + encodeURIComponent(item.artifact_id);
  const eligible = files?.filter(
    (f) =>
      (!item.report_file_id || f.id === item.report_file_id) &&
      /\.(md|txt)$/i.test(f.file_name),
  );
  async function baseline() {
    lock(true);
    fail("");
    try {
      const base = await request<Target>(path + "/workspace-target", {
        target_file_id: id,
      });
      if (base.file_id !== id || !base.revision_id)
        throw Error("目标版本无法确认。");
      set(base);
    } catch (e) {
      fail(e instanceof Error ? e.message : "无法读取修订");
    } finally {
      lock(false);
    }
  }
  return (
    <div className="grid min-w-0 gap-2">
      <label>
        {item.report_file_id
          ? "仅替换计划指定的报告"
          : "替换同一工作区中的文本文件"}
        <select
          disabled={loading}
          className="mt-1 w-full min-w-0 rounded-lg border border-[var(--control-border)] bg-[var(--control-bg)] p-2"
          value={id}
          onChange={(e) => {
            set(undefined);
            fail("");
            choose(e.target.value);
          }}
        >
          <option value="">
            {files === null
              ? "无法读取工作区文件"
              : !files
                ? "读取中…"
                : eligible?.length
                  ? "选择 .md 或 .txt 文件"
                  : "暂无可用文本文件"}
          </option>
          {eligible?.map((f) => (
            <option key={f.id} value={f.id}>
              {f.file_name} · {f.id}
            </option>
          ))}
        </select>
      </label>
      {error && <p role="alert">{error}</p>}
      {id &&
        (!target ? (
          <button
            type="button"
            className={link + " justify-self-start"}
            disabled={loading}
            onClick={baseline}
          >
            核对当前版本
          </button>
        ) : (
          <>
            <p>基准修订 · {target.revision_id}</p>
            <button
              type="button"
              className={link + " justify-self-start"}
              onClick={() =>
                execute(() =>
                  request(path + "/workspace-replace", {
                    target_file_id: id,
                    expected_revision_id: target.revision_id,
                  }),
                )
              }
            >
              生成替换预览
            </button>
          </>
        ))}
    </div>
  );
}
function Approval({
  item,
  entry,
  execute,
}: {
  item: Artifact;
  entry: Receipt;
  execute: Execute;
}) {
  const [preview, set] = useState<string>();
  const [problem, fail] = useState("");
  const [loading, lock] = useState(false);
  async function check() {
    lock(true);
    fail("");
    try {
      const { approval, draft } = await previewApproval(
        entry.agent_run_id,
        item.project_id,
        entry.approval_id,
      );
      if (entry.mode === "replace") {
        if (
          !draft?.diff_text ||
          draft.base_revision_id !== entry.base_revision_id ||
          draft.project_file_id !== entry.file_id
        )
          throw Error("目标或基准版本不匹配，请重新核验。");
        set(draft.diff_text);
      } else if (
        entry.mode === "create" &&
        approval.action === "agent.artifacts.save_to_workspace"
      )
        set("将在此工作区创建独立文件。请先下载核对附件，或查看正文。");
      else throw Error("审批操作与记录不符。");
    } catch (e) {
      fail(e instanceof Error ? e.message : "无法读取审批");
    } finally {
      lock(false);
    }
  }
  function decide(approve: boolean) {
    if (
      approve &&
      !confirm(
        entry.mode === "create"
          ? "确认按预览新建工作区文件？"
          : "确认只按所示差异替换指定文件？",
      )
    )
      return;
    void execute(() => decideApproval(entry.approval_id, approve));
  }
  return (
    <div className="grid min-w-0 gap-2">
      {!preview ? (
        <button
          type="button"
          disabled={loading}
          className={link + " justify-self-start"}
          onClick={check}
        >
          查看审批预览
        </button>
      ) : (
        <>
          <pre className="max-h-72 overflow-auto whitespace-pre-wrap rounded-lg bg-[var(--control-bg)] p-3 [overflow-wrap:anywhere]">
            {preview}
          </pre>
          <div className="flex flex-wrap items-center gap-4">
            <button type="button" className={link} onClick={() => decide(true)}>
              仅批准本次{entry.mode === "create" ? "新建" : "替换"}
            </button>
            <button type="button" onClick={() => decide(false)}>
              拒绝
            </button>
          </div>
        </>
      )}
      {problem && <p role="alert">{problem}</p>}
    </div>
  );
}
export function WorkspaceWrite({
  item,
  execute,
}: {
  item: Artifact;
  execute: Execute;
}) {
  const [replace, open] = useState(false);
  const ready = item.status === "available" && !!item.project_id;
  const pending = item.deliveries.some((e) => e.status === "pending");
  const saved = item.deliveries.some(
    (e) => e.mode === "create" && e.status === "verified",
  );
  return (
    <>
      {item.deliveries.map((entry) => {
        const status =
          !ready && entry.status === "verified"
            ? "unverified"
            : receiptStatus(entry);
        return (
          <section
            key={entry.approval_id}
            className="grid min-w-0 grid-cols-1 gap-1 rounded-lg border border-[var(--control-border)] p-3"
          >
            <strong
              className={
                ["unverified", "conflict"].includes(status)
                  ? "text-[var(--danger-text)]"
                  : ""
              }
            >
              {entry.mode === "create" ? "新建" : "替换"} ·{" "}
              {entry.file_name || item.file_name || "文件名待核实"} ·{" "}
              {labels[status] || "待核验"}
            </strong>
            {entry.file_id && <p>目标文件 · {entry.file_id}</p>}
            {entry.base_revision_id && (
              <p>基准修订 · {entry.base_revision_id}</p>
            )}
            {entry.revision_id && <p>写入修订 · {entry.revision_id}</p>}
            {entry.reason && <p>{entry.reason}</p>}
            {ready && status === "pending" && (
              <Approval item={item} entry={entry} execute={execute} />
            )}
            {status === "verified" && item.project_id && entry.file_id && (
              <a
                href={
                  "/api/backend/projects/" +
                  encodeURIComponent(item.project_id) +
                  "/files/" +
                  encodeURIComponent(entry.file_id) +
                  "/download"
                }
                download
                className={link}
              >
                下载工作区当前文件
              </a>
            )}
          </section>
        );
      })}
      {ready && !pending && (item.can_create || item.can_replace) && (
        <div className="flex flex-wrap items-center gap-4">
          {item.can_create && !saved && (
            <button
              type="button"
              className={link}
              onClick={() =>
                execute(() =>
                  request(
                    "artifacts/" +
                      encodeURIComponent(item.artifact_id) +
                      "/workspace-save",
                    {},
                  ),
                )
              }
            >
              申请新建工作区文件
            </button>
          )}
          {item.can_replace && (
            <button
              type="button"
              className={link}
              onClick={() => open(!replace)}
            >
              {replace ? "收起替换选项" : "替换已有文件"}
            </button>
          )}
        </div>
      )}
      {ready && replace && !pending && item.can_replace && (
        <Replace item={item} execute={execute} />
      )}
    </>
  );
}
