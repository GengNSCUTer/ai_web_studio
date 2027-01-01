import { getPageSession } from "@/components/studio-session";
import { PluginCenter, type PluginCenterData, type ScriptJob } from "@/components/plugin-center";
import { fetchBackendJsonOrNull } from "@/lib/server-backend";
import type { Project } from "@/lib/types";

export const dynamic = "force-dynamic";

export default async function PluginsPage({ searchParams }: { searchParams: Promise<{ job?: string; session?: string }> }) {
  const session = await getPageSession();
  if (session.fallback) return session.fallback;
  const { token } = session;

  const [data, projects] = await Promise.all([
    fetchBackendJsonOrNull<PluginCenterData>("/api/plugins", token),
    fetchBackendJsonOrNull<Project[]>("/api/projects", token),
  ]);
  const { job, session: initialSession } = await searchParams;
  const initialJob = job ? await fetchBackendJsonOrNull<ScriptJob>(`/api/plugins/sandbox/jobs/${encodeURIComponent(job)}`, token) : null;
  return <PluginCenter initialData={data} projects={projects ?? []} initialJob={initialJob} initialSession={initialSession} />;
}
