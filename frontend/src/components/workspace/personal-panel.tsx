"use client";
import Link from "next/link";
import { useFeedback } from "./feedback";
import { useRouter } from "next/navigation";
import { useState, useEffect } from "react";
import {
  type ProjectChoice,
  type Grant,
  type Task,
  type Letter,
  request,
  schedules,
  statuses,
} from "@/lib/assistant";
import { belongs, taskLink, query } from "@/lib/workspace";
import { Detail, type Execute } from "../assistant/tasks";
import { LetterCard } from "../assistant/letter-card";

type Props = {
  view: string;
  project: string;
  projects: ProjectChoice[];
  initialId?: string;
};
type Page = {
  tasks?: Task[];
  letters?: Letter[];
  detail?: Task;
  grants?: Grant[];
};
async function load(view: string, project: string, id: string): Promise<Page> {
  if (view === "inbox")
    return {
      letters: await request<Letter[]>(
        "inbox?" + query({ project_id: project }),
      ),
    };
  if (!id || id === "new") {
    const all = await request<Task[]>("personal-tasks");
    return { tasks: all.filter((t) => belongs(project, t.project_id)) };
  }
  const detail = await request<Task & { thread_id?: string }>(
    "personal-tasks/" + encodeURIComponent(id),
  );
  if (detail.thread_id || !belongs(project, detail.project_id))
    throw Error("当前工作区内未找到此计划。");
  return { detail, grants: await request<Grant[]>("permission-grants") };
}
export function PersonalPanel({ view, project, projects, initialId }: Props) {
  const router = useRouter();
  const notify = useFeedback();
  const id = initialId || "";
  const [page, setPage] = useState<Page>();
  const [busy, lock] = useState(false);
  const [revision, refresh] = useState(0);
  const [error, fail] = useState("");
  useEffect(() => {
    let stale = false;
    void load(view, project, id)
      .then((data) => {
        if (!stale) {
          setPage(data);
          fail("");
        }
      })
      .catch((e) => {
        if (!stale) fail(e.message);
      });
    return () => {
      stale = true;
    };
  }, [id, view, project, revision]);
  const execute: Execute = async (operation) => {
    if (busy) return;
    lock(true);
    fail("");
    try {
      await operation();
      notify("操作已提交。");
      refresh((n) => n + 1);
    } catch (e) {
      notify(e instanceof Error ? e.message : "操作失败");
      refresh((n) => n + 1);
    } finally {
      lock(false);
    }
  };
  function open(task: string) {
    router.push(taskLink("plans", project, { task }));
  }
  const detail = page?.detail;
  return (
    <div className="assistant panel">
      <div className="list">
        {error && <p role="alert">{error}</p>}
        <section className="card">
          <strong>旧计划与审批记录</strong>
          <p>
            旧计划和审批仅供查阅。可撤销旧授权或撤回已批准的说明。新任务请在对话中保存为计划。
          </p>
          <Link href={taskLink("schedules", project)}>管理定时计划 →</Link>
        </section>
        {view === "plans" && id && id !== "new" && (
          <div className="row">
            <button onClick={() => open("")}>← 返回旧计划</button>
          </div>
        )}
        {!page && !error && <p>加载中…</p>}
        <div className="grid min-w-0 gap-3" inert={busy}>
          {page?.letters?.length === 0 && (
            <p>当前范围内暂无历史消息。</p>
          )}
          {page?.letters?.map((letter) => (
            <LetterCard
              key={letter.id}
              letter={letter}
              execute={execute}
              open={letter.thread_id ? undefined : open}
            />
          ))}
          {page?.tasks?.length === 0 && <p>当前范围内暂无旧计划。</p>}
          {page?.tasks?.map((task) => (
            <button
              key={task.id}
              className="card row"
              onClick={() => open(task.id)}
            >
              <span>
                {task.title}
                <small>
                  {projects.find((p) => p.id === task.project_id)?.name ||
                    "无项目"}{" "}
                  · {schedules[task.schedule]} {task.at} {task.progress}
                </small>
              </span>
              <span className="tag">
                原状态 · {statuses[task.status] || task.status}
              </span>
            </button>
          ))}
          {detail && (
            <Detail
              task={detail}
              execute={execute}
              grants={page?.grants || []}
              projects={projects}
            />
          )}
        </div>
      </div>
    </div>
  );
}
