export type Receipt = {
  mode: "create" | "replace";
  status:
    "pending" | "rejected" | "expired" | "conflict" | "verified" | "unverified";
  approval_id: string;
  agent_run_id: string;
  file_id?: string | null;
  revision_id?: string | null;
  file_name?: string | null;
  base_revision_id?: string | null;
  reason?: string | null;
};
export type Artifact = {
  artifact_id: string;
  run_id: string;
  project_id: string | null;
  kind: "analysis" | "attachment";
  file_name?: string | null;
  download_url?: string | null;
  total_chars?: number | null;
  status: "available" | "unverified";
  reason?: string | null;
  deliveries: Receipt[];
  more_results?: boolean;
  gaps?: string[];
  report_file_id?: string | null;
  can_create: boolean;
  can_replace: boolean;
};
export type Segment = {
  artifact_type: string;
  artifact_id: string;
  run_id: string;
  content: string;
  offset: number;
  next_offset: number | null;
  total_chars: number;
  truncated: boolean;
};
export const chunkSize = 6000;
export const privateFile = (id: string) =>
  "/api/backend/artifacts/" + encodeURIComponent(id) + "/download";
export function receiptStatus(item: Receipt) {
  if (
    item.status === "verified" &&
    (!item.file_id ||
      !item.revision_id ||
      !item.approval_id ||
      !["create", "replace"].includes(item.mode) ||
      (item.mode === "replace" && !item.base_revision_id))
  )
    return "unverified";
  return item.status;
}
export function verifySegment(item: Artifact, part: Segment, offset: number) {
  const end = offset + Array.from(part.content).length;
  if (
    item.status !== "available" ||
    part.artifact_type !==
      (item.kind === "attachment" ? "rendered_file" : "chat_large_read") ||
    part.artifact_id !== item.artifact_id ||
    part.run_id !== item.run_id ||
    offset !== part.offset ||
    !Number.isSafeInteger(part.total_chars) ||
    part.total_chars < 0 ||
    !Number.isSafeInteger(offset) ||
    offset < 0 ||
    (end === part.total_chars && part.next_offset != null) ||
    (!!offset && !part.truncated) ||
    end > part.total_chars ||
    end - offset > chunkSize ||
    (item.total_chars != null && item.total_chars !== part.total_chars) ||
    (end < part.total_chars &&
      (!part.truncated || part.next_offset !== end || end === offset))
  ) {
    throw new Error("内容范围无法核对，请重新读取交付记录。");
  }
  return end;
}

export function reportState(item: Artifact) {
  if (item.gaps?.length) return "交付不完整";
  if (item.status !== "available") return "成果待核验";
  if (!item.report_file_id) return null;
  const statuses = item.deliveries
    .filter((d) => d.mode === "replace" && d.file_id === item.report_file_id)
    .map(receiptStatus);
  if (statuses.includes("pending")) return "等待确认写回";
  if (statuses.includes("verified")) return "报告写回已核验";
  if (statuses.includes("conflict")) return "目标版本冲突";
  if (statuses.includes("rejected")) return "写回已拒绝";
  if (statuses.includes("expired")) return "写回审批已过期";
  return "写回尚未核验";
}
