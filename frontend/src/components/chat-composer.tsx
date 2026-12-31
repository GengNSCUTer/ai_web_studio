"use client";
/* eslint-disable @next/next/no-img-element */

import { useMemo, useState, type FormEvent, type KeyboardEvent, type RefObject } from "react";

import { ArrowUp, Blocks, BookOpen, Brain, CalendarClock, Check, ChevronDown, Ellipsis, Plus, Radio, Square, Wrench, X, Zap } from "lucide-react";
import { ChatPopover, ComposerSummary } from "./chat-popover";
import { ContextDiagnosticsPopover } from "@/components/context-diagnostics-popover";
import {
  ATTACHMENT_ACCEPT,
  attachmentKindLabel,
  buildAttachmentUrl,
  formatFileSize,
  isImageAttachment,
} from "@/lib/attachments";
import type { UILanguage } from "@/lib/settings";
import type {
  ContextAttachmentChunk,
  ContextGovernanceInfo,
  KnowledgeBase,
  SkillInstallation,
  SkillRecommendation,
  ToolRunMode,
  UploadItem,
} from "@/lib/types";

type StatCard = {
  key: string;
  label: string;
  value?: string;
};

type ChatComposerText = {
  inputPlaceholder: string;
  uploadAttachment: string;
  uploading: string;
  webSearch: string;
  deepThinking: string;
  knowledgeBase: string;
  noKnowledgeBase: string;
  skill: string;
  noSkill: string;
  toolRunMode: string;
  toolRunModeAuto: string;
  toolRunModeQuick: string;
  toolRunModeResearch: string;
  toolRunModeReview: string;
  toolRunModeEdit: string;
  stopGenerating: string;
  sending: string;
  send: string;
  contextButton: string;
  contextPanelTitle: string;
  closeContextPanel: string;
  contextOverviewTitle: string;
  contextNoticesTitle: string;
  attachmentPreviewTitle: string;
  attachmentPreviewMeta: string;
  attachmentPreviewCollapse: string;
  attachmentPreviewExpand: string;
  contextAdvancedTitle: string;
};

type ChatComposerProps = {
  actionsDisabled: boolean;
  onBackground: () => void;
  onSchedule?: () => void;
  resourcePicker?: React.ReactNode;
  text: ChatComposerText;
  uiLanguage: UILanguage;
  composer: string;
  uploadedItems: UploadItem[];
  isUploading: boolean;
  isGenerating: boolean;
  isEditingUserMessage: boolean;
  streamingStatusLabel: string | null;
  knowledgeBases: KnowledgeBase[];
  selectedKnowledgeBaseIds: string[];
  skills: SkillInstallation[];
  skillRecommendations: SkillRecommendation[];
  skillRecommendationQuery: string;
  selectedSkillKey: string | null;
  toolRunMode: ToolRunMode;
  isWebSearchEnabled: boolean;
  isDeepThinkingEnabled: boolean;
  contextInfo: ContextGovernanceInfo | null;
  hasContextDiagnostics: boolean;
  overviewStatCards: StatCard[];
  advancedStatCards: StatCard[];
  attachmentChunkDetails: ContextAttachmentChunk[];
  expandedChunkKeys: string[];
  isContextPanelOpen: boolean;
  fileInputRef: RefObject<HTMLInputElement | null>;
  editFileInputRef: RefObject<HTMLInputElement | null>;
  composerRef: RefObject<HTMLTextAreaElement | null>;
  onComposerChange: (value: string) => void;
  onUpload: (files: FileList | null) => void | Promise<void>;
  onEditUpload: (files: FileList | null) => void | Promise<void>;
  onPreviewAttachment: (item: UploadItem) => void;
  onRemoveUploadedItem: (itemId: string) => void;
  onSelectedKnowledgeBaseIdsChange: (knowledgeBaseIds: string[]) => void;
  onSelectedSkillKeyChange: (skillKey: string | null) => void;
  onToolRunModeChange: (mode: ToolRunMode) => void;
  onWebSearchEnabledChange: (enabled: boolean) => void;
  onDeepThinkingEnabledChange: (enabled: boolean) => void;
  onToggleContextPanel: () => void;
  onCloseContextPanel: () => void;
  onToggleAttachmentChunk: (chunkKey: string) => void;
  onComposerKeyDown: (event: KeyboardEvent<HTMLTextAreaElement>) => void | Promise<void>;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void | Promise<void>;
  onStopGenerating: () => void;
};

