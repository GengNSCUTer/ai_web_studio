import { ApprovalBody } from "./evidence";
import { request, time, statuses, type Letter } from "@/lib/assistant";
import type { Execute } from "./tasks";
export function LetterCard({
  letter: l,
  execute,
  open,
  compact,
}: {
  letter: Letter;
  compact?: boolean;
  execute: Execute;
  open?: (id: string) => void;
}) {
  return (
    <section className="card">
      {!compact && (
        <>
          <small>
            {time(l.created_at)} · {statuses[l.status] || l.status}
          </small>
          <h3>{l.title}</h3>
        </>
      )}
      <ApprovalBody letter={l} />
      <div className="tools">
        {l.status === "pending" &&
          ["approval", "skill"].includes(l.kind) &&
          ["approve", "reject"].map((a) => (
            <button
              key={a}
              className={a === "approve" ? "primary" : ""}
              onClick={() => {
                if (
                  a === "approve" &&
                  !confirm("确认批准「" + l.title + "」？")
                )
                  return;
                execute(async () => {
                  const result = await request<Letter>(
                    "inbox/" + l.id + "/" + a,
                    {},
                  );
                  if (result.status === "expired")
                    throw Error("预览已过期，请刷新后核对新审批。");
                });
              }}
            >
              {a === "approve"
                ? l.kind === "skill"
                  ? "批准技能"
                  : "仅批准本次"
                : "拒绝"}
            </button>
          ))}
        {l.kind === "skill" && l.status === "approved" && (
          <button
            onClick={() =>
              execute(async () => {
                await request("inbox/" + l.id + "/revoke", {});
              })
            }
          >
            撤回技能
          </button>
        )}
        {open && <button onClick={() => open(l.task_id)}>查看任务</button>}
      </div>
    </section>
  );
}
