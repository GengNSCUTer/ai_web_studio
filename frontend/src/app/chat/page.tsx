import { parallelAvailable } from "@/lib/parallel-analysis";
import type { Connection } from "@/lib/assistant";
import { getPageSession } from "@/components/studio-session";

import { ChatApp } from "@/components/chat-app";
import { fetchBackendJsonOrNull } from "@/lib/server-backend";
import type {
  Conversation,
  KnowledgeBase,
  Message,
  ProviderInfo,
  Project,
  UserSettings,
} from "@/lib/types";

export const dynamic = "force-dynamic";

export default async function ChatPage({
  searchParams,
}: {
  searchParams: Promise<{ conversation?: string | string[]; thread?: string }>;
}) {
  const session = await getPageSession();
  if (session.fallback) return session.fallback;
  const { token, currentUser } = session;

  let initialProviderInfo: ProviderInfo | null = null;
  let initialSettings: UserSettings | null = null;
  let initialConversations: Conversation[] = [];
  let initialMessages: Message[] = [];
  let initialProjects: Project[] = [];
  let initialKnowledgeBases: KnowledgeBase[] = [];

  const [providerInfoResult, settingsResult, conversationsResult, projectsResult, knowledgeBasesResult, assistant] = await Promise.all([
    fetchBackendJsonOrNull<ProviderInfo>("/api/models", token),
    fetchBackendJsonOrNull<UserSettings>("/api/settings", token),
    fetchBackendJsonOrNull<Conversation[]>("/api/conversations", token),
    fetchBackendJsonOrNull<Project[]>("/api/projects", token),
    fetchBackendJsonOrNull<KnowledgeBase[]>("/api/knowledge-bases", token),
    fetchBackendJsonOrNull<Connection>("/api/assistant/status", token),
  ]);

  initialProviderInfo = providerInfoResult;
  initialSettings = settingsResult;
  initialConversations = conversationsResult ?? [];
  initialProjects = projectsResult ?? [];
  initialKnowledgeBases = knowledgeBasesResult ?? [];
  const { conversation: requestedConversation, thread } = await searchParams;
  const requestedId = typeof requestedConversation === "string" ? requestedConversation : null;
  const initialConversationId = initialConversations.some((item) => item.id === requestedId)
    ? requestedId
    : requestedId ? null : initialConversations.find((item) => !item.schedule_id)?.id ?? null;
  if (initialConversationId) {
    initialMessages =
      (await fetchBackendJsonOrNull<Message[]>(
        `/api/conversations/${initialConversationId}/messages`,
        token
      )) ?? [];
  }

  return (
    <ChatApp
      key={JSON.stringify([currentUser.id, requestedId || thread || "default"])}
      teamEnabled={assistant?.enabled === true && assistant.team_mode === true}
      parallelEnabled={parallelAvailable(assistant)}
      personal={!!assistant?.enabled}
      initialThread={typeof thread === "string" ? thread : undefined}
      initialScope={initialConversations.find((c) => c.id === requestedId)?.project_id || "all"}
      initialUser={currentUser}
      initialConversations={initialConversations}
      initialConversationId={initialConversationId}
      initialMessages={initialMessages}
      initialProviderInfo={initialProviderInfo}
      initialSettings={initialSettings}
      initialProjects={initialProjects}
      initialKnowledgeBases={initialKnowledgeBases}
    />
  );
}
