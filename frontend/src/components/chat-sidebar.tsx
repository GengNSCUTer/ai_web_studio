"use client";

import { useState } from "react";
import { FollowupNotice } from "./workspace/followup-notice";
import { QuestionSearch } from "./workspace/question-search";
import { LegacyThreads } from "./workspace/legacy-threads";
import Link from "next/link";

import type { Conversation, Project, ProviderInfo, User } from "@/lib/types";

type SidebarText = {
  appTag: string;
  newChat: string;
  unnamedUser: string;
  settings: string;
  knowledgeBase: string;
  logout: string;
  currentProvider: string;
  providerLoading: string;
  providerBaseUrlLoading: string;
  historyChats: string;
  historyCountSuffix: string;
  workspace: string;
  allWorkspaces: string;
  unassignedWorkspace: string;
  workspaceManage: string;
  newWorkspace: string;
  conversationSearchPlaceholder: string;
  noConversations: string;
  noConversationMatches: string;
  activeChats: string;
  archivedChats: string;
  showArchived: string;
  hideArchived: string;
  menuLabel: string;
  rename: string;
  pin: string;
  unpin: string;
  archive: string;
  unarchive: string;
  moveToWorkspace: string;
  removeFromWorkspace: string;
  shareConversation: string;
  exportOptions: string;
  delete: string;
};

type ChatSidebarProps = {
  personal: boolean;
  initialThread?: string;
  text: SidebarText;
  currentUser: User | null;
  providerInfo: ProviderInfo | null;
  conversations: Conversation[];
  filteredConversations: Conversation[];
  activeConversations: Conversation[];
  archivedConversations: Conversation[];
  projects: Project[];
  activeProject: Project | null;
  selectedProjectScope: string;
  selectedConversationId: string | null;
  conversationQuery: string;
  showArchived: boolean;
  shouldShowArchivedSection: boolean;
  openConversationMenuId: string | null;
  uiLanguage: "zh-CN" | "en-US";
  conversationMenuRef: React.RefObject<HTMLDivElement | null>;
  onNewConversation: () => void;
  onOpenSettings: () => void;
  onLogout: () => void | Promise<void>;
  onProjectScopeChange: (value: string) => void;
  onConfigureProject: () => void | Promise<void>;
  onCreateProject: () => void;
  onConversationQueryChange: (value: string) => void;
  onToggleArchived: () => void;
  onSelectConversation: (conversationId: string, messageId?: string) => void | Promise<void>;
  onToggleConversationMenu: (conversationId: string) => void;
  onRenameConversation: (conversationId: string) => void;
  onTogglePinned: (conversation: Conversation) => void | Promise<void>;
  onToggleConversationArchived: (
    conversation: Conversation,
  ) => void | Promise<void>;
  onMoveConversation: (conversation: Conversation) => void;
  onRemoveConversationFromWorkspace: (
    conversation: Conversation,
    projectId: string | null,
  ) => void | Promise<void>;
  onShareConversation: (conversation: Conversation) => void | Promise<void>;
  onExportConversation: (conversation: Conversation) => void;
  onDeleteConversation: (conversationId: string) => void;
};

function formatTime(value: string | null, uiLanguage: "zh-CN" | "en-US") {
  if (!value) {
    return "--";
  }

  return new Intl.DateTimeFormat(uiLanguage, {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    timeZone: "Asia/Shanghai",
  }).format(new Date(value));
}

