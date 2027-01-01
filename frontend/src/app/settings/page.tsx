import { getPageSession } from "@/components/studio-session";

import { AuthScreen } from "@/components/auth-screen";
import { SettingsCenter, type SettingsTab } from "@/components/settings-center";
import { fetchBackendJsonOrNull } from "@/lib/server-backend";
import type {
  Project,
  KnowledgeCredential,
  PromptTemplate,
  ProviderInfo,
  ToolSettings,
  UserMemory,
  UserSettings,
} from "@/lib/types";

export const dynamic = "force-dynamic";

const SETTINGS_TABS: SettingsTab[] = [
  "provider",
  "knowledge",
  "generation",
  "context",
  "memory",
  "system",
  "tools",
  "templates",
  "appearance",
  "privacy",
  "workspace",
];

export default async function SettingsPage({
  searchParams,
}: {
  searchParams: Promise<{ tab?: string | string[] }>;
}) {
  const session = await getPageSession();
  if (session.fallback) return session.fallback;
  const { token, currentUser } = session;

  const [settings, providerInfo, projects, toolSettings, memories, promptTemplates, mineruCredential] = await Promise.all([
    fetchBackendJsonOrNull<UserSettings>("/api/settings", token),
    fetchBackendJsonOrNull<ProviderInfo>("/api/models", token),
    fetchBackendJsonOrNull<Project[]>("/api/projects", token),
    fetchBackendJsonOrNull<ToolSettings>("/api/tools/settings", token),
    fetchBackendJsonOrNull<UserMemory[]>("/api/memories", token),
    fetchBackendJsonOrNull<PromptTemplate[]>("/api/prompt-templates", token),
    fetchBackendJsonOrNull<KnowledgeCredential>("/api/knowledge/credentials/mineru", token),
  ]);

  if (!settings) {
    return <AuthScreen initialError="设置加载失败，请重新登录后重试。" />;
  }

  const requestedTab = (await searchParams).tab;
  const initialTab = typeof requestedTab === "string" && SETTINGS_TABS.includes(requestedTab as SettingsTab)
    ? (requestedTab as SettingsTab)
    : undefined;

  return (
    <SettingsCenter
      currentUser={currentUser}
      initialSettings={settings}
      initialProviderInfo={providerInfo}
      initialProjects={projects ?? []}
      initialToolSettings={toolSettings}
      initialMemories={memories ?? []}
      initialPromptTemplates={promptTemplates ?? []}
      initialMineruCredential={mineruCredential}
      initialTab={initialTab}
    />
  );
}
