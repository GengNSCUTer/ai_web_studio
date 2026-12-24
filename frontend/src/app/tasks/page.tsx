import { parallelAvailable } from "@/lib/parallel-analysis";
import { cookies } from "next/headers";
import Link from "next/link";
import { DocumentTasks, type DocumentTask } from "@/components/document-tasks";
import { AuthScreen } from "@/components/auth-screen";
import {
  TaskDashboard,
  type DurableRun,
  type RuntimeMetrics,
} from "@/components/task-dashboard";
import { WorkspaceFeed } from "@/components/workspace/feed";
import { SchedulePanel } from "@/components/workspace/schedule-panel";
import { PersonalPanel } from "@/components/workspace/personal-panel";
import { ActionFeedback } from "@/components/workspace/feedback";
import { Scope } from "@/components/workspace/scope";
import { AUTH_COOKIE_NAME } from "@/lib/auth";
import { fetchBackendJson, fetchBackendJsonOrNull } from "@/lib/server-backend";
import type { User, Project } from "@/lib/types";
import { legacyEnabled, type Connection } from "@/lib/assistant";
import { belongs, query, taskLink } from "@/lib/workspace";
import "@/components/assistant/assistant.css";
import "@/components/workspace/workspace.css";

export const dynamic = "force-dynamic";
async function original(
  token: string,
  artifacts: boolean,
  runId: string | null,
  embedded: boolean,
  project = "",
) {
  const filter = project ? "?" + query({ project_id: project }) : "";
  if (artifacts) {
    const [tasks, selected] = await Promise.all([
      fetchBackendJsonOrNull<DocumentTask[]>(
        "/api/document-tasks" + filter,
        token,
      ),
      runId
        ? fetchBackendJsonOrNull<DocumentTask>(
            "/api/document-tasks/" + encodeURIComponent(runId),
            token,
          )
        : null,
    ]);
    const initialTasks = (tasks ?? []).filter((t) =>
      belongs(project, t.project_id),
    );
    if (
      selected &&
      belongs(project, selected.project_id) &&
      !initialTasks.some((task) => task.id === selected.id)
    )
      initialTasks.push(selected);
    return (
      <DocumentTasks
        key={JSON.stringify([runId, project])}
        embedded={embedded}
        initialTasks={initialTasks}
        initialRunId={runId}
      />
    );
  }
  const [runs, metrics] = await Promise.all([
    fetchBackendJsonOrNull<DurableRun[]>(
      "/api/agent-runtime/tool-runs" + filter,
      token,
    ),
    fetchBackendJsonOrNull<RuntimeMetrics>("/api/agent-runtime/metrics", token),
  ]);
  return (
    <TaskDashboard
      key={JSON.stringify([runId, project])}
      embedded={embedded}
      project={project}
      initialRuns={(runs ?? []).filter((r) => belongs(project, r.project_id))}
      initialMetrics={metrics}
      initialRunId={runId}
    />
  );
}

export default async function TasksPage({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[]>>;
}) {
  const token = (await cookies()).get(AUTH_COOKIE_NAME)?.value;
  if (!token) return <AuthScreen />;
  try {
    await fetchBackendJson<User>("/api/auth/me", token);
  } catch {
    return <AuthScreen initialError="登录状态已失效，请重新登录。" />;
  }
  const params = Object.fromEntries(
    Object.entries(await searchParams).filter(
      (pair): pair is [string, string] => typeof pair[1] === "string",
    ),
  );
  const runId = /^[0-9a-f-]{36}$/i.test(params.run) ? params.run : null;
  const [personal, allProjects] = await Promise.all([
    fetchBackendJsonOrNull<Connection>("/api/assistant/status", token),
    fetchBackendJsonOrNull<Project[]>("/api/projects", token),
  ]);
  if (
    process.env.AIWS_LEGACY_WORKSPACE === "1" &&
    personal?.legacy_execution !== false &&
    !params.source &&
    (!params.view || ["artifacts", "tools"].includes(params.view))
  )
    return original(token, params.view === "artifacts", runId, false);
  const projects = (allProjects || []).map(({ id, name }) => ({ id, name }));
  const tabs = [
    ["runs", "运行记录"],
    ["pending", "待办"],
    ...(personal?.enabled
      ? [
          ["schedules", "定时计划"],
          ["plans", "旧计划与授权"],
          ["inbox", "收件箱"],
        ]
      : []),
    ["artifacts", "文档成果"],
    ["tools", "工具任务"],
  ];
  const view =
    tabs.find(([key]) => key === params.view)?.[0] ||
    (!params.source && runId ? "tools" : "runs");
  const project = params.project_id || "";
  const embedded = view === "tools" || view === "artifacts";
  return (
    <div className="workspace">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold">任务中心</h1>
        <div className="flex gap-5 text-sm">
          <Link href="/plugins">插件中心</Link>
          <Link href="/chat">对话 →</Link>
        </div>
      </header>
      <nav aria-label="任务分类" className="categories">
        {tabs.map(([id, title]) => (
          <Link
            key={id}
            href={taskLink(id, project)}
            prefetch={false}
            aria-current={id === view ? "page" : undefined}
          >
            {title}
          </Link>
        ))}
      </nav>
      <Scope projects={projects} project={project} view={view} />
      <ActionFeedback
        key={JSON.stringify([
          view,
          project,
          params.cursor,
          params.run,
          params.schedule,
        ])}
      >
        {embedded ? (
          await original(token, view === "artifacts", runId, true, project)
        ) : (
          <main>
            {personal?.enabled && view === "schedules" ? (
              <SchedulePanel
                parallelEnabled={parallelAvailable(personal)}
                project={project}
                projects={projects}
                id={params.schedule}
                cursor={params.cursor}
              />
            ) : personal?.enabled && (view === "plans" || view === "inbox") ? (
              <PersonalPanel
                key={JSON.stringify([view, project, params.task])}
                view={view}
                project={project}
                projects={projects}
                connection={personal}
                initialId={params.task}
              />
            ) : (
              <WorkspaceFeed
                legacy={legacyEnabled(personal)}
                token={token}
                project={project}
                projects={projects}
                params={params}
                view={view}
              />
            )}
          </main>
        )}
      </ActionFeedback>
    </div>
  );
}