export function ChatSidebar({
  personal,
  initialThread,
  text,
  currentUser,
  providerInfo,
  conversations,
  filteredConversations,
  activeConversations,
  archivedConversations,
  projects,
  activeProject,
  selectedProjectScope,
  selectedConversationId,
  conversationQuery,
  showArchived,
  shouldShowArchivedSection,
  openConversationMenuId,
  uiLanguage,
  conversationMenuRef,
  onNewConversation,
  onOpenSettings,
  onLogout,
  onProjectScopeChange,
  onConfigureProject,
  onCreateProject,
  onConversationQueryChange,
  onToggleArchived,
  onSelectConversation,
  onToggleConversationMenu,
  onRenameConversation,
  onTogglePinned,
  onToggleConversationArchived,
  onMoveConversation,
  onRemoveConversationFromWorkspace,
  onShareConversation,
  onExportConversation,
  onDeleteConversation,
}: ChatSidebarProps) {
  const [open, setOpen] = useState(Boolean(personal && initialThread));
  const [thread, setThread] = useState(initialThread);
  const project =
    selectedProjectScope === "all"
      ? ""
      : selectedProjectScope === "unassigned"
        ? "none"
        : selectedProjectScope;
  const taskCenter = project
    ? "/tasks?project_id=" + encodeURIComponent(project)
    : "/tasks";
  function renderConversationItem(conversation: Conversation) {
    const isActive = conversation.id === selectedConversationId;
    const isMenuOpen = openConversationMenuId === conversation.id;

    return (
      <div key={conversation.id} className="relative">
        <button
          type="button"
          onClick={() => {
            setOpen(false);
            void onSelectConversation(conversation.id);
          }}
          className={`conversation-card w-full rounded-2xl border px-4 py-3 pr-12 text-left transition ${
            isActive ? "is-active" : ""
          }`}
        >
          <div className="flex items-start justify-between gap-2">
            <div className="line-clamp-2 text-sm font-medium">
              {conversation.title}
            </div>
            {conversation.is_pinned ? (
              <span className="conversation-pin shrink-0 rounded-full border px-2 py-0.5 text-[10px] uppercase tracking-[0.18em]">
                PIN
              </span>
            ) : null}
          </div>
          <div className="conversation-meta mt-2 flex items-center justify-between text-[11px]">
            <span>{conversation.model_name}</span>
            <span>{formatTime(conversation.updated_at, uiLanguage)}</span>
          </div>
        </button>

        <div className="absolute right-2 top-2">
          <button
            type="button"
            onClick={() => onToggleConversationMenu(conversation.id)}
            className="sidebar-icon-button inline-flex h-8 w-8 items-center justify-center rounded-full border backdrop-blur transition"
            aria-label={text.menuLabel}
            title={text.menuLabel}
          >
            <svg
              viewBox="0 0 24 24"
              className="h-4 w-4 fill-none stroke-current stroke-2"
            >
              <circle cx="12" cy="5" r="1.5" />
              <circle cx="12" cy="12" r="1.5" />
              <circle cx="12" cy="19" r="1.5" />
            </svg>
          </button>

          {isMenuOpen ? (
            <div className="sidebar-menu absolute right-0 z-20 mt-2 w-40 overflow-hidden rounded-2xl border py-1">
              <button
                type="button"
                onClick={() => onRenameConversation(conversation.id)}
                className="sidebar-menu-item block w-full px-3 py-2 text-left text-sm transition"
              >
                {text.rename}
              </button>
              <button
                type="button"
                onClick={() => void onTogglePinned(conversation)}
                className="sidebar-menu-item block w-full px-3 py-2 text-left text-sm transition"
              >
                {conversation.is_pinned ? text.unpin : text.pin}
              </button>
              <button
                type="button"
                onClick={() => void onToggleConversationArchived(conversation)}
                className="sidebar-menu-item block w-full px-3 py-2 text-left text-sm transition"
              >
                {conversation.is_archived ? text.unarchive : text.archive}
              </button>
              {!conversation.schedule_id && projects.length > 0 ? (
                <button
                  type="button"
                  onClick={() => onMoveConversation(conversation)}
                  className="sidebar-menu-item block w-full px-3 py-2 text-left text-sm transition"
                >
                  {text.moveToWorkspace}
                </button>
              ) : null}
              {!conversation.schedule_id && conversation.project_id ? (
                <button
                  type="button"
                  onClick={() =>
                    void onRemoveConversationFromWorkspace(conversation, null)
                  }
                  className="sidebar-menu-item block w-full px-3 py-2 text-left text-sm transition"
                >
                  {text.removeFromWorkspace}
                </button>
              ) : null}
              {!conversation.schedule_id && <button
                type="button"
                onClick={() => void onShareConversation(conversation)}
                className="sidebar-menu-item block w-full px-3 py-2 text-left text-sm transition"
              >
                {text.shareConversation}
              </button>}
              <button
                type="button"
                onClick={() => onExportConversation(conversation)}
                className="sidebar-menu-item block w-full px-3 py-2 text-left text-sm transition"
              >
                {text.exportOptions}
              </button>
              {(!conversation.schedule_id || conversation.schedule_deletable) && <button
                type="button"
                onClick={() => onDeleteConversation(conversation.id)}
                className="sidebar-menu-item is-danger block w-full px-3 py-2 text-left text-sm transition"
              >
                {text.delete}
              </button>}
            </div>
          ) : null}
        </div>
      </div>
    );
  }

  return (
    <aside
      className={`app-sidebar flex w-full min-h-0 shrink-0 flex-col overflow-hidden rounded-[22px] border p-3 lg:h-full lg:w-[276px] ${open ? "max-lg:fixed max-lg:inset-0 max-lg:z-40 max-lg:h-dvh" : ""}`}
    >
      <div className="flex items-center justify-between gap-2">
        <button
          className="rounded-xl px-3 py-2 text-sm lg:hidden"
          aria-expanded={open}
          onClick={() => setOpen(!open)}
        >
          {open ? "收起" : "☰ 工作区"}
        </button>
        <h1 className="hidden text-base font-semibold lg:block">
          AI Web Studio
        </h1>
        <Link href={taskCenter} className="text-sm lg:hidden">
          任务中心
        </Link>
        <button
          type="button"
          onClick={() => {
            setOpen(false);
            onNewConversation();
          }}
          className="primary-action rounded-full border px-4 py-2 text-sm transition hover:brightness-105"
        >
          {text.newChat}
        </button>
      </div>
      {personal && activeProject && (
        <FollowupNotice key={activeProject.id} project={activeProject.id} english={uiLanguage === "en-US"} />
      )}
      <div
        className={`min-h-0 flex-1 flex-col lg:flex ${open ? "flex" : "hidden"}`}
      >
        <nav className="mt-3 flex items-center justify-around border-y border-white/12 py-2 text-sm">
          <Link href={taskCenter} className="hidden lg:inline">
            任务中心
          </Link>
          <Link href="/knowledge">{text.knowledgeBase}</Link>
          <button
            type="button"
            className="rounded-lg px-2 py-1"
            onClick={() => {
              setOpen(false);
              onOpenSettings();
            }}
          >
            {text.settings}
          </button>
        </nav>
        <div
          ref={conversationMenuRef}
          className="mt-3 flex min-h-0 flex-1 flex-col overflow-hidden"
        >
          <div className="mb-3 flex shrink-0 items-center justify-between">
            <p className="text-sm font-medium text-white/75">
              {text.historyChats}
            </p>
            {activeProject && (
              <QuestionSearch key={activeProject.id} project={activeProject.id} name={activeProject.name}
                english={uiLanguage === "en-US"} onOpen={(conversation, message) => {
                  setOpen(false);
                  void onSelectConversation(conversation, message);
                }} />
            )}
            <p className="text-xs text-white/45">
              {filteredConversations.length}
              {text.historyCountSuffix ? ` ${text.historyCountSuffix}` : ""}
            </p>
          </div>

          <div className="sidebar-section-card mb-3 shrink-0 rounded-2xl border p-2">
            <div className="mb-2 px-1 text-xs uppercase tracking-[0.18em] text-white/45">
              {text.workspace}
            </div>
            <div className="flex items-center gap-1.5">
              <select
                aria-label="选择工作区"
                value={selectedProjectScope}
                onChange={(event) => {
                  setThread(undefined);
                  onProjectScopeChange(event.target.value);
                }}
                className="min-w-0 flex-1 rounded-xl border border-white/10 bg-white/8 px-3 py-2 text-xs text-white outline-none"
              >
                <option value="all">{text.allWorkspaces}</option>
                <option value="unassigned">{text.unassignedWorkspace}</option>
                {projects.map((project) => (
                  <option key={project.id} value={project.id}>
                    {project.name}
                  </option>
                ))}
              </select>
              {activeProject ? (
                <button
                  type="button"
                  onClick={() => {
                    setOpen(false);
                    void onConfigureProject();
                  }}
                  className="shrink-0 rounded-xl border border-white/12 bg-white/8 px-2.5 py-2 text-[11px] text-white/70 transition hover:bg-white/14"
                >
                  {text.workspaceManage}
                </button>
              ) : null}
              <button
                type="button"
                onClick={() => {
                  setOpen(false);
                  onCreateProject();
                }}
                className="shrink-0 rounded-xl border border-white/12 bg-white/8 px-2.5 py-2 text-xs text-white/75 transition hover:bg-white/14"
                aria-label={text.newWorkspace}
              >
                +
              </button>
            </div>
          </div>

          <input
            value={conversationQuery}
            onChange={(event) => onConversationQueryChange(event.target.value)}
            aria-label={text.conversationSearchPlaceholder}
            placeholder={text.conversationSearchPlaceholder}
            className="mb-3 w-full shrink-0 rounded-2xl border border-white/10 bg-white/8 px-4 py-2.5 text-sm text-white placeholder:text-[var(--ink-muted)] outline-none transition focus:border-[#f0c419]/45"
          />

          <div className="flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto overscroll-contain pr-1">
            {conversations.length === 0 ? (
              <div className="rounded-2xl border border-dashed border-white/15 px-4 py-6 text-sm text-white/45">
                {text.noConversations}
              </div>
            ) : null}

            {conversations.length > 0 && filteredConversations.length === 0 ? (
              <div className="rounded-2xl border border-dashed border-white/15 px-4 py-6 text-sm text-white/45">
                {text.noConversationMatches}
              </div>
            ) : null}

            {activeConversations.length > 0 ? (
              <>
                <div className="px-1 pt-1 text-[11px] uppercase tracking-[0.2em] text-white/38">
                  {text.activeChats}
                </div>
                {activeConversations.map(renderConversationItem)}
              </>
            ) : null}

            {archivedConversations.length > 0 ? (
              <>
                <button
                  type="button"
                  onClick={onToggleArchived}
                  className="mt-1 flex items-center justify-between rounded-2xl border border-white/10 bg-white/6 px-3 py-2 text-left text-xs uppercase tracking-[0.18em] text-white/55 transition hover:bg-white/10"
                >
                  <span>{text.archivedChats}</span>
                  <span>
                    {showArchived ? text.hideArchived : text.showArchived}
                  </span>
                </button>
                {shouldShowArchivedSection
                  ? archivedConversations.map(renderConversationItem)
                  : null}
              </>
            ) : null}
          </div>
        </div>
        {personal && (
          <LegacyThreads
            key={project}
            project={project}
            initialThread={thread}
          />
        )}
        <footer className="mt-2 flex items-center justify-between gap-2 border-t border-white/12 pt-2 text-xs">
          <div className="min-w-0">
            <p className="truncate" title={currentUser?.email || ""}>
              {currentUser?.username || currentUser?.email || text.unnamedUser}
            </p>
            <p className="text-white/55">{providerInfo?.provider}</p>
          </div>
          <button
            className="shrink-0 rounded-lg px-2 py-2"
            onClick={() => void onLogout()}
          >
            {text.logout}
          </button>
        </footer>
      </div>
    </aside>
  );
}
