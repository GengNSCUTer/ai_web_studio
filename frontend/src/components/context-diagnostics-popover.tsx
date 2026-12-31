"use client";

import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ChartNoAxesColumn } from "lucide-react";
import { referenceRows } from "@/lib/context-budget";
import type { ContextBudget, ContextAttachmentChunk, ContextDiagnosticDetails } from "@/lib/types";

type StatCard = {
  key: string;
  label: string;
  value?: string;
};

type ContextDiagnosticsText = {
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

type ContextDiagnosticsPopoverProps = {
  isOpen: boolean;
  text: ContextDiagnosticsText;
  notices: string[];
  overviewStatCards: StatCard[];
  advancedStatCards: StatCard[];
  attachmentChunks: ContextAttachmentChunk[];
  contextBudget?: ContextBudget;
  memoryRetrieval?: ContextDiagnosticDetails["memory_retrieval"];
  uiLanguage?: string;
  expandedChunkKeys: string[];
  onToggleOpen: () => void;
  onClose: () => void;
  onToggleChunk: (chunkKey: string) => void;
};

export function ContextDiagnosticsPopover({
  isOpen,
  text,
  notices,
  overviewStatCards,
  advancedStatCards,
  attachmentChunks,
  contextBudget,
  memoryRetrieval,
  uiLanguage,
  expandedChunkKeys,
  onToggleOpen,
  onClose,
  onToggleChunk,
}: ContextDiagnosticsPopoverProps) {
  const [host, setHost] = useState<HTMLElement | null>(null);
  const opener = useRef<HTMLButtonElement | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (!isOpen) return;
    const panel = dialog.current!;
    panel.showModal();
    const trigger = opener.current;
    return () => {
      panel.close();
      trigger?.focus({ preventScroll: true });
    };
  }, [isOpen]);
  return (
    <div className="relative">
      <button
        type="button"
        aria-haspopup="dialog"
        onClick={(event) => {
          setHost(event.currentTarget.closest("main"));
          const menu = event.currentTarget.closest<HTMLElement>("[popover]");
          opener.current = menu?.previousElementSibling instanceof HTMLButtonElement
            ? menu.previousElementSibling : event.currentTarget;
          menu?.hidePopover();
          onToggleOpen();
        }}
        className="context-chip rounded-full border px-3 py-1.5 text-xs transition hover:border-[var(--accent-strong)]"
      >
        <ChartNoAxesColumn size={16} />{text.contextButton}
      </button>

      {isOpen && createPortal(
        <dialog ref={dialog} aria-label={text.contextPanelTitle} onCancel={onClose}
          className="m-auto flex max-h-[min(88dvh,42rem)] w-[min(92vw,44rem)] flex-col overflow-hidden rounded-[20px] border border-[var(--control-border)] bg-[var(--modal-bg)] text-[var(--ink-strong)] shadow-[var(--panel-shadow)] backdrop:bg-black/30">
          <div className="flex shrink-0 items-center justify-between gap-3 border-b border-[var(--hairline)] px-4 py-3">
            <p className="text-xs uppercase tracking-[0.18em] text-[var(--ink-muted)]">
              {text.contextPanelTitle}
            </p>
            <button
              type="button"
              onClick={onClose}
              className="rounded-full border border-[var(--control-border)] bg-[var(--control-bg)] px-3 py-1 text-[11px] text-[var(--ink-soft)] transition hover:border-[var(--accent-strong)]"
            >
              {text.closeContextPanel}
            </button>
          </div>

          <div className="min-h-0 overflow-y-auto p-4">
            {contextBudget && <BudgetOverview budget={contextBudget} english={uiLanguage === "en-US"} />}
            {overviewStatCards.length > 0 ? (
              <StatSection title={text.contextOverviewTitle} cards={overviewStatCards} />
            ) : null}

            {notices.length > 0 ? (
              <div className="mt-3 rounded-2xl border border-dashed border-[var(--control-border)] bg-[var(--soft-bg)] px-3 py-2">
                <p className="text-xs uppercase tracking-[0.18em] text-[var(--ink-muted)]">
                  {text.contextNoticesTitle}
                </p>
                <div className="mt-2 flex flex-col gap-1 text-xs leading-5 text-[var(--ink-soft)]">
                  {notices.map((notice) => (
                    <span key={notice}>{notice}</span>
                  ))}
                </div>
              </div>
            ) : null}

            {attachmentChunks.length > 0 ? (
              <div className="mt-3 rounded-2xl border border-[var(--hairline)] bg-[var(--soft-bg)] px-3 py-3">
                <p className="text-xs uppercase tracking-[0.18em] text-[var(--ink-muted)]">
                  {text.attachmentPreviewTitle}
                </p>
                <div className="mt-2 space-y-2">
                  {attachmentChunks.map((chunk) => {
                    const chunkKey = `${chunk.file_name}-${chunk.index}-${chunk.score}`;
                    const isExpanded = expandedChunkKeys.includes(chunkKey);
                    return (
                      <div
                        key={chunkKey}
                        className="rounded-2xl border border-[var(--hairline)] bg-[var(--control-bg)] px-3 py-2"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="min-w-0">
                            <p className="truncate text-sm font-medium text-[var(--ink-strong)]">
                              {chunk.file_name}
                            </p>
                            <p className="mt-1 text-[11px] text-[var(--ink-muted)]">
                              {text.attachmentPreviewMeta} #{chunk.index} · score={chunk.score} ·{" "}
                              {chunk.char_count} chars
                            </p>
                          </div>
                          <button
                            type="button"
                            onClick={() => onToggleChunk(chunkKey)}
                            className="shrink-0 rounded-full border border-[var(--control-border)] bg-[var(--control-bg)] px-3 py-1 text-[11px] text-[var(--ink-soft)] transition hover:border-[var(--accent-strong)]"
                          >
                            {isExpanded ? text.attachmentPreviewCollapse : text.attachmentPreviewExpand}
                          </button>
                        </div>
                        <p className="mt-2 whitespace-pre-wrap break-words text-xs leading-5 text-[var(--ink-soft)]">
                          {isExpanded ? chunk.expanded_preview : chunk.preview}
                        </p>
                      </div>
                    );
                  })}
                </div>
              </div>
            ) : null}

            {memoryRetrieval ? (
              <div className="mt-3 rounded-2xl border border-[var(--hairline)] bg-[var(--soft-bg)] px-3 py-3">
                <p className="text-xs text-[var(--ink-muted)]">
                  {uiLanguage === "en-US" ? "Memories included in this answer" : "本轮实际注入的长期记忆"}
                </p>
                <p className="mt-2 text-xs text-[var(--ink-soft)]">
                  {uiLanguage === "en-US" ? "Selected / included" : "选中 / 注入"}：{memoryRetrieval.selected_count ?? 0} / {memoryRetrieval.injected_count ?? 0}
                </p>
                {memoryRetrieval.injected?.map((memory) => (
                  <p key={memory.id} className="mt-2 break-all text-xs text-[var(--ink-soft)]">
                    {memory.id} · v{memory.version} · {memory.reason} · {memory.project_id ? (uiLanguage === "en-US" ? "Project" : "项目范围") : (uiLanguage === "en-US" ? "Global" : "全局")}
                  </p>
                ))}
              </div>
            ) : null}

            {advancedStatCards.length > 0 ? (
              <details className="mt-3 rounded-2xl border border-[var(--hairline)] bg-[var(--soft-bg)] px-3 py-2">
                <summary className="cursor-pointer text-xs uppercase tracking-[0.18em] text-[var(--ink-muted)]">
                  {text.contextAdvancedTitle}
                </summary>
                <StatGrid cards={advancedStatCards} className="mt-2" />
              </details>
            ) : null}
          </div>
        </dialog>,
        host ?? document.body,
      )}
    </div>
  );
}

