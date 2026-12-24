"use client";
import { ApprovalBody } from "./evidence";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import {
  eventCursor,
  newKey,
  request,
  time,
  statuses,
  schedules,
  type Task,
  type Grant,
  type Letter,
  type Message,
  type Connection,
  type ProjectChoice,
} from "@/lib/assistant";
import { useFiles, Create, Detail, type Execute } from "./tasks";
import "./assistant.css";

const paths = {
  chat: "M5 18l-2 3V6q0-3 3-3h12q3 0 3 3v9q0 3-3 3H5M8 9h8M8 13h5",
  tasks:
    "M5 5h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V7q0-2 2-2M3 10h18M8 3v4M16 3v4M8 15l3 3 5-5",
  inbox: "M2 13l4-9h12l4 9v7H2zM2 13h6l2 3h4l2-3h6",
  send: "M12 20V4M5 11l7-7 7 7",
  star: "M12 2Q13 11 22 12Q13 13 12 22Q11 13 2 12Q11 11 12 2Z",
};
function Icon({ name }: { name: keyof typeof paths }) {
  return (
    <svg
      aria-hidden="true"
      width="19"
      height="19"
      viewBox="0 0 24 24"
      stroke="currentColor"
      strokeWidth="1.7"
      fill="none"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <path d={paths[name]} />
    </svg>
  );
}
const tabs = { chat: "助手对话", tasks: "任务计划", inbox: "收件箱" };
type Tab = keyof typeof tabs;
type Feed = {
  tasks: Task[];
  detail?: Task;
  grants: Grant[];
  messages: Message[];
  letters: Letter[];
  connection: Connection;
};
function useFeed(initial: Connection, id: string, revision: number) {
  const [feed, set] = useState<Feed>({
    tasks: [],
    grants: [],
    messages: [],
    letters: [],
    connection: initial,
  });
  const [error, fail] = useState("");
  useEffect(() => {
    let stopped = false;
    let timer: number;
    let cursor: number | undefined;
    let checked = 0;
    let connection = initial;
    async function refresh() {
      try {
        if (Date.now() - checked > 25000) {
          connection = await request<Connection>("assistant/status");
          checked = Date.now();
        }
        if (!connection.enabled) {
          location.reload();
          return;
        }
        const next =
          cursor === undefined
            ? (connection.last_event_id ?? 0)
            : await eventCursor(cursor);
        if (stopped) return;
        if (cursor === next) {
          set((old) =>
            old.connection === connection ? old : { ...old, connection },
          );
          fail("");
          return;
        }
        const [tasks, messages, letters, detail, grants] = await Promise.all([
          request<Task[]>("personal-tasks"),
          request<Message[]>("assistant/messages"),
          request<Letter[]>("inbox"),
          id ? request<Task>("personal-tasks/" + id) : undefined,
          id ? request<Grant[]>("permission-grants") : [],
        ]);
        if (!stopped) {
          cursor = next;
          set({ tasks, messages, letters, detail, grants, connection });
          fail("");
        }
      } catch (e) {
        if (!stopped) fail(e instanceof Error ? e.message : "同步失败");
      } finally {
        if (!stopped)
          timer = window.setTimeout(refresh, document.hidden ? 20000 : 3500);
      }
    }
    void refresh();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [id, revision, initial]);
  return { feed, error };
}
export function Assistant({
  initial,
  user,
  projects: initialProjects,
}: {
  initial: Connection;
  user: string;
  projects: ProjectChoice[] | null;
}) {
  const [projects, setProjects] = useState(initialProjects);
  const [tab, go] = useState<Tab>("chat");
  const [id, select] = useState("");
  const [creating, create] = useState(false);
  const [thread, change] = useState("");
  const [project, workspace] = useState("");
  const files = useFiles(tab === "chat" ? project : "", projects?.length);
  const [chosen, choose] = useState<string[]>([]);
  const [draft, edit] = useState("");
  const [revision, refresh] = useState(0);
  const [busy, lock] = useState(false);
  const [error, fail] = useState("");
  const [key, renew] = useState("");
  const { feed, error: sync } = useFeed(initial, id, revision);
  const { connection, tasks, messages, letters, detail, grants } = feed;
  const pending = letters.filter(
    (l) => l.status === "pending" && ["approval", "skill"].includes(l.kind),
  );
  const history = messages.filter((m) => m.thread_id === thread);
  const latest = history.at(-1);
  const threads = new Map<string, Message>();
  for (const m of messages)
    if (m.role === "user" && !threads.has(m.thread_id))
      threads.set(m.thread_id, m);
  const bottom = useRef<HTMLDivElement>(null);
  useEffect(() => {
    bottom.current?.scrollIntoView({ block: "nearest" });
  }, [latest?.id, tab]);
  const execute: Execute = async (op) => {
    if (busy) return;
    lock(true);
    fail("");
    try {
      await op();
      refresh((n) => n + 1);
    } catch (e) {
      fail(e instanceof Error ? e.message : "操作失败，请重试。");
    } finally {
      lock(false);
    }
  };
  function navigate(next: Tab, task = "", add = false) {
    go(next);
    select(task);
    create(add);
    fail("");
  }
  function chat(m?: Message) {
    navigate("chat");
    change(m?.thread_id || "");
    choose([]);
    workspace(m?.project_id || "");
    edit("");
    renew("");
  }
  function send() {
    if (!draft.trim()) return;
    const token = key || newKey();
    renew(token);
    execute(async () => {
      const result = await request<{ thread_id: string }>(
        "assistant/messages",
        {
          content: draft.trim(),
          file_ids: chosen,
          thread_id: thread || null,
          project_id: project || null,
          idempotency_key: token,
        },
      );
      change(result.thread_id);
      choose([]);
      edit("");
      renew("");
    });
  }
  const ready = connection.gateway_configured && connection.worker_online;
  return (
    <main className="assistant">
      <aside inert={busy}>
        <div className="brand">
          <i>
            <Icon name="star" />
          </i>
          AI Web Studio
        </div>
        <nav>
          {(Object.keys(tabs) as Tab[]).map((k) => (
            <button
              key={k}
              aria-current={tab === k ? "page" : undefined}
              onClick={() => navigate(k)}
            >
              <Icon name={k} />
              {tabs[k]}
              {k === "inbox" && !!pending.length && <b>{pending.length}</b>}
            </button>
          ))}
        </nav>
        <div className="recent">
          <small>最近对话</small>
          {Array.from(threads.values())
            .reverse()
            .slice(0, 15)
            .map((m) => (
              <button key={m.id} title={m.content} onClick={() => chat(m)}>
                {m.content}
              </button>
            ))}
        </div>
        <footer>
          <div className="links">
            <Link href="/chat">智能问答</Link>
            <Link href="/knowledge">知识库</Link>
            <Link href="/settings">设置</Link>
            <Link href="/?view=studio">原工作台 ↗</Link>
          </div>
          <div className="account">
            <b>{user.slice(0, 1).toUpperCase()}</b>
            <span>{user}</span>
          </div>
        </footer>
      </aside>
      <div className="stage">
        <header inert={busy}>
          <h1>{tabs[tab]}</h1>
          <details className="network">
            <summary>
              <em data-live={ready && !sync} />
              {sync ? "同步中断" : ready ? "服务就绪" : "检查连接"} ⌄
            </summary>
            <section className="card">
              <p>
                助手网关　{connection.gateway_configured ? "已配置" : "未配置"}
              </p>
              <p>执行服务　{connection.worker_online ? "在线" : "离线"}</p>
              <p>
                飞书通知　{connection.feishu_configured ? "已配置" : "未配置"}
              </p>
              <button onClick={() => refresh((n) => n + 1)}>重新检查</button>
            </section>
          </details>
          {tab === "chat" && <button onClick={() => chat()}>＋ 新对话</button>}
        </header>
        {(sync || error || !projects) && (
          <div role="alert">
            {error || sync || "工作区读取失败，请刷新重试。"}
          </div>
        )}
        <div className="content" key={tab + id + creating} inert={busy}>
          {tab === "chat" ? (
            <div className={"conversation " + (!thread ? "blank" : "")}>
              <select
                className="mobile"
                aria-label="最近对话"
                value={thread}
                onChange={(e) => chat(threads.get(e.target.value))}
              >
                <option value="">最近对话</option>
                {Array.from(threads.values())
                  .reverse()
                  .map((m) => (
                    <option value={m.thread_id} key={m.id}>
                      {m.content.slice(0, 32)}
                    </option>
                  ))}
              </select>
              {!thread ? (
                <div className="welcome">
                  <i>
                    <Icon name="star" />
                  </i>
                  <h2>今天想完成什么？</h2>
                  <p>直接提问，或把需要定期跟进的事交给助手。</p>
                </div>
              ) : (
                <div className="history">
                  {history.map((m) => (
                    <article
                      key={m.id}
                      className={m.role === "user" ? "mine" : ""}
                    >
                      <small>
                        {m.role === "user" ? "我" : "个人助手"}　
                        {time(m.created_at)}
                      </small>
                      <div className="prose">{m.content}</div>
                    </article>
                  ))}
                  {!latest
                    ? "正在同步对话…"
                    : latest.role === "user" && (
                        <small aria-live="polite">
                          {statuses[latest.run_status || ""] || "已提交"} ·
                          可在收件箱查看进展
                        </small>
                      )}
                  <div ref={bottom} />
                </div>
              )}
              <form
                className="compose"
                onSubmit={(e) => {
                  e.preventDefault();
                  send();
                }}
              >
                <textarea
                  aria-label="消息"
                  placeholder="给个人助手发消息…"
                  rows={3}
                  maxLength={32000}
                  value={draft}
                  onChange={(e) => {
                    edit(e.target.value);
                    renew("");
                  }}
                  onKeyDown={(e) => {
                    if (
                      e.key === "Enter" &&
                      !e.shiftKey &&
                      !e.nativeEvent.isComposing
                    ) {
                      e.preventDefault();
                      send();
                    }
                  }}
                />
                {project && (
                  <details className="attach">
                    <summary>本次授权读取 · {chosen.length} 个文件</summary>
                    <section className="card files">
                      {files?.length
                        ? files.map((f) => (
                            <label key={f.id}>
                              <input
                                type="checkbox"
                                checked={chosen.includes(f.id)}
                                onChange={(e) => {
                                  choose(
                                    e.target.checked
                                      ? [...chosen, f.id]
                                      : chosen.filter((id) => id !== f.id),
                                  );
                                  renew("");
                                }}
                              />
                              {f.file_name}
                            </label>
                          ))
                        : files === null
                          ? "读取失败，请重新选择工作区"
                          : files
                            ? "暂无文件，可在任务计划中新建任务并上传"
                            : "正在读取文件…"}
                    </section>
                  </details>
                )}
                <div className="row">
                  <select
                    aria-label="关联工作区"
                    value={project}
                    disabled={!!thread}
                    onChange={(e) => {
                      workspace(e.target.value);
                      choose([]);
                      renew("");
                    }}
                  >
                    <option value="">不关联工作区</option>
                    {projects?.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name}
                      </option>
                    ))}
                  </select>
                  <button
                    className="primary"
                    aria-label="发送"
                    disabled={!draft.trim() || busy}
                  >
                    <Icon name="send" />
                  </button>
                </div>
              </form>
              {!thread && (
                <div className="tools">
                  <button onClick={() => navigate("tasks", "", true)}>
                    <Icon name="tasks" />
                    新建任务计划
                  </button>
                  <button onClick={() => navigate("inbox")}>
                    <Icon name="inbox" />
                    {pending.length
                      ? pending.length + " 项待确认"
                      : "查看收件箱"}
                  </button>
                </div>
              )}
              {!ready && <small>服务尚未就绪，消息可能无法及时处理。</small>}
            </div>
          ) : (
            <div className="list">
              {tab === "tasks" ? (
                <>
                  <div className="row">
                    {creating || id ? (
                      <button onClick={() => navigate("tasks")}>
                        ← 全部任务
                      </button>
                    ) : (
                      <h2>我的任务</h2>
                    )}
                    {!creating && !id && (
                      <button className="primary" onClick={() => create(true)}>
                        ＋ 新建任务
                      </button>
                    )}
                  </div>
                  {creating ||
                  (id && detail?.id === id && detail.status === "draft") ? (
                    <Create
                      key={id}
                      draft={id ? detail : undefined}
                      add={(p) => setProjects((old) => [...(old || []), p])}
                      projects={projects || []}
                      execute={execute}
                      open={(id) => navigate("tasks", id)}
                      project={id ? "" : project}
                      feishu={connection.feishu_configured}
                    />
                  ) : id ? (
                    detail?.id === id ? (
                      <Detail
                        key={id}
                        task={detail}
                        execute={execute}
                        grants={grants}
                        projects={projects || []}
                      />
                    ) : (
                      <p>正在加载…</p>
                    )
                  ) : (
                    <>
                      {!tasks.length && (
                        <p className="empty">
                          还没有任务。创建一个计划，定期整理资料或生成报告。
                        </p>
                      )}
                      {tasks.map((t) => (
                        <button
                          key={t.id}
                          className="card row"
                          onClick={() => select(t.id)}
                        >
                          <span>
                            {t.title}
                            <small>
                              {schedules[t.schedule]} {t.at} ·{" "}
                              {t.next_run_at
                                ? "下次 " + time(t.next_run_at)
                                : t.progress || "查看详情"}
                            </small>
                          </span>
                          <span className="tag">
                            {statuses[t.status] || t.status}
                          </span>
                        </button>
                      ))}
                    </>
                  )}
                </>
              ) : (
                <>
                  <h2>
                    {pending.length
                      ? "待确认 · " + pending.length
                      : "审批与报告"}
                  </h2>
                  {!letters.length && (
                    <p className="empty">
                      暂无消息。审批请求、运行结果和异常会显示在这里。
                    </p>
                  )}
                  {[
                    ...pending,
                    ...letters.filter((l) => !pending.includes(l)),
                  ].map((l) => (
                    <section key={l.id} className="card">
                      <small>
                        {time(l.created_at)} · {statuses[l.status] || l.status}
                      </small>
                      <h3>{l.title}</h3>
                      <ApprovalBody letter={l} />
                      <div className="tools">
                        {pending.includes(l) &&
                          ["approve", "reject"].map((a) => (
                            <button
                              key={a}
                              className={a === "approve" ? "primary" : ""}
                              onClick={() =>
                                execute(async () => {
                                  if (
                                    a === "approve" &&
                                    !confirm("确认批准「" + l.title + "」？")
                                  )
                                    return;
                                  await request("inbox/" + l.id + "/" + a, {});
                                })
                              }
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
                        {tasks.some((t) => t.id === l.task_id) && (
                          <button onClick={() => navigate("tasks", l.task_id)}>
                            查看任务
                          </button>
                        )}
                      </div>
                    </section>
                  ))}
                </>
              )}
            </div>
          )}
        </div>
      </div>
    </main>
  );
}
