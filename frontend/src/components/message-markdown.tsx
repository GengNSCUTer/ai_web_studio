"use client";

import { memo } from "react";
import { MarkdownEnglish, MessageCodeBlock } from "./message-code-block";
import { remarkHtmlTables } from "@/lib/markdown-tables";
import "./message-markdown.css";

import rehypeKatex from "rehype-katex";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import { citationAnchorId, remarkEvidenceCitations, revealCitationTarget } from "@/lib/citations";

type MessageMarkdownProps = {
  content: string;
  english?: boolean;
  isStreaming?: boolean;
  citationMessageId?: string;
  citationLabels?: string[];
};

function normalizeMathDelimiters(markdown: string) {
  return markdown
    .split(/(```[\s\S]*?```|~~~[\s\S]*?~~~)/g)
    .map((block) => {
      if (block.startsWith("```") || block.startsWith("~~~")) {
        return block;
      }

      return block
        .split(/(`[^`\n]*`)/g)
        .map((part) => {
          if (part.startsWith("`") && part.endsWith("`")) {
            return part;
          }

          return part
            .replace(/\\\[([\s\S]*?)\\\]/g, (_, formula: string) => `\n\n$$\n${formula.trim()}\n$$\n\n`)
            .replace(/\\\(([\s\S]*?)\\\)/g, (_, formula: string) => `$${formula}$`);
        })
        .join("");
    })
    .join("");
}

export const MessageMarkdown = memo(function MessageMarkdown({
  content,
  english = false,
  isStreaming = false,
  citationMessageId = "",
  citationLabels = [],
}: MessageMarkdownProps) {
  const normalizedContent = normalizeMathDelimiters(content);

  return (
    <MarkdownEnglish.Provider value={english}>
    <div className="chat-markdown text-sm leading-7 sm:text-[15px]">
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkMath, remarkHtmlTables, [remarkEvidenceCitations, { messageId: citationMessageId, labels: citationLabels }]]}
        rehypePlugins={[rehypeKatex]}
        components={{
          h1: ({ children }) => (
            <h1 className="mt-6 mb-3 text-2xl font-semibold leading-tight first:mt-0">
              {children}
            </h1>
          ),
          h2: ({ children }) => (
            <h2 className="mt-5 mb-3 text-xl font-semibold leading-tight first:mt-0">
              {children}
            </h2>
          ),
          h3: ({ children }) => (
            <h3 className="mt-4 mb-2 text-lg font-semibold leading-tight first:mt-0">
              {children}
            </h3>
          ),
          p: ({ children }) => <p className="my-3 first:mt-0 last:mb-0">{children}</p>,
          ul: ({ children }) => (
            <ul className="my-3 list-disc space-y-1.5 pl-6 marker:text-[var(--accent-strong)]">
              {children}
            </ul>
          ),
          ol: ({ children }) => (
            <ol className="my-3 list-decimal space-y-1.5 pl-6 marker:text-[var(--accent-strong)]">
              {children}
            </ol>
          ),
          li: ({ children }) => <li className="pl-1">{children}</li>,
          blockquote: ({ children }) => (
            <blockquote className="my-4 rounded-r-2xl border-l-4 border-[var(--accent-strong)] bg-[var(--accent-soft)] px-4 py-3 text-[var(--ink-soft)]">
              {children}
            </blockquote>
          ),
          a: ({ href, children }) => (
            <a
              href={href}
              target={citationLabels.some((label) => href === `#${citationAnchorId(citationMessageId, label)}`) ? undefined : "_blank"}
              rel="noreferrer"
              onClick={(event) => {
                if (!citationLabels.some((label) => href === `#${citationAnchorId(citationMessageId, label)}`)) return;
                if (revealCitationTarget(href!)) event.preventDefault();
              }}
              className="font-medium text-[var(--accent-strong)] underline decoration-[var(--accent-ring)] underline-offset-4 transition hover:text-[var(--accent-hover)]"
            >
              {children}
            </a>
          ),
          table: ({ children }) => (
            <div tabIndex={0} className="message-table my-4 overflow-x-auto rounded-xl border border-[var(--hairline)]">
              <table className="min-w-full border-collapse bg-[var(--control-bg)] text-left text-sm">
                {children}
              </table>
            </div>
          ),
          thead: ({ children }) => (
            <thead className="bg-[var(--soft-bg)]">{children}</thead>
          ),
          th: ({ children }) => (
            <th className="border-b border-[var(--hairline)] px-4 py-3 font-semibold">
              {children}
            </th>
          ),
          td: ({ children }) => (
            <td className="border-b border-[var(--hairline)] px-4 py-3 align-top">
              {children}
            </td>
          ),
          hr: () => <hr className="my-5 border-[var(--hairline)]" />,
          pre: MessageCodeBlock,
          code: ({ children }) => (
            <code className="rounded-md bg-[var(--soft-bg)] px-1.5 py-0.5 font-mono text-[0.92em] text-[var(--accent-strong)]">
              {children}
            </code>
          ),
        }}
      >
        {normalizedContent}
      </ReactMarkdown>
      {isStreaming ? (
        <span className="ml-1 inline-block h-5 w-2 animate-pulse rounded-sm bg-[var(--accent-strong)] align-[-0.2em]" />
      ) : null}
    </div>
    </MarkdownEnglish.Provider>
  );
}, (previous, next) => {
  // 流式回答会刷新整个列表，历史正文和引用未变时不再重复解析 Markdown。
  const labels = previous.citationLabels ?? [];
  return previous.content === next.content && previous.isStreaming === next.isStreaming
    && previous.english === next.english && previous.citationMessageId === next.citationMessageId
    && labels.length === (next.citationLabels?.length ?? 0)
    && labels.every((label, i) => label === next.citationLabels?.[i]);
});
