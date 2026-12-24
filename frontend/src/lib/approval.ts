import { request } from "./assistant";
export async function decideApproval(approvalId: string, approve: boolean) {
  const path = "agent-runtime/approvals/" + encodeURIComponent(approvalId);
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
export async function previewApproval(
  agentId: string,
  project: string | null,
  id: string,
) {
  const response = await request<Snapshot>(
    "agent-runtime/runs/" + encodeURIComponent(agentId),
  );
  const approval = response.approvals.find(
    (a) => a.id === id && a.status === "pending",
  );
  if (
    !approval ||
    response.run.id !== agentId ||
    response.run.project_id !== project
  )
    throw Error("原审批状态或内容已变化，请刷新后重新核对。");
  const draft = response.drafts.find(
    (d) =>
      d.arguments_hash === approval.arguments_hash &&
      d.step_id === approval.step_id,
  );
  return { approval, draft };
}
type Approval = {
  id: string;
  step_id: string;
  status: string;
  action: string;
  arguments_hash: string;
};
export type Draft = {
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
