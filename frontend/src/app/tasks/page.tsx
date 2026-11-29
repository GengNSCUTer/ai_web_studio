import { cookies } from "next/headers";

import { DocumentTasks, type DocumentTask } from "@/components/document-tasks";
import { AuthScreen } from "@/components/auth-screen";
import { TaskDashboard, type DurableRun, type RuntimeMetrics } from "@/components/task-dashboard";
import { AUTH_COOKIE_NAME } from "@/lib/auth";
import { fetchBackendJson, fetchBackendJsonOrNull } from "@/lib/server-backend";
import type { User } from "@/lib/types";

export const dynamic = "force-dynamic";

export default async function TasksPage({
  searchParams,
}: {
  searchParams: Promise<{ run?: string | string[]; view?: string }>;
}) {
  const token = (await cookies()).get(AUTH_COOKIE_NAME)?.value;
  if (!token) return <AuthScreen />;
  try {
    await fetchBackendJson<User>("/api/auth/me", token);
  } catch {
    return <AuthScreen initialError="登录状态已失效，请重新登录。" />;
  }
  const { run: requestedRun, view } = await searchParams;
  const runId = typeof requestedRun === "string" && /^[0-9a-f-]{36}$/i.test(requestedRun)
    ? requestedRun
    : null;
  if (view === "artifacts") {
    const [tasks, selected] = await Promise.all([
      fetchBackendJsonOrNull<DocumentTask[]>("/api/document-tasks", token),
      runId ? fetchBackendJsonOrNull<DocumentTask>(`/api/document-tasks/${encodeURIComponent(runId)}`, token) : null,
    ]);
    const initialTasks = tasks ?? [];
    if (selected && !initialTasks.some((task) => task.id === selected.id)) initialTasks.push(selected);
    return <DocumentTasks initialTasks={initialTasks} initialRunId={runId} />;
  }
  const [runs, metrics] = await Promise.all([
    fetchBackendJsonOrNull<DurableRun[]>("/api/agent-runtime/tool-runs", token),
    fetchBackendJsonOrNull<RuntimeMetrics>("/api/agent-runtime/metrics", token),
  ]);
  return <TaskDashboard initialRuns={runs ?? []} initialMetrics={metrics} initialRunId={runId} />;
}
