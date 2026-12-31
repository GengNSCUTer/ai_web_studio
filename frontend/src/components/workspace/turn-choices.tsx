import { SelectedOption } from "../chat-popover";
import { useId, useImperativeHandle, useState, type Ref } from "react";

type Choice = "question_history" | "parallel_analysis" | "team_mode";
export type TurnChoicesHandle = { take: () => Choice | null };

export function TurnChoices({ ref, history, parallel, team, english }: {
  ref: Ref<TurnChoicesHandle>;
  history: boolean;
  parallel: boolean;
  team: boolean;
  english: boolean;
}) {
  const [choice, setChoice] = useState<Choice | null>(null);
  const description = useId();
  // 发送时立即消费选择。切换会话、工作区或可用范围时，由父组件的 key 重置。
  useImperativeHandle(ref, () => ({
    take() {
      setChoice(null);
      return choice;
    },
  }), [choice]);

  const options = [
    {
      name: "question_history", enabled: history, title: english ? "Past questions" : "查历史问题",
      info: english
        ? "Allow this turn to search my questions in this workspace. Excerpts will be sent to the model answering this turn. Unavailable for background runs."
        : "允许本轮查找我在本工作区发过的问题。摘录将发送给本次回答模型。后台执行不使用。",
    },
    {
      name: "parallel_analysis", enabled: parallel, title: english ? "Parallel review" : "并行审阅",
      info: english
        ? "This message only. Up to 12 model requests and 12 tool calls in total. Up to 3 extra model requests may increase time and cost. Requires at least two eligible sources."
        : "仅本条消息。父子任务合计最多 12 次模型请求、12 次工具调用。审阅最多额外请求模型 3 次，可能增加耗时和费用。不足两份可用资料时仅执行主任务。",
    },
    {
      name: "team_mode", enabled: team, title: english ? "Team" : "自主协作",
      info: english
        ? "This message only. Only the lead can query selected knowledge bases. Members can only read workspace files. Simple tasks may run solo. All share the Auto budget. Extra requests may increase time and cost."
        : "仅本条消息。主任务可查已选知识库，成员只读工作区文件。按需分工，简单任务可独立完成。共用自动模式额度，额外请求可能增加耗时和费用。",
    },
  ] as const;
  return (
    <fieldset className="my-1 flex w-full min-w-0 flex-wrap gap-x-3 gap-y-1 text-xs leading-5 text-[var(--ink-soft)]">
      <legend className="pt-2 text-[var(--ink-muted)]">{english ? "For this turn only, choose at most one" : "仅本轮有效，最多选择一项"}</legend>
      {options.map(({ name, enabled, title }) => enabled && (
        <label key={name} className="flex min-h-7 cursor-pointer items-center gap-1">
          <input type="checkbox" name={name} autoComplete="off" checked={choice === name}
            aria-describedby={choice === name ? description : undefined}
            onChange={(event) => setChoice(event.currentTarget.checked ? name : null)}
            className="size-4 accent-[var(--accent-strong)]" />
          {title}
        </label>
      ))}
      {choice && <><span id={description} className="w-full">
        {options.find(({ name }) => name === choice)?.info}
      </span>
        <SelectedOption>
          <div aria-live="polite" className="w-full">
            <button type="button" className="chat-tag mr-2" onClick={() => setChoice(null)}>
              {options.find(({ name }) => name === choice)?.title} ×
            </button>
            {options.find(({ name }) => name === choice)?.info}
          </div>
        </SelectedOption>
      </>}
    </fieldset>
  );
}
