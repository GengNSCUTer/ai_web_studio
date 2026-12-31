import { ArrowUpRight, Files, ListChecks, TextQuote } from "lucide-react";
import { StudioMark } from "./studio-mark";

export function ChatWelcome({ english }: { english: boolean }) {
  return (
    <div className="chat-greeting">
      <StudioMark className="chat-logo" />
      <h1>{english ? "What would you like to explore?" : "今天想探索什么？"}</h1>
    </div>
  );
}

export function ChatSuggestions({ english, fill }: { english: boolean; fill: (prompt: string) => void }) {
  const suggestions = [
    {
      icon: TextQuote, color: "#8963e3",
      zh: ["提炼文档", "梳理要点与结论", "请帮我提炼这份文档的核心观点、关键数据和结论，并标注原文出处。\n"],
      en: ["Summarize", "Find the key points", "Summarize the main claims, data and conclusions in this document. Cite the original passages.\n"],
    },
    {
      icon: Files, color: "#4086d8",
      zh: ["对比资料", "找出异同与依据", "请用表格对比这些资料的共同点和差异，列出各自的依据，并说明哪些信息还需要核实。\n"],
      en: ["Compare", "Check the evidence", "Compare these sources in a table. Show where they agree or differ, cite the evidence and flag any gaps.\n"],
    },
    {
      icon: ListChecks, color: "#219985",
      zh: ["规划任务", "拆解步骤与时间", "请把以下目标拆成可执行的步骤，标出优先级、预计用时和每一步的完成标准。\n"],
      en: ["Plan a task", "Map out the steps", "Break this goal into steps with priorities, time estimates and completion criteria.\n"],
    },
  ];
  return (
    <div className="chat-suggestions">
      {suggestions.map(({ icon: Icon, color, zh, en }) => {
        const [title, detail, prompt] = english ? en : zh;
        return (
          <button key={title} type="button" onClick={() => fill(prompt)}>
            <span className="chat-suggestion-icon" style={{ color }}><Icon size={18} strokeWidth={1.9} /></span>
            <span>{title}<small>{detail}</small></span>
            <ArrowUpRight size={15} aria-hidden />
          </button>
        );
      })}
    </div>
  );
}
