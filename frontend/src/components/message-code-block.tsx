import { Check, Copy, WrapText } from "lucide-react";
import { createContext, isValidElement, useContext, useEffect, useRef, useState, type ReactNode } from "react";

export const MarkdownEnglish = createContext(false);

export function MessageCodeBlock({ children }: { children?: ReactNode }) {
  const english = useContext(MarkdownEnglish);
  const [wrap, setWrap] = useState(false);
  const [result, setResult] = useState<"copied" | "selected" | null>(null);
  const source = useRef<HTMLElement>(null);

  useEffect(() => {
    if (!result) return;
    const timer = window.setTimeout(() => setResult(null), 2200);
    return () => window.clearTimeout(timer);
  }, [result]);

  // ReactMarkdown 只在块级代码外包 pre。无语言、缩进代码也走同一个工具栏。
  if (!isValidElement<{ className?: string; children?: ReactNode }>(children)) return <pre>{children}</pre>;
  const language = children.props.className?.match(/\blanguage-(\S+)/)?.[1];
  const code = String(children.props.children ?? "").replace(/\n$/, "");
  const copyLabel = english ? "Copy code" : "复制代码";
  const wrapLabel = english ? "Wrap lines" : "自动换行";
  async function copy() {
    try {
      await navigator.clipboard.writeText(code);
      setResult("copied");
    } catch {
      const selection = window.getSelection();
      if (!selection || !source.current) return;
      selection.selectAllChildren(source.current);
      setResult("selected");
    }
  }

  return (
    <div className="message-code">
      <div className="message-code-bar">
        <span className="min-w-0 flex-1 truncate" title={language}>{language || (english ? "Code" : "代码")}</span>
        <button type="button" title={wrapLabel} aria-label={wrapLabel} aria-pressed={wrap}
          onClick={() => setWrap(!wrap)}>
          <WrapText size={15} />
        </button>
        <button type="button" onClick={() => void copy()} aria-label={copyLabel} title={copyLabel}>
          {result === "copied" ? <Check size={15} /> : <Copy size={15} />}
          <span aria-live="polite">{result === "copied" ? (english ? "Copied" : "已复制") : copyLabel}</span>
        </button>
      </div>
      {result === "selected" && <p role="status" className="px-4 py-1 text-xs">
        {english ? "Code selected. Use your device’s copy command." : "代码已选中，请使用系统复制功能。"}
      </p>}
      <pre tabIndex={0} data-wrap={wrap}><code ref={source}>{code}</code></pre>
    </div>
  );
}
