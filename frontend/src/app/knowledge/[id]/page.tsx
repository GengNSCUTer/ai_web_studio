import { StudioStatus } from "@/components/studio-status";
import { getPageSession } from "@/components/studio-session";

import { KnowledgeWorkspace } from "@/components/knowledge/knowledge-workspace";
import { fetchBackendJsonOrNull } from "@/lib/server-backend";
import type {
  KnowledgeBase,
  KnowledgeCredential,
  KnowledgeDocument,
  KnowledgeJob,
  Project,
  UserSettings,
} from "@/lib/types";

export const dynamic = "force-dynamic";

type KnowledgeDetailPageProps = {
  params: Promise<{ id: string }>;
};

export default async function KnowledgeDetailPage({ params }: KnowledgeDetailPageProps) {
  const { id } = await params;
  const session = await getPageSession();
  if (session.fallback) return session.fallback;
  const { token, currentUser } = session;

  const [knowledgeBases, projects, activeKnowledgeBase, documents, jobs, mineruCredential, userSettings] = await Promise.all([
    fetchBackendJsonOrNull<KnowledgeBase[]>("/api/knowledge-bases", token),
    fetchBackendJsonOrNull<Project[]>("/api/projects", token),
    fetchBackendJsonOrNull<KnowledgeBase>(`/api/knowledge-bases/${encodeURIComponent(id)}`, token),
    fetchBackendJsonOrNull<KnowledgeDocument[]>(
      `/api/knowledge-bases/${encodeURIComponent(id)}/documents`,
      token
    ),
    fetchBackendJsonOrNull<KnowledgeJob[]>(`/api/knowledge-bases/${encodeURIComponent(id)}/jobs`, token),
    fetchBackendJsonOrNull<KnowledgeCredential>("/api/knowledge/credentials/mineru", token),
    fetchBackendJsonOrNull<UserSettings>("/api/settings", token),
  ]);

  if (!activeKnowledgeBase) {
    return (
      <StudioStatus title="知识库不存在" detail="该知识库可能已删除，或你没有访问权限。"
        href="/knowledge" back="返回知识库列表" theme={userSettings?.theme_mode} />
    );
  }

  return (
    <KnowledgeWorkspace
      currentUser={currentUser}
      initialKnowledgeBases={knowledgeBases ?? []}
      initialProjects={projects ?? []}
      activeKnowledgeBase={activeKnowledgeBase}
      initialDocuments={documents ?? []}
      initialJobs={jobs ?? []}
      initialMineruCredential={mineruCredential}
      initialSettings={userSettings}
    />
  );
}
