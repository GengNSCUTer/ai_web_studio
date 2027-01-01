import { getPageSession } from "@/components/studio-session";

import { KnowledgeWorkspace } from "@/components/knowledge/knowledge-workspace";
import { fetchBackendJsonOrNull } from "@/lib/server-backend";
import type { KnowledgeBase, KnowledgeCredential, Project, UserSettings } from "@/lib/types";

export const dynamic = "force-dynamic";

export default async function KnowledgePage() {
  const session = await getPageSession();
  if (session.fallback) return session.fallback;
  const { token, currentUser } = session;

  const [knowledgeBases, projects, mineruCredential, userSettings] = await Promise.all([
    fetchBackendJsonOrNull<KnowledgeBase[]>("/api/knowledge-bases", token),
    fetchBackendJsonOrNull<Project[]>("/api/projects", token),
    fetchBackendJsonOrNull<KnowledgeCredential>("/api/knowledge/credentials/mineru", token),
    fetchBackendJsonOrNull<UserSettings>("/api/settings", token),
  ]);

  return (
    <KnowledgeWorkspace
      currentUser={currentUser}
      initialKnowledgeBases={knowledgeBases ?? []}
      initialProjects={projects ?? []}
      initialMineruCredential={mineruCredential}
      initialSettings={userSettings}
    />
  );
}
