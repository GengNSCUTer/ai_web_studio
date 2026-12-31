"use client";
import { Globe, ChevronDown } from "lucide-react";
import { SelectedOption } from "../chat-popover";
import { useEffect, useState } from "react";
import { request } from "@/lib/assistant";
type Policy = { project_id: string; public_research_enabled: boolean };
type Props = {
  project: string;
  onDisable?: () => void;
  children?: React.ReactNode;
};
export function ResearchPolicy({ project, onDisable, children }: Props) {
  const path =
    "workspace/research-policy?project_id=" + encodeURIComponent(project);
  const [enabled, set] = useState<boolean>();
  const [error, fail] = useState("");
  const [busy, lock] = useState(false);
  useEffect(() => {
    let stale = false;
    void request<Policy>(path)
      .then((data) => {
        if (!stale && data.project_id === project)
          set(data.public_research_enabled);
      })
      .catch(() => {
        if (!stale) fail("无法读取工作区研究开关，请刷新。");
      });
    return () => {
      stale = true;
    };
  }, [path, project]);
  async function toggle() {
    if (busy || enabled === undefined) return;
    if (
      !confirm(
        enabled
          ? "关闭该工作区的公开研究？依赖联网的计划可能受影响。"
          : "允许该工作区使用公开主题和您提供的公开链接进行联网调研？请勿提供私密信息。",
      )
    )
      return;
    fail("");
    lock(true);
    try {
      const policy = await request<Policy>(
        path,
        { public_research_enabled: !enabled },
        "PATCH",
      );
      if (policy.project_id !== project) throw Error("工作区已切换。");
      set(policy.public_research_enabled);
      if (!policy.public_research_enabled) onDisable?.();
    } catch (e) {
      fail(e instanceof Error ? e.message : "更改失败");
    } finally {
      lock(false);
    }
  }
  return (
    <div className="grid min-w-0 grid-cols-1 gap-2 rounded-xl bg-[var(--soft-bg)] p-3 text-xs leading-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <strong>
          工作区公开研究 ·{" "}
          {enabled === undefined ? "未核验" : enabled ? "已开启" : "已关闭"}
        </strong>
        <button
          type="button"
          disabled={busy || enabled === undefined}
          className="rounded-lg border border-[var(--hairline)] px-2 py-1 disabled:opacity-50"
          onClick={toggle}
        >
          {enabled ? "关闭公开研究" : "开启公开研究"}
        </button>
      </div>
      <p>
        开启后可查询公开主题或读取您明确提供的公开链接。请勿填写内部资料、个人信息或密钥。更改对整个工作区生效。
      </p>
      {error && <p role="alert">{error}</p>}
      {enabled && children}
    </div>
  );
}
export function ChatResearch({
  project,
  value,
  change,
  tools,
}: {
  project: string;
  value: string;
  change: (s: string) => void;
  tools: boolean;
}) {
  const [open, show] = useState(false);
  return (
    <>
      <button
        type="button"
        aria-expanded={open}
        className="chat-row"
        onClick={() => show(!open)}
      >
        <Globe size={16} />{value ? "已指定公开主题" : "公开研究"}<ChevronDown className="ml-auto" size={15} />
      </button>
      {value && <SelectedOption>
        <button type="button" className="chat-tag" onClick={() => change("")}>
          {tools ? "本轮公开主题 · " + value : "工具已关闭，公开主题不会发送"} ×
        </button>
      </SelectedOption>}
      {(open || value) && (
        <div className="w-full">
          {open ? (
            <ResearchPolicy
              key={project}
              project={project}
              onDisable={() => change("")}
            >
              {tools ? (
                <label>
                  仅本轮公开主题（编辑、重新生成不沿用）
                  <input
                    maxLength={160}
                    value={value}
                    onChange={(e) => change(e.target.value)}
                    placeholder="例如，光伏组件回收趋势"
                    className="mt-1 w-full rounded-lg border border-[var(--hairline)] bg-[var(--control-bg)] p-2"
                  />
                </label>
              ) : (
                <p>本轮工具已关闭，请先开启「工具调用」。</p>
              )}
            </ResearchPolicy>
          ) : (
            <p className="break-words text-xs">
              {tools
                ? "本轮公开主题 · " + value
                : "工具已关闭，公开主题不会发送"}{" "}
              <button type="button" onClick={() => change("")}>
                清除
              </button>
            </p>
          )}
        </div>
      )}
    </>
  );
}
