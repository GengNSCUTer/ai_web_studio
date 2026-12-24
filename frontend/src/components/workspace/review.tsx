"use client";
import { useState } from "react";
import { useFeedback } from "./feedback";
import { useRouter } from "next/navigation";
import { request, time, type Letter } from "@/lib/assistant";
import type { Row } from "@/lib/workspace";
import { LetterCard } from "../assistant/letter-card";
import type { Execute } from "../assistant/tasks";

type Job = {
  id: string;
  project_id: string;
  plugin_key: string;
  script_key: string;
  script_arguments: string[];
  runtime_name: string;
  limits: Record<string, unknown>;
  code: string | null;
  files: { name: string; id: string; bytes: number }[];
  status: string;
};
type Approval = {
  id: string;
  step_id: string;
  status: string;
  action: string;
  arguments_hash: string;
};
type Draft = {
  step_id: string;
  arguments_hash: string;
  diff_text: string;
  project_file_id: string;
  base_revision_id: string;
};
type Snapshot = {
  run: { id: string; project_id: string | null };
  approvals: Approval[];
  drafts: Draft[];
};
type Preview =
  | { letter: Letter }
  | { job: Job }
  | { draft: Draft }
  | { file: string; hash: string };
const encode = encodeURIComponent;
async function preview(row: Row): Promise<Preview> {
  const error = Error("原审批状态或内容已变化，请刷新后重新核对。");
  if (row.kind === "personal_inbox") {
    const letter = await request<Letter>("inbox/" + encode(row.id));
    if (
      letter.status !== "pending" ||
      letter.project_id !== row.project_id ||
      letter.task_id !== row.task_id ||
      letter.id !== row.id
    )
      throw error;
    return { letter };
  }
  if (row.kind === "sandbox_job") {
    const job = await request<Job>("plugins/sandbox/jobs/" + encode(row.id));
    if (
      job.id !== row.id ||
      job.project_id !== row.project_id ||
      job.status !== "awaiting_approval"
    )
      throw error;
    return { job };
  }
  if (row.kind !== "agent_approval" || !row.agent_run_id) throw error;
  const data = await request<Snapshot>(
    "agent-runtime/runs/" + encode(row.agent_run_id),
  );
  const approval = data.approvals.find(
    (a) => a.id === row.id && a.status === "pending",
  );
  if (
    !approval ||
    data.run.id !== row.agent_run_id ||
    data.run.project_id !== row.project_id
  )
    throw error;
  if (approval.action === "agent.artifacts.save_to_workspace" && row.target_id)
    return { file: row.target_id, hash: approval.arguments_hash };
  const draft = data.drafts.find(
    (d) =>
      d.arguments_hash === approval.arguments_hash &&
      d.step_id === approval.step_id,
  );
  if (!draft?.diff_text) throw error;
  return { draft };
}
async function decide(row: Row, approve: boolean) {
  if (row.kind === "sandbox_job")
    return request(
      "plugins/sandbox/" + encode(row.id) + (approve ? "/confirm" : "/cancel"),
      approve ? { approved: true } : {},
    );
  const path = "agent-runtime/approvals/" + encode(row.id);
  if (!approve) return request(path + "/reject", {});
  const challenge = await request<{
    approval_token: string;
    state_version: number;
  }>(path + "/challenge", {});
  return request(path + "/apply", {
    approval_token: challenge.approval_token,
    expected_state_version: challenge.state_version,
  });
}
function useAction() {
  const [busy, lock] = useState(false);
  const router = useRouter();
  const notify = useFeedback();
  const execute: Execute = async (operation) => {
    if (busy) return;
    lock(true);
    try {
      await operation();
      notify("操作已提交。");
      router.refresh();
    } catch (e) {
      notify(e instanceof Error ? e.message : "请求失败，请刷新重试。");
      router.refresh();
    } finally {
      lock(false);
    }
  };
  return { busy, execute };
}
export function CancelChat({ id }: { id: string }) {
  const { busy, execute } = useAction();
  return (
    <div>
      <button
        disabled={busy}
        onClick={() => {
          if (confirm("确定停止这次运行？"))
            execute(async () => {
              await request("chat/runs/" + encode(id) + "/cancel", {});
            });
        }}
      >
        停止运行
      </button>
    </div>
  );
}
export function Review({ row }: { row: Row }) {
  const [data, setData] = useState<Preview>();
  const [loading, load] = useState(false);
  const [problem, fail] = useState("");
  const { busy, execute } = useAction();
  async function toggle() {
    fail("");
    if (data) {
      setData(undefined);
      return;
    }
    load(true);
    try {
      setData(await preview(row));
    } catch (e) {
      fail(e instanceof Error ? e.message : "无法读取审批内容");
    } finally {
      load(false);
    }
  }
  function choose(approve: boolean) {
    if (approve && !confirm("确认仅批准本次操作？")) return;
    execute(async () => {
      await decide(row, approve);
      setData(undefined);
    });
  }
  return (
    <section className="review">
      <button disabled={busy || loading} onClick={toggle}>
        {loading ? "加载中…" : data ? "收起预览" : "展开审批预览"}
      </button>
      {row.expires_at && <small>有效期至 {time(row.expires_at)}</small>}
      {problem && <p role="alert">{problem}</p>}
      {data && (
        <div className="assistant panel" inert={busy}>
          <small className="mb-2">
            {row.kind === "sandbox_job"
              ? "作业"
              : row.kind === "personal_inbox"
                ? "收件箱"
                : "审批"}
            编号 · {row.id}
          </small>
          {"letter" in data ? (
            <LetterCard compact letter={data.letter} execute={execute} />
          ) : (
            <div className="card">
              {"job" in data ? (
                <Sandbox job={data.job} />
              ) : "draft" in data ? (
                <>
                  <h3>文件修改</h3>
                  <p>
                    目标文件 {data.draft.project_file_id} · 基准修订{" "}
                    {data.draft.base_revision_id}
                  </p>
                  <pre>{data.draft.diff_text}</pre>
                </>
              ) : (
                <>
                  <h3>保存成果到工作区</h3>
                  <a
                    className="underline"
                    download
                    href={
                      "/api/backend/artifacts/" +
                      encode(data.file) +
                      "/download"
                    }
                  >
                    下载原件核对 · {data.file}
                  </a>
                  <p>内容摘要 {data.hash}</p>
                </>
              )}
              <div className="tools">
                <button className="primary" onClick={() => choose(true)}>
                  仅批准本次
                </button>
                <button onClick={() => choose(false)}>拒绝</button>
              </div>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
function Sandbox({ job }: { job: Job }) {
  return (
    <>
      <h3>沙箱执行预览</h3>
      <p>
        {job.plugin_key} · {job.script_key} · {job.runtime_name}
      </p>
      <p>输入文件 · {job.files.length} 个</p>
      {job.files.map((f) => (
        <small key={f.id}>
          {f.name} · {f.bytes} 字节 · {f.id}
        </small>
      ))}
      <p>资源限制 · {JSON.stringify(job.limits)}</p>
      {!!job.script_arguments.length && (
        <p>脚本参数 · {JSON.stringify(job.script_arguments)}</p>
      )}
      <pre>{job.code || job.script_key}</pre>
    </>
  );
}
