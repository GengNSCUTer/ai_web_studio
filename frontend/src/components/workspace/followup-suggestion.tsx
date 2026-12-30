"use client";

import { useEffect, useRef, useState } from "react";
import { request, RequestError } from "@/lib/assistant";

type Suggestion = { condition: string | null; quotes: string[] };
type Props = {
  url: string;
  version: number;
  selected: { run_id: string; version: number; criteria: string }[];
  input?: string;
  adopt: (condition: string) => void;
  invalidate: () => void;
};

export function FollowupSuggestion({ url, version, selected, input, adopt, invalidate }: Props) {
  const pending = useRef<AbortController | null>(null);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<Suggestion>();
  const [error, setError] = useState(false);
  useEffect(() => () => pending.current?.abort(), []);

  async function suggest() {
    if (
      pending.current ||
      !confirm(
        "确定将下列 " + selected.length + " 条条件原文发送给本计划使用的聊天模型？可能产生费用。" +
          "只生成建议，不自动保存或启用。\n\n" +
          selected.map((item, i) => i + 1 + ". " + item.criteria).join("\n"),
      )
    ) return;
    const controller = new AbortController();
    pending.current = controller;
    setLoading(true);
    setError(false);
    setResult(undefined);
    const [path, query] = url.split("?");
    const sources = selected.map(({ run_id, version }) => ({ run_id, version }));
    try {
      const data = await request<Suggestion>(
        path + "/suggest?" + query,
        { expected_version: version, sources },
        "POST",
        controller.signal,
      );
      if (controller.signal.aborted) return;
      if (!Array.isArray(data?.quotes)) throw Error();
      if (data.condition === null && !data.quotes.length) setResult(data);
      else if (
        data.condition?.trim() &&
        data.quotes.length === selected.length &&
        data.quotes.every((q, i) => q.trim() && selected[i].criteria.includes(q))
      ) setResult(data);
      else setError(true);
    } catch (e) {
      if (controller.signal.aborted) return;
      if (e instanceof RequestError && [401, 403, 404, 409].includes(e.status)) invalidate();
      else setError(true);
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  const condition = result?.condition;
  return (
    <div className="grid min-w-0 gap-2 rounded-lg border p-3 [overflow-wrap:anywhere]">
      <strong>可选 · 用模型起草</strong>
      <small>
        确认后会将以下条件原文发送给本计划使用的聊天模型，可能产生费用。
        你也可以直接选择范围或手写共同条件。
      </small>
      <ol className="max-h-40 list-decimal overflow-y-auto pl-5 text-sm">
        {selected.map((item) => (
          <li key={item.run_id} className="whitespace-pre-wrap">{item.criteria}</li>
        ))}
      </ol>
      <div className="tools">
        <button disabled={loading} onClick={suggest}>
          {loading ? "正在提炼…" : "用模型提炼共同条件"}
        </button>
        {result && <button onClick={() => setResult(undefined)}>放弃建议</button>}
      </div>
      <div role="status" className="grid min-w-0 gap-1">
        {error && <p>未能安全提炼。请核对所选内容，或直接手写共同条件。</p>}
        {result && !condition && <p>未找到明确的共同条件。可以继续手写或重新选择纠正。</p>}
        {condition && (
          <>
            <strong>建议 · {condition}</strong>
            <small>请逐条核对原文摘录，尤其是数量、范围和例外。</small>
            {result.quotes.map((quote, i) => <p key={i}>依据 {i + 1} · {quote}</p>)}
            <div className="tools">
              <button onClick={() => {
                if (input?.trim() && input !== condition && !confirm("用建议替换已填写的共同条件？")) return;
                adopt(condition);
                setResult(undefined);
              }}>采用建议</button>
              <small>采用后可编辑，仍需单独保存和启用。</small>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