export function ChatComposer({
  resourcePicker,
  onBackground,
  onSchedule,
  actionsDisabled,
  text,
  uiLanguage,
  composer,
  uploadedItems,
  isUploading,
  isGenerating,
  isEditingUserMessage,
  streamingStatusLabel,
  knowledgeBases,
  selectedKnowledgeBaseIds,
  skills,
  skillRecommendations,
  skillRecommendationQuery,
  selectedSkillKey,
  toolRunMode,
  isWebSearchEnabled,
  isDeepThinkingEnabled,
  contextInfo,
  hasContextDiagnostics,
  overviewStatCards,
  advancedStatCards,
  attachmentChunkDetails,
  expandedChunkKeys,
  isContextPanelOpen,
  fileInputRef,
  editFileInputRef,
  composerRef,
  onComposerChange,
  onUpload,
  onEditUpload,
  onPreviewAttachment,
  onRemoveUploadedItem,
  onSelectedKnowledgeBaseIdsChange,
  onSelectedSkillKeyChange,
  onToolRunModeChange,
  onWebSearchEnabledChange,
  onDeepThinkingEnabledChange,
  onToggleContextPanel,
  onCloseContextPanel,
  onToggleAttachmentChunk,
  onComposerKeyDown,
  onSubmit,
  onStopGenerating,
}: ChatComposerProps) {
  const [summary, setSummary] = useState<HTMLDivElement | null>(null);
  const english = uiLanguage === "en-US";
  const locked = isEditingUserMessage || isGenerating;
  const modes = {
    auto: text.toolRunModeAuto,
    quick_chat: text.toolRunModeQuick,
    guided_research: text.toolRunModeResearch,
    workspace_review: text.toolRunModeReview,
    edit_proposal: text.toolRunModeEdit,
  };
  const modeLabel = toolRunMode === "quick_chat" ? (english ? "Quick" : "快速") : modes[toolRunMode].split(" · ")[0];
  const selectedKnowledgeBaseSet = useMemo(() => new Set(selectedKnowledgeBaseIds), [selectedKnowledgeBaseIds]);
  const canPickKnowledgeBase = !isEditingUserMessage && !isGenerating && knowledgeBases.length > 0;
  const readySkills = skills.filter((skill) => skill.is_ready);
  const selectedSkill = readySkills.find((skill) => skill.skill_key === selectedSkillKey) ?? null;
  const visibleRecommendations =
    skillRecommendationQuery === composer.trim()
      ? skillRecommendations.filter((skill) => skill.skill_key !== selectedSkillKey).slice(0, 2)
      : [];

  function toggleKnowledgeBase(knowledgeBaseId: string) {
    if (!canPickKnowledgeBase) {
      return;
    }
    const nextIds = selectedKnowledgeBaseSet.has(knowledgeBaseId)
      ? selectedKnowledgeBaseIds.filter((item) => item !== knowledgeBaseId)
      : [...selectedKnowledgeBaseIds, knowledgeBaseId];
    onSelectedKnowledgeBaseIdsChange(nextIds);
  }

  return (
    <form onSubmit={(event) => void onSubmit(event)} className="mx-auto w-full max-w-[74rem]">
      <input
        ref={fileInputRef}
        type="file"
        multiple
        accept={ATTACHMENT_ACCEPT}
        className="hidden"
        onChange={(event) => void onUpload(event.target.files)}
      />
      <input
        ref={editFileInputRef}
        type="file"
        multiple
        accept={ATTACHMENT_ACCEPT}
        className="hidden"
        onChange={(event) => void onEditUpload(event.target.files)}
      />

      <div className="chat-composer">
        <div className="chat-selection" ref={setSummary}>
          {uploadedItems.map((item) => (
            <AttachmentChip key={item.id} item={item} uiLanguage={uiLanguage}
              onPreview={() => onPreviewAttachment(item)} onRemove={() => onRemoveUploadedItem(item.id)} />
          ))}
          {isUploading && <span role="status">{text.uploading}</span>}
          {streamingStatusLabel && <span role="status">{streamingStatusLabel}</span>}
          {isWebSearchEnabled && <button type="button" className="chat-tag" disabled={locked}
            onClick={() => onWebSearchEnabledChange(false)}>{text.webSearch}<X size={13} /></button>}
          {selectedSkillKey && <button type="button" className="chat-tag" disabled={locked}
            onClick={() => onSelectedSkillKeyChange(null)}>{selectedSkill?.display_name ?? selectedSkillKey}<X size={13} /></button>}
          {selectedKnowledgeBaseIds.map((id) => (
            <button key={id} type="button" className="chat-tag" disabled={locked}
              onClick={() => onSelectedKnowledgeBaseIdsChange(selectedKnowledgeBaseIds.filter((key) => key !== id))}>
              <BookOpen size={14} />{knowledgeBases.find((item) => item.id === id)?.name ?? id}<X size={13} />
            </button>
          ))}
          {visibleRecommendations.map((item) => (
            <button type="button" key={item.skill_key} className="chat-tag" disabled={locked}
              onClick={() => onSelectedSkillKeyChange(item.skill_key)}>
              {english ? "Suggested: " : "推荐："}{item.display_name}
            </button>
          ))}
        </div>
        <textarea ref={composerRef} value={composer}
          onChange={(event) => onComposerChange(event.target.value)}
          onKeyDown={(event) => void onComposerKeyDown(event)}
          placeholder={text.inputPlaceholder} aria-label={text.inputPlaceholder}
          rows={1} disabled={isEditingUserMessage} className="chat-composer-textarea" />

        <div className="chat-toolbar">
          <button type="button" className="chat-tool chat-add" aria-label={text.uploadAttachment}
            title={text.uploadAttachment} disabled={isEditingUserMessage} onClick={() => fileInputRef.current?.click()}>
            <Plus size={20} />
          </button>
          <label className="chat-tool chat-mode">
            <Zap size={16} /><span>{modeLabel}</span><ChevronDown size={13} />
            <select aria-label={text.toolRunMode} data-testid="tool-run-mode-selector"
              value={toolRunMode} disabled={locked}
              onChange={(event) => onToolRunModeChange(event.target.value as ToolRunMode)}>
              {Object.entries(modes).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select>
          </label>
          <ChatPopover label={text.knowledgeBase} active={!!selectedKnowledgeBaseIds.length}
            trigger={<><BookOpen size={17} /><span>{text.knowledgeBase}</span></>}>
            <strong>{text.knowledgeBase}</strong>
            {knowledgeBases.length ? (
              <>
                <button type="button" className="chat-row" disabled={locked} onClick={() => onSelectedKnowledgeBaseIdsChange([])}>
                  {text.noKnowledgeBase}{!selectedKnowledgeBaseIds.length && <Check size={15} />}
                </button>
                {knowledgeBases.map((item) => (
                  <label className="chat-row" key={item.id}>
                    <input type="checkbox" checked={selectedKnowledgeBaseSet.has(item.id)} disabled={locked}
                      onChange={() => toggleKnowledgeBase(item.id)} />
                    {item.name}
                  </label>
                ))}
              </>
            ) : <p>{english ? "No knowledge bases available." : "暂无可用知识库"}</p>}
          </ChatPopover>
          <button type="button" className="chat-tool" aria-pressed={isDeepThinkingEnabled}
            aria-label={text.deepThinking} title={text.deepThinking} disabled={locked}
            onClick={() => onDeepThinkingEnabledChange(!isDeepThinkingEnabled)}>
            <Brain size={17} /><span>{english ? "Think" : "思考"}</span>
          </button>
          <ChatPopover label={english ? "More tools" : "更多工具"} trigger={<Ellipsis size={19} />}>
            <button type="button" className="chat-row" aria-pressed={isWebSearchEnabled}
              disabled={locked} onClick={() => onWebSearchEnabledChange(!isWebSearchEnabled)}>
              <Wrench size={16} />{text.webSearch}
              <span className="ml-auto">{isWebSearchEnabled ? (english ? "On" : "已开启") : (english ? "Off" : "已关闭")}</span>
            </button>
            <details className="chat-skills">
              <summary data-testid="skill-selector" className="chat-row">
                <Blocks size={16} />{text.skill}<ChevronDown className="ml-auto" size={15} />
              </summary>
              <button type="button" className="chat-row" disabled={locked}
                onClick={() => onSelectedSkillKeyChange(null)}>{text.noSkill}{!selectedSkillKey && <Check size={15} />}</button>
              {readySkills.map((skill) => (
                <button key={skill.skill_key} type="button" className="chat-row" disabled={locked}
                  data-testid={`skill-option-${skill.skill_key}`} aria-pressed={selectedSkillKey === skill.skill_key}
                  onClick={() => onSelectedSkillKeyChange(skill.skill_key)}>
                  <span>{skill.display_name}<small className="block text-[var(--ink-muted)]">{skill.description}</small></span>
                  {selectedSkillKey === skill.skill_key && <Check size={15} />}
                </button>
              ))}
            </details>
            <ComposerSummary.Provider value={summary}>{resourcePicker}</ComposerSummary.Provider>
            <hr />
            <button type="button" className="chat-row" onClick={(event) => {
              event.currentTarget.closest<HTMLElement>("[popover]")?.hidePopover();
              onBackground();
            }} disabled={actionsDisabled || !composer.trim()}>
              <Radio size={16} />{english ? "Run in background" : "后台执行"}
            </button>
            {onSchedule && <button type="button" className="chat-row" onClick={(event) => {
              event.currentTarget.closest<HTMLElement>("[popover]")?.hidePopover();
              onSchedule();
            }} disabled={actionsDisabled || !composer.trim()}>
              <CalendarClock size={16} />{english ? "Save schedule" : "保存计划"}
            </button>}
              {contextInfo && hasContextDiagnostics ? (
                <ContextDiagnosticsPopover
                  isOpen={isContextPanelOpen}
                  text={text}
                  notices={contextInfo.notices ?? []}
                  overviewStatCards={overviewStatCards}
                  advancedStatCards={advancedStatCards}
                  attachmentChunks={attachmentChunkDetails}
                  contextBudget={contextInfo.details?.context_budget}
                  memoryRetrieval={contextInfo.details?.memory_retrieval}
                  uiLanguage={uiLanguage}
                  expandedChunkKeys={expandedChunkKeys}
                  onToggleOpen={onToggleContextPanel}
                  onClose={onCloseContextPanel}
                  onToggleChunk={onToggleAttachmentChunk}
                />
              ) : null}
          </ChatPopover>
          {isGenerating ? (
            <button type="button" className="chat-send" onClick={onStopGenerating} title={text.stopGenerating} aria-label={text.stopGenerating}>
              <Square size={14} fill="currentColor" />
            </button>
          ) : (
            <button type="submit" className="chat-send" disabled={actionsDisabled || !composer.trim()} title={text.send} aria-label={text.send}>
              <ArrowUp size={21} strokeWidth={2.3} />
            </button>
          )}
        </div>
      </div>
    </form>
  );
}

function AttachmentChip({
  item,
  uiLanguage,
  onPreview,
  onRemove,
}: {
  item: UploadItem;
  uiLanguage: UILanguage;
  onPreview: () => void;
  onRemove: () => void;
}) {
  const removeLabel = uiLanguage === "en-US" ? "Remove" : "移除";

  if (isImageAttachment(item)) {
    return (
      <div
        onClick={onPreview}
        onKeyDown={(event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            onPreview();
          }
        }}
        role="button"
        tabIndex={0}
        className="cursor-pointer overflow-hidden rounded-2xl border border-[var(--hairline)] bg-[var(--soft-bg)]"
      >
        <div className="flex items-start gap-3 p-2">
          <img
            src={buildAttachmentUrl(item.storage_key)}
            alt={item.file_name}
            className="h-16 w-16 rounded-xl object-cover"
          />
          <div className="min-w-0 pr-2 text-xs text-[var(--ink-soft)]">
            <div className="truncate font-medium">{item.file_name}</div>
            <div className="mt-1 text-[var(--ink-muted)]">{formatFileSize(item.file_size)}</div>
            <button
              type="button"
              onClick={(event) => {
                event.stopPropagation();
                onRemove();
              }}
              className="mt-2 text-[var(--ink-muted)] transition hover:text-[var(--ink-strong)]"
            >
              {removeLabel}
            </button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div
      onClick={onPreview}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onPreview();
        }
      }}
      role="button"
      tabIndex={0}
      className="inline-flex cursor-pointer items-center gap-2 rounded-full border border-[var(--hairline)] bg-[var(--soft-bg)] px-3 py-2 text-xs text-[var(--ink-soft)]"
    >
      <span>{attachmentKindLabel(item.kind, uiLanguage)}</span>
      <span className="max-w-[min(35vw,260px)] truncate">{item.file_name}</span>
      <span>{formatFileSize(item.file_size)}</span>
      <button
        type="button"
        onClick={(event) => {
          event.stopPropagation();
          onRemove();
        }}
        className="text-[var(--ink-muted)] transition hover:text-[var(--ink-strong)]"
      >
        {removeLabel}
      </button>
    </div>
  );
}
