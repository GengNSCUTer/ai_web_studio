"use client";
import { useState, type FormEvent } from "react";
import { request } from "@/lib/assistant";
import {
  chunkSize,
  verifySegment,
  type Segment,
  type Artifact,
} from "@/lib/deliveries";

export function ArtifactReader({
  item,
  onInvalid,
}: {
  item: Artifact;
  onInvalid: (message: string) => void;
}) {
  const [page, show] = useState<{ part: Segment; end: number }>();
  const [busy, lock] = useState(false);
  async function read(offset: number) {
    if (busy) return;
    lock(true);
    try {
      const path =
        "artifacts/" +
        encodeURIComponent(item.artifact_id) +
        "/read?offset=" +
        offset +
        "&max_chars=" +
        chunkSize;
      const part = await request<Segment>(path);
      const end = verifySegment(item, part, offset);
      show({ part, end });
    } catch (e) {
      show(undefined);
      onInvalid(e instanceof Error ? e.message : "回读失败");
    } finally {
      lock(false);
    }
  }
  function jump(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void read(Number(new FormData(event.currentTarget).get("position")) - 1);
  }
  return (
    <div className="grid min-w-0 gap-2">
      <div className="flex flex-wrap gap-3 text-[var(--accent-strong)]">
        <button
          type="button"
          disabled={busy}
          onClick={() => (page ? show(undefined) : read(0))}
        >
          {busy ? "正在读取…" : page ? "收起正文" : "分段查看正文"}
        </button>
        {!page && Number(item.total_chars) > chunkSize && (
          <button
            type="button"
            disabled={busy}
            onClick={() => read(Number(item.total_chars) - chunkSize)}
          >
            查看末段
          </button>
        )}
      </div>
      {page && (
        <div className="grid min-w-0 gap-2" inert={busy}>
          <p>
            {page.end === 0
              ? "正文为空"
              : "第 " +
                (page.part.offset + 1) +
                "–" +
                page.end +
                " 字符，共 " +
                page.part.total_chars +
                " 字符"}
          </p>
          <pre
            key={page.part.offset}
            className="max-h-72 overflow-auto whitespace-pre-wrap rounded-xl bg-[var(--control-bg)] p-3 leading-6 [overflow-wrap:anywhere]"
          >
            {page.part.content}
          </pre>
          {page.part.total_chars > chunkSize && (
            <div className="flex flex-wrap items-center gap-3 text-[var(--accent-strong)]">
              <button
                type="button"
                disabled={!page.part.offset}
                className="disabled:opacity-40"
                onClick={() => read(Math.max(0, page.part.offset - chunkSize))}
              >
                上一段
              </button>
              <button
                type="button"
                disabled={page.end >= page.part.total_chars}
                className="disabled:opacity-40"
                onClick={() => read(page.end)}
              >
                下一段
              </button>
              <form className="flex items-center gap-2" onSubmit={jump}>
                <input
                  className="w-24 rounded-lg border border-[var(--control-border)] px-2 py-1"
                  type="number"
                  required
                  name="position"
                  min={1}
                  max={page.part.total_chars}
                  aria-label="起始字符"
                  placeholder="起始字符"
                />
                <button>跳转</button>
              </form>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