function StatSection({ title, cards }: { title: string; cards: StatCard[] }) {
  return (
    <div>
      <p className="text-[11px] uppercase tracking-[0.18em] text-[var(--ink-muted)]">{title}</p>
      <StatGrid cards={cards} className="mt-2" />
    </div>
  );
}

function StatGrid({ cards, className = "" }: { cards: StatCard[]; className?: string }) {
  return (
    <div className={`grid gap-2 sm:grid-cols-2 ${className}`}>
      {cards.map((item) => (
        <div
          key={item.key}
          className="rounded-2xl border border-[var(--hairline)] bg-[var(--control-bg)] px-3 py-2"
        >
          <p className="text-[11px] uppercase tracking-[0.18em] text-[var(--ink-muted)]">
            {item.label}
          </p>
          <p className="mt-1 break-all text-sm font-medium text-[var(--ink-strong)]">{item.value}</p>
        </div>
      ))}
    </div>
  );
}

function BudgetOverview({ budget, english }: { budget: ContextBudget; english: boolean }) {
  const rows = referenceRows(budget, english);
  const format = new Intl.NumberFormat(english ? "en-US" : "zh-CN").format;
  return (
    <section className="mb-3 rounded-2xl border border-[var(--hairline)] bg-[var(--soft-bg)] p-3 text-xs leading-5 tabular-nums text-[var(--ink-soft)]">
      <h3 className="font-medium text-[var(--ink-strong)]">
        {english ? "Estimated input / limit" : "预估输入 / 上限"} {format(budget.input_used)} / {format(budget.input_limit)} tokens
      </h3>
      <div className="flex flex-wrap gap-x-4">
        <span>{english ? "Input remaining" : "输入剩余"} {format(budget.input_remaining)}</span>
        <span>{english ? "Output reserved" : "输出预留"} {format(budget.output_reserved)}</span>
        <span>{english ? "Context window" : "上下文窗口"} {format(budget.window)}</span>
      </div>
      {rows.length > 0 && (
        <table className="mt-2 w-full text-right">
          <thead>
            <tr>
              <th className="text-left">{english ? "Source" : "参考来源"}</th>
              <th>{english ? "Candidate" : "候选"}</th>
              <th>{english ? "Retained" : "保留"}</th>
            </tr>
          </thead>
          <tbody>
            {rows.map(({ label, requested, retained }) => (
              <tr key={label} className="border-t border-[var(--hairline)]">
                <th scope="row" className="text-left font-normal">{label}</th>
                <td>{format(requested)}</td>
                <td className="font-medium text-[var(--ink-strong)]">{format(retained)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <p className="mt-1 text-[var(--ink-muted)]">
        {english
          ? "Source counts estimate plain-text tokens only. Actual billing depends on the model provider’s usage records."
          : "各来源仅估算纯文本 token。实际收费以模型服务商的用量记录为准。"}
      </p>
    </section>
  );
}
