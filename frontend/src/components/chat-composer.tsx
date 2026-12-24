"use client";
/* eslint-disable @next/next/no-img-element */

import { useMemo, useState, type FormEvent, type KeyboardEvent, type RefObject } from "react";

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
  const [isKnowledgePickerOpen, setIsKnowledgePickerOpen] = useState(false);
  const [isSkillPickerOpen, setIsSkillPickerOpen] = useState(false);
  const selectedKnowledgeBaseSet = useMemo(() => new Set(selectedKnowledgeBaseIds), [selectedKnowledgeBaseIds]);
  const selectedKnowledgeBaseNames = knowledgeBases
    .filter((knowledgeBase) => selectedKnowledgeBaseSet.has(knowledgeBase.id))
    .map((knowledgeBase) => knowledgeBase.name);
  const knowledgePickerLabel =
    selectedKnowledgeBaseNames.length === 0
      ? text.noKnowledgeBase
      : selectedKnowledgeBaseNames.length === 1
        ? selectedKnowledgeBaseNames[0]
        : `已选 ${selectedKnowledgeBaseNames.length} 个知识库`;
  const canPickKnowledgeBase = !isEditingUserMessage && !isGenerating && knowledgeBases.length > 0;
  const readySkills = skills.filter((skill) => skill.is_ready);
  const selectedSkill = readySkills.find((skill) => skill.skill_key === selectedSkillKey) ?? null;
  const canPickSkill = !isEditingUserMessage && !isGenerating && readySkills.length > 0;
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

      <div className="chat-composer rounded-[22px] border px-3 py-2 backdrop-blur">
        <div className="flex flex-wrap items-center justify-between gap-2">
          {resourcePicker}
          <div className="mb-1 flex items-center gap-2 text-xs">
            <button type="button" className="tool-chip rounded-full border px-3 py-1.5 disabled:opacity-50"
              onClick={onBackground} disabled={actionsDisabled || !composer.trim()}>
              {uiLanguage === "en-US" ? "Run in background" : "后台执行"}
            </button>
            {onSchedule && <button type="button" className="tool-chip rounded-full border px-3 py-1.5 disabled:opacity-50"
              onClick={onSchedule} disabled={actionsDisabled || !composer.trim()}>
              {uiLanguage === "en-US" ? "Save schedule" : "保存计划"}
            </button>}
          </div>
        </div>
        {uploadedItems.length > 0 ? (
          <div className="mb-2 flex flex-wrap gap-2">
            {uploadedItems.map((item) => (
              <AttachmentChip
                key={item.id}
                item={item}
                uiLanguage={uiLanguage}
                onPreview={() => onPreviewAttachment(item)}
                onRemove={() => onRemoveUploadedItem(item.id)}
              />
            ))}
          </div>
        ) : null}

        <textarea
          ref={composerRef}
          value={composer}
          onChange={(event) => onComposerChange(event.target.value)}
          onKeyDown={(event) => void onComposerKeyDown(event)}
          placeholder={text.inputPlaceholder}
          rows={1}
          disabled={isEditingUserMessage}
          className="chat-composer-textarea min-h-[34px] w-full resize-none border-none bg-transparent text-[15px] leading-6 outline-none placeholder:text-[var(--ink-muted)]"
        />

        <div className="mt-1.5 flex flex-col gap-1.5 border-t border-[var(--hairline)] pt-1.5">
          {streamingStatusLabel ? (
            <div className="rounded-2xl border border-[var(--hairline)] bg-[var(--soft-bg)] px-4 py-2 text-sm text-[var(--ink-soft)]">
              {streamingStatusLabel}
            </div>
          ) : null}

          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              {visibleRecommendations.map((recommendation) => (
                <button
                  key={recommendation.skill_key}
                  type="button"
                  title={uiLanguage === "zh-CN" ? "选择推荐 Skill" : "Select recommended Skill"}
                  onClick={() => onSelectedSkillKeyChange(recommendation.skill_key)}
                  disabled={isEditingUserMessage || isGenerating}
                  className="tool-chip max-w-[14rem] truncate rounded-full border px-3 py-1.5 text-xs transition hover:border-[var(--accent-strong)] disabled:cursor-not-allowed disabled:opacity-55"
                >
                  {uiLanguage === "zh-CN" ? "推荐：" : "Suggested: "}
                  {recommendation.display_name}
                </button>
              ))}
              <button
                type="button"
                onClick={() => fileInputRef.current?.click()}
                disabled={isEditingUserMessage}
                className="tool-chip rounded-full border px-3 py-1.5 text-xs transition hover:border-[var(--accent-strong)]"
              >
                {text.uploadAttachment}
              </button>
              <div className="relative">
                <button
                  type="button"
                  onClick={() => canPickKnowledgeBase && setIsKnowledgePickerOpen((current) => !current)}
                  disabled={!canPickKnowledgeBase}
                  aria-label={text.knowledgeBase}
                  className={`tool-chip max-w-[14rem] truncate rounded-full border px-3 py-1.5 text-xs transition ${
                    selectedKnowledgeBaseIds.length > 0 ? "is-active" : "hover:border-[var(--accent-strong)]"
                  } disabled:cursor-not-allowed disabled:opacity-55`}
                >
                  {knowledgePickerLabel}
                </button>
                {isKnowledgePickerOpen && canPickKnowledgeBase ? (
                  <div className="absolute bottom-full left-0 z-30 mb-2 w-72 rounded-2xl border border-[var(--hairline-strong)] bg-[var(--panel-bg)] p-2 shadow-[var(--shadow-float)]">
                    <button
                      type="button"
                      onClick={() => {
                        onSelectedKnowledgeBaseIdsChange([]);
                        setIsKnowledgePickerOpen(false);
                      }}
                      className="flex w-full items-center justify-between rounded-xl px-3 py-2 text-left text-xs text-[var(--ink-soft)] transition hover:bg-[var(--soft-bg)]"
                    >
                      <span>{text.noKnowledgeBase}</span>
                      {selectedKnowledgeBaseIds.length === 0 ? <span>✓</span> : null}
                    </button>
                    <div className="my-1 h-px bg-[var(--hairline)]" />
                    <div className="max-h-64 overflow-y-auto pr-1">
                      {knowledgeBases.map((knowledgeBase) => {
                        const isSelected = selectedKnowledgeBaseSet.has(knowledgeBase.id);
                        return (
                          <label
                            key={knowledgeBase.id}
                            className="flex cursor-pointer items-center gap-2 rounded-xl px-3 py-2 text-xs text-[var(--ink)] transition hover:bg-[var(--soft-bg)]"
                          >
                            <input
                              type="checkbox"
                              checked={isSelected}
                              onChange={() => toggleKnowledgeBase(knowledgeBase.id)}
                              className="h-3.5 w-3.5 accent-[var(--accent)]"
                            />
                            <span className="min-w-0 flex-1 truncate">{knowledgeBase.name}</span>
                          </label>
                        );
                      })}
                    </div>
                  </div>
                ) : null}
              </div>
              <div className="relative">
                <button
                  type="button"
                  onClick={() => canPickSkill && setIsSkillPickerOpen((current) => !current)}
                  disabled={!canPickSkill}
                  aria-label={text.skill}
                  data-testid="skill-selector"
                  className={`tool-chip max-w-[14rem] truncate rounded-full border px-3 py-1.5 text-xs transition ${
                    selectedSkill ? "is-active" : "hover:border-[var(--accent-strong)]"
                  } disabled:cursor-not-allowed disabled:opacity-55`}
                >
                  {selectedSkill?.display_name ?? text.noSkill}
                </button>
                {isSkillPickerOpen && canPickSkill ? (
                  <div className="absolute bottom-full right-0 z-30 mb-2 w-[min(20rem,calc(100vw-2rem))] rounded-2xl border border-[var(--hairline-strong)] bg-[var(--panel-bg)] p-2 shadow-[var(--shadow-float)]">
                    <button
                      type="button"
                      onClick={() => {
                        onSelectedSkillKeyChange(null);
                        setIsSkillPickerOpen(false);
                      }}
                      className="flex w-full items-center justify-between rounded-xl px-3 py-2 text-left text-xs text-[var(--ink-soft)] transition hover:bg-[var(--soft-bg)]"
                    >
                      <span>{text.noSkill}</span>
                      {!selectedSkill ? <span>✓</span> : null}
                    </button>
                    <div className="my-1 h-px bg-[var(--hairline)]" />
                    <div className="max-h-64 overflow-y-auto pr-1">
                      {readySkills.map((skill) => (
                        <button
                          key={skill.skill_key}
                          type="button"
                          data-testid={`skill-option-${skill.skill_key}`}
                          onClick={() => {
                            onSelectedSkillKeyChange(skill.skill_key);
                            setIsSkillPickerOpen(false);
                          }}
                          className="w-full rounded-xl px-3 py-2 text-left transition hover:bg-[var(--soft-bg)]"
                        >
                          <span className="flex items-center justify-between gap-2 text-xs font-medium text-[var(--ink)]">
                            <span>{skill.display_name}</span>
                            {selectedSkillKey === skill.skill_key ? <span>✓</span> : null}
                          </span>
                          <span className="mt-1 block text-[11px] leading-4 text-[var(--ink-muted)]">
                            {skill.description}
                          </span>
                        </button>
                      ))}
                    </div>
                  </div>
                ) : null}
              </div>
              <label className="tool-chip inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1.5 text-xs text-[var(--ink-soft)]">
                <span className="sr-only">{text.toolRunMode}</span>
                <select
                  aria-label={text.toolRunMode}
                  data-testid="tool-run-mode-selector"
                  value={toolRunMode}
                  onChange={(event) => onToolRunModeChange(event.target.value as ToolRunMode)}
                  disabled={isEditingUserMessage || isGenerating}
                  className="max-w-[13rem] cursor-pointer bg-transparent text-xs outline-none disabled:cursor-not-allowed"
                >
                  <option value="auto">{text.toolRunModeAuto}</option>
                  <option value="quick_chat">{text.toolRunModeQuick}</option>
                  <option value="guided_research">{text.toolRunModeResearch}</option>
                  <option value="workspace_review">{text.toolRunModeReview}</option>
                  <option value="edit_proposal">{text.toolRunModeEdit}</option>
                </select>
              </label>
              <button
                type="button"
                onClick={() => onWebSearchEnabledChange(!isWebSearchEnabled)}
                disabled={isEditingUserMessage || isGenerating}
                className={`tool-chip rounded-full border px-3 py-1.5 text-xs transition ${
                  isWebSearchEnabled ? "is-active" : "hover:border-[var(--accent-strong)]"
                }`}
              >
                {text.webSearch}
              </button>
              <button
                type="button"
                onClick={() => onDeepThinkingEnabledChange(!isDeepThinkingEnabled)}
                disabled={isEditingUserMessage || isGenerating}
                className={`tool-chip rounded-full border px-3 py-1.5 text-xs transition ${
                  isDeepThinkingEnabled ? "is-active" : "hover:border-[var(--accent-strong)]"
                }`}
              >
                {text.deepThinking}
              </button>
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
              {isUploading ? (
                <span className="text-xs text-[var(--ink-muted)]">{text.uploading}</span>
              ) : null}
            </div>
            <div className="flex shrink-0 items-center gap-2">
              {isGenerating ? (
                <button
                  type="button"
                  onClick={onStopGenerating}
                  className="inline-flex items-center justify-center rounded-full border border-[var(--danger-border)] bg-[var(--danger-bg)] px-4 py-1.5 text-sm font-medium text-[var(--danger-text)] transition hover:brightness-95"
                >
                  {text.stopGenerating}
                </button>
              ) : null}
              <button
                type="submit"
                disabled={actionsDisabled || !composer.trim()}
                className="primary-action inline-flex items-center justify-center rounded-full px-5 py-1.5 text-sm font-medium transition hover:brightness-105 disabled:cursor-not-allowed disabled:opacity-55"
              >
                {isGenerating ? text.sending : text.send}
              </button>
            </div>
          </div>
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
        className="cursor-pointer overflow-hidden rounded-2xl border border-[rgba(22,34,27,0.12)] bg-[rgba(248,244,234,0.9)]"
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
      className="inline-flex cursor-pointer items-center gap-2 rounded-full border border-[rgba(22,34,27,0.12)] bg-[rgba(248,244,234,0.9)] px-3 py-2 text-xs text-[var(--ink-soft)]"
    >
      <span>{attachmentKindLabel(item.kind, uiLanguage)}</span>
      <span className="max-w-[260px] truncate">{item.file_name}</span>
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
