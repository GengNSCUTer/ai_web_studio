import type { Ref } from "react";

export function ParallelChoice({ input }: { input: Ref<HTMLInputElement> }) {
  return (
    <label className="my-1 flex w-full cursor-pointer items-start gap-2 rounded-xl border border-[var(--hairline)] bg-[var(--soft-bg)] px-3 py-2 text-xs leading-5 text-[var(--ink-soft)]">
      <input
        type="checkbox"
        ref={input}
        name="parallel_analysis"
        autoComplete="off"
        className="mt-0.5 size-4 shrink-0 accent-[var(--accent-strong)]"
      />
      <span>
        <strong className="mr-2 text-[var(--ink-strong)]">并行审阅资料</strong>
        仅本次试跑，自动执行不启用。父子任务合计最多 12 次模型请求、12 次工具调用。
        审阅最多额外请求模型 3 次，可能增加耗时和费用。
      </span>
    </label>
  );
}
