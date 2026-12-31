import type { Ref } from "react";

// 仅当前表单有效，切换范围或卸载后清除勾选。
export function ParallelChoice({
  input,
  team = false,
  onSelect,
  trial = false,
  english = false,
}: {
  input: Ref<HTMLInputElement>;
  team?: boolean;
  onSelect?: () => void;
  trial?: boolean;
  english?: boolean;
}) {
  return (
    <label className="my-1 flex w-full cursor-pointer items-start gap-2 rounded-xl border border-[var(--hairline)] bg-[var(--soft-bg)] px-3 py-2 text-xs leading-5 text-[var(--ink-soft)]">
      <input
        type="checkbox"
        ref={input}
        name={team ? "team_mode" : "parallel_analysis"}
        onChange={(e) => { if (e.currentTarget.checked) onSelect?.(); }}
        autoComplete="off"
        className="mt-0.5 size-4 shrink-0 accent-[var(--accent-strong)]"
      />
      <span>
        <strong className="mr-2 text-[var(--ink-strong)]">
          {team ? (english ? "Autonomous team" : "自主协作") :
            (english ? "Review sources in parallel" : "并行审阅资料")}
        </strong>
        {team ? (english
          ? "This message only. Only the lead can query selected knowledge bases. Members can only read workspace files. Simple tasks may run solo. All share the Auto budget. Extra requests may increase time and cost."
          : "仅本条消息。主任务可查已选知识库，成员只读工作区文件。按需分工，简单任务可独立完成。共用自动模式额度，额外请求可能增加耗时和费用。"
        ) : english ? (
          "This message only. 12 model requests and 12 tool calls in total. Up to 3 extra model requests may increase time and cost. Requires at least two eligible sources."
        ) : (
          <>
            {trial ? "仅本次试跑，自动执行不启用。" : "仅本条消息。"}
            父子任务合计最多 12 次模型请求、12 次工具调用。审阅最多额外请求模型
            3 次，可能增加耗时和费用。
            {!trial && "不足两份可用资料时仅执行主任务。"}
          </>
        )}
      </span>
    </label>
  );
}
