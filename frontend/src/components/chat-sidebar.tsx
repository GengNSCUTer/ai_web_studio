"use client";

import { useEffect, useRef, useState } from "react";
import {
  BookOpen, ChevronDown, Ellipsis, Folder, History, ListChecks, LogOut,
  MessageSquareText, PanelLeftClose, Pin, Plus, Search, Settings, SlidersHorizontal, SquarePen,
} from "lucide-react";
import { StudioMark } from "./studio-mark";
import { FollowupNotice } from "./workspace/followup-notice";
import { QuestionSearch } from "./workspace/question-search";
import { LegacyThreads } from "./workspace/legacy-threads";
import Link from "next/link";

import type { Conversation, Project, User } from "@/lib/types";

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
  drawer: boolean;
  onCloseDrawer: () => void;
  onCollapse: () => void;
  personal: boolean;
  initialThread?: string;
  text: SidebarText;
  currentUser: User | null;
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
  drawer,
  onCloseDrawer,
  onCollapse,
  personal,
  initialThread,
  text,
  currentUser,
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
  const closeButton = useRef<HTMLButtonElement>(null);
  const [menuTop, setMenuTop] = useState(0);
  const english = uiLanguage === "en-US";
  const close = english ? "Collapse sidebar" : "收起侧栏";
  const account = currentUser?.username || currentUser?.email || text.unnamedUser;

  useEffect(() => {
    if (drawer && !document.querySelector("dialog[open]")) closeButton.current?.focus();
  }, [drawer]);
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
      <div key={conversation.id} className="studio-record" ref={isMenuOpen ? conversationMenuRef : undefined}>
        <button
          type="button"
          aria-current={isActive ? "page" : undefined}
          title={`${conversation.title} · ${conversation.model_name} · ${formatTime(conversation.updated_at, uiLanguage)}`}
          onClick={() => {
            onCloseDrawer();
            void onSelectConversation(conversation.id);
          }}
          className="flex w-full items-center gap-2 rounded-lg py-2 pr-9 pl-3 text-left"
        >
          {conversation.is_pinned && <Pin size={14} aria-label={text.pin} />}
          <span className="truncate">{conversation.title}</span>
        </button>

        <div className="absolute top-0.5 right-0.5">
          <button
            type="button"
            onClick={(event) => {
              const rect = event.currentTarget.getBoundingClientRect();
              setMenuTop(Math.max(8, Math.min(rect.bottom + 3, window.innerHeight - 340)));
              onToggleConversationMenu(conversation.id);
            }}
            className="studio-icon"
            aria-expanded={isMenuOpen}
            aria-label={text.menuLabel}
            title={text.menuLabel}
          >
            <Ellipsis />
          </button>
          {isMenuOpen ? (
            <div className="studio-menu" style={{ top: menuTop }}
              onClickCapture={(event) => {
                if (!(event.target as HTMLElement).closest("button")) return;
                // 菜单内容即将卸载，让对话框记住仍存在的操作入口。
                (event.currentTarget.previousElementSibling as HTMLButtonElement).focus();
                onCloseDrawer();
              }}>
              <button
                type="button"
                onClick={() => onRenameConversation(conversation.id)}
              >
                {text.rename}
              </button>
              <button
                type="button"
                onClick={() => void onTogglePinned(conversation)}
              >
                {conversation.is_pinned ? text.unpin : text.pin}
              </button>
              <button
                type="button"
                onClick={() => void onToggleConversationArchived(conversation)}
              >
                {conversation.is_archived ? text.unarchive : text.archive}
              </button>
              {!conversation.schedule_id && projects.length > 0 ? (
                <button
                  type="button"
                  onClick={() => onMoveConversation(conversation)}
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
                >
                  {text.removeFromWorkspace}
                </button>
              ) : null}
              {!conversation.schedule_id && <button
                type="button"
                onClick={() => void onShareConversation(conversation)}
              >
                {text.shareConversation}
              </button>}
              <button
                type="button"
                onClick={() => onExportConversation(conversation)}
              >
                {text.exportOptions}
              </button>
              {(!conversation.schedule_id || conversation.schedule_deletable) && <button
                type="button"
                onClick={() => onDeleteConversation(conversation.id)}
                className="text-[var(--danger-text)]"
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
    <>
      {drawer && <button type="button" aria-label={close} onClick={onCloseDrawer}
        className="fixed inset-0 z-40 bg-[var(--overlay-bg)] lg:hidden" />}
      <aside id="studio-navigation" className="studio-nav"
        onKeyDown={(event) => {
          if (event.key !== "Escape" || document.querySelector("dialog[open]")) return;
          if (openConversationMenuId) {
            conversationMenuRef.current?.querySelector<HTMLButtonElement>("button[aria-expanded]")?.focus();
            onToggleConversationMenu(openConversationMenuId);
          } else if (drawer) onCloseDrawer();
        }}>
        <div className="flex h-[60px] shrink-0 items-center gap-2 pl-2">
          <StudioMark className="size-[29px]" />
          <span className="text-[16px] font-semibold tracking-[-.03em]">{text.appTag}</span>
          <button ref={closeButton} type="button" className="studio-icon ml-auto" title={close} aria-label={close}
            onClick={() => {
              if (window.matchMedia("(min-width: 1024px)").matches) onCollapse();
              onCloseDrawer();
            }}>
            <PanelLeftClose />
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain"
          onScroll={() => { if (openConversationMenuId) onToggleConversationMenu(openConversationMenuId); }}>
          <button type="button" className="primary-action flex h-10 w-full items-center justify-center gap-2 rounded-[10px] font-medium"
            onClick={() => { onCloseDrawer(); onNewConversation(); }}>
            <SquarePen size={17} />{text.newChat}
          </button>
          <nav className="studio-links">
            <div className="flex items-center">
              <label className="studio-picker flex-1">
                <Folder size={18} />
                <span className="truncate">{activeProject?.name ?? (project === "none" ? text.unassignedWorkspace : text.allWorkspaces)}</span>
                <ChevronDown size={14} />
                <select aria-label={english ? "Select workspace" : "选择工作区"} value={selectedProjectScope}
                  onChange={(event) => { setThread(undefined); onProjectScopeChange(event.target.value); }}>
                  <option value="all">{text.allWorkspaces}</option>
                  <option value="unassigned">{text.unassignedWorkspace}</option>
                  {projects.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
                </select>
              </label>
              {activeProject && (
                <button type="button" className="studio-icon" aria-label={english ? "Workspace settings" : "工作区设置"}
                  title={english ? "Workspace settings" : "工作区设置"} onClick={() => { onCloseDrawer(); void onConfigureProject(); }}>
                  <SlidersHorizontal />
                </button>
              )}
              <button type="button" className="studio-icon" aria-label={text.newWorkspace} title={text.newWorkspace}
                onClick={() => { onCloseDrawer(); onCreateProject(); }}>
                <Plus />
              </button>
            </div>
            <Link href={taskCenter}><ListChecks size={18} />{english ? "Tasks" : "任务中心"}</Link>
            <Link href="/knowledge"><BookOpen size={18} />{text.knowledgeBase}</Link>
            {activeProject && (
              <div className="studio-secondary">
                <MessageSquareText size={18} />
                <QuestionSearch key={activeProject.id} project={activeProject.id} name={activeProject.name}
                  english={english} onOpen={(conversation, message) => {
                    onCloseDrawer();
                    void onSelectConversation(conversation, message);
                  }} />
              </div>
            )}
            {personal && activeProject && (
              <FollowupNotice key={activeProject.id} project={activeProject.id} english={english} />
            )}
          </nav>
          <label className="studio-filter">
            <Search size={16} />
            <input type="search" value={conversationQuery}
              onChange={(event) => onConversationQueryChange(event.target.value)}
              aria-label={text.conversationSearchPlaceholder} placeholder={text.conversationSearchPlaceholder} />
          </label>
          <h2 className="flex justify-between px-3 pt-5 pb-2 text-xs font-medium text-[var(--ink-muted)]">
            {text.historyChats}<span>{filteredConversations.length}</span>
          </h2>
          {!filteredConversations.length && (
            <p className="px-3 py-2 text-[13px] text-[var(--ink-muted)]">
              {conversations.length ? text.noConversationMatches : text.noConversations}
            </p>
          )}
          {activeConversations.map(renderConversationItem)}
          {archivedConversations.length > 0 && (
            <>
              <button type="button" className="my-1 flex w-full items-center justify-between px-3 py-2 text-xs"
                onClick={onToggleArchived} aria-expanded={showArchived}>
                {text.archivedChats}<span>{showArchived ? text.hideArchived : text.showArchived}</span>
              </button>
              {shouldShowArchivedSection && archivedConversations.map(renderConversationItem)}
            </>
          )}
        </div>
        {personal && (
          <div className="studio-secondary">
            <History size={17} />
            <LegacyThreads key={project} project={project} initialThread={thread} />
          </div>
        )}
        <footer className="mt-2 flex items-center gap-1 border-t border-[var(--panel-border)] py-3">
          <button type="button" className="flex min-w-0 flex-1 items-center gap-2 rounded-lg p-1 text-left hover:bg-[var(--sidebar-hover-bg)]"
            title={currentUser?.email || text.settings} onClick={onOpenSettings}>
            <span className="grid size-8 shrink-0 place-items-center rounded-full bg-[var(--accent-soft)] font-semibold text-[var(--accent-strong)]">
              {Array.from(account)[0]?.toUpperCase()}
            </span>
            <span className="min-w-0">
              <span className="block truncate text-[13px] font-medium text-[var(--ink-strong)]">{account}</span>
              {currentUser?.email && currentUser.email !== account && (
                <span className="block truncate text-[11px] text-[var(--ink-muted)]">{currentUser.email}</span>
              )}
            </span>
          </button>
          <button type="button" className="studio-icon" onClick={onOpenSettings} title={text.settings} aria-label={text.settings}><Settings /></button>
          <button type="button" className="studio-icon" onClick={() => void onLogout()} title={text.logout} aria-label={text.logout}><LogOut /></button>
        </footer>
      </aside>
    </>
  );
}
