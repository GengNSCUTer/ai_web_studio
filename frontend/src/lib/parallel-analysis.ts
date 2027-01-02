import type { Connection } from "./assistant";
import type { Plan } from "./schedules";

export function parallelAvailable(status?: Connection | null) {
  return status?.enabled === true && status.parallel_analysis === true;
}
export function canReviewChat(
  enabled: boolean,
  project: string | null,
  mode: string,
) {
  return enabled && !!project && mode === "auto";
}
export function chatReviewOptions(
  team: boolean,
  parallel: boolean,
  knowledgeIds: string[],
) {
  return {
    ...(team ? { team_mode: true } : parallel && { parallel_analysis: true }),
    knowledge_base_id: knowledgeIds[0] || null,
    knowledge_base_ids: knowledgeIds,
  };
}

export function canReviewPlan(enabled: boolean, plan: Plan) {
  return (
    enabled &&
    plan.status === "active" &&
    !!plan.project_id &&
    new Set(plan.file_ids).size >= 2 &&
    (plan.delivery === "report" ||
      plan.delivery === "attachment" ||
      !!plan.public_query?.trim())
  );
}
export type Branch = {
  id: string;
  status:
    "queued" | "running" | "succeeded" | "failed" | "cancelled" | "expired";
  label: string;
  kind: string;
  source_name?: string;
  file_id?: string;
  job_id?: string;
  revision_id?: string;
  artifact_count?: number;
  estimated_input_tokens?: number;
  estimated_output_tokens?: number;
  release_id?: string;
  conclusion?: string;
  quote?: string;
  error_code?: string;
};
export type BranchReport = {
  parallel_analysis: boolean;
  items: Branch[];
  budget: {
    requests_used: number;
    requests_limit: number | null;
    tools_used: number;
    tools_limit: number | null;
    deadline_at?: string;
  };
};
