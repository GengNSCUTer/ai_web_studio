export type Row = {
  kind:
    | "agent"
    | "chat"
    | "personal"
    | "agent_approval"
    | "personal_inbox"
    | "sandbox_job";
  id: string;
  title: string;
  project_id: string | null;
  updated_at: string;
  status: string;
  agent_run_id: string | null;
  conversation_id: string | null;
  task_id: string | null;
  thread_id: string | null;
  run_kind?: string;
  run_id?: string;
  expires_at?: string;
  target_id?: string;
  action?: string;
  runtime_kind?: string;
  event_sequence?: number;
  run_source?: string;
  execution_mode?: string;
  schedule_id?: string | null;
  scheduled_at?: string | null;
  reason?: string;
  artifact_ids?: string[];
  revision_ids?: string[];
  downloadable_ids?: string[];
};
export type Query = Record<string, string | undefined>;
export function query(values: Query) {
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(values)) if (v) params.set(k, v);
  return params.toString();
}
export function taskLink(view: string, project?: string, params?: Query) {
  return "/tasks?" + query({ view, project_id: project, ...params });
}
export function runLink(row: Row, project?: string) {
  return taskLink("runs", project, {
    source: row.run_kind || row.kind,
    run: row.run_id || row.id,
  });
}
export function belongs(project: string, id: string | null | undefined) {
  return !project || (id || "none") === project;
}
export function workspacePath(view: string, project: string, params: Query) {
  const detail = view === "runs" && !!params.run;
  return (
    "/api/workspace/" +
    (view === "pending" ? "pending" : "runs") +
    "?" +
    query({
      project_id: project,
      cursor: detail ? undefined : params.cursor,
      run: detail ? params.run : undefined,
      source: detail ? params.source : undefined,
    })
  );
}
