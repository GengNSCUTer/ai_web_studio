"use client";
import Link from "next/link";
import { useFeedback } from "./feedback";
import { useRouter } from "next/navigation";
import { useState, useEffect } from "react";
import {
  legacyEnabled,
  handedOff,
  type Connection,
  type ProjectChoice,
  type Grant,
  type Task,
  type Letter,
  request,
  time,
  schedules,
  statuses,
} from "@/lib/assistant";
import { belongs, taskLink, query } from "@/lib/workspace";
import { Create, Detail, type Execute } from "../assistant/tasks";
import { LetterCard } from "../assistant/letter-card";

type Props = {
  connection: Connection;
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
  if (!id) {
    const all = await request<Task[]>("personal-tasks");
    return { tasks: all.filter((t) => belongs(project, t.project_id)) };
  }
  if (id === "new") return {};
  const detail = await request<Task & { thread_id?: string }>(
    "personal-tasks/" + encodeURIComponent(id),
  );
  if (detail.thread_id || !belongs(project, detail.project_id))
    throw Error("当前工作区内未找到此计划。");
  return { detail, grants: await request<Grant[]>("permission-grants") };
}
export function PersonalPanel({
  connection,
  view,
  project,
  projects: base,
  initialId,
}: Props) {
  const router = useRouter();
  const notify = useFeedback();
  const [projects, setProjects] = useState(base);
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
  }, [id, view, project, revision, connection]);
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
    router.push(
      taskLink("plans", id === "new" && task ? "" : project, { task }),
    );
  }
  const detail = page?.detail;
  const legacy = legacyEnabled(connection);
  const readOnly = !legacy || handedOff(detail);
  return (
    <div className="assistant panel">
      <div className="list">
        {error && <p role="alert">{error}</p>}
        {!legacy && (
          <section className="card">
            <strong>旧执行服务已停用</strong>
            <p>
              旧计划和运行记录仅供查阅。仍可撤销授权或撤回说明。未处理的旧审批保留在收件箱，需恢复旧执行服务后才能处理。
            </p>
            <Link href={taskLink("schedules", project)}>管理定时计划 →</Link>
          </section>
        )}
        {view === "plans" && (id || legacy) && (
          <div className="row">
            {id ? (
              <button onClick={() => open("")}>← 返回计划</button>
            ) : (
              legacy && (
                <button className="primary" onClick={() => open("new")}>
                  ＋ 新建任务
                </button>
              )
            )}
            {legacy && (
              <small>
                执行服务{connection.worker_online ? "在线" : "离线"} · 网关
                {connection.gateway_configured ? "已配置" : "未配置"} · 飞书
                {connection.feishu_configured ? "已配置" : "未配置"}
              </small>
            )}
          </div>
        )}
        {!page && !error && <p>加载中…</p>}
        <div className="grid min-w-0 gap-3" inert={busy}>
          {page?.letters?.length === 0 && (
            <p>暂无消息。审批、报告及异常会显示在这里。</p>
          )}
          {page?.letters?.map((letter) => (
            <LetterCard
              key={letter.id}
              readOnly={!legacy}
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
                  · {schedules[task.schedule]} {task.at}{" "}
                  {legacy && task.next_run_at
                    ? " · 下次 " + time(task.next_run_at)
                    : task.progress}
                </small>
              </span>
              <span className="tag">
                {statuses[task.status] || task.status}
              </span>
            </button>
          ))}
          {!readOnly && (id === "new" || detail?.status === "draft") ? (
            <Create
              draft={detail}
              add={(p) => setProjects((old) => old.concat(p))}
              projects={projects}
              execute={execute}
              open={open}
              project={project === "none" ? "" : project}
              feishu={connection.feishu_configured}
            />
          ) : detail ? (
            <Detail
              readOnly={readOnly}
              task={detail}
              execute={execute}
              grants={page?.grants || []}
              projects={projects}
            />
          ) : null}
        </div>
      </div>
    </div>
  );
}
