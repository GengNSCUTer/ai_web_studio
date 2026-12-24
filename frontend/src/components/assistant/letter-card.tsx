import { ApprovalBody } from "./evidence";
import {
  canRevokeGuide,
  request,
  time,
  statuses,
  type Letter,
} from "@/lib/assistant";
import type { Execute } from "./tasks";
export function LetterCard({
  letter: l,
  execute,
  open,
}: {
  letter: Letter;
  execute: Execute;
  open?: (id: string) => void;
}) {
  return (
    <section className="card">
      <small>
        {time(l.created_at)} ·{" "}
        {l.status === "pending"
          ? "旧审批 · 只读"
          : statuses[l.status] || l.status}
      </small>
      <h3>{l.title}</h3>

      <ApprovalBody letter={l} />
      <div className="tools">
        {canRevokeGuide(l) && (
          <button
            onClick={() =>
              execute(async () => {
                await request(
                  "inbox/" + encodeURIComponent(l.id) + "/revoke",
                  {},
                );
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
