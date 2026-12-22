const actions = {
  studio_project: "list_files(), read_file(file_id)",
  studio_knowledge: "search(query) 搜索项目知识库，search(query,knowledge_base_id) 限定单库",
  studio_memory: "search(query), suggest_skill(title,instructions)",
  studio_web: "fetch(url)",
  studio_sandbox: "run_script(skill_key,release,script_path,file_ids), run_code(code,file_ids), status(job_id)",
  studio_document: "update_report(content,expected_revision_id)",
  studio_task: "progress(summary), list(), pause(task_id), create(title,goal,project_id)，新任务须在 Web 确认。可选 schedule=manual|daily|weekdays|once，at=HH:MM，once_at=含时区时间，timezone，file_ids，urls，report_file_id，notify_feishu。",
};
export const names = Object.keys(actions);

function result(value) {
  return {content: [{type: "text", text: JSON.stringify(value)}], details: value};
}

async function forward(name, body, signal) {
  const base = process.env.AIWS_STUDIO_BRIDGE_URL;
  const token = process.env.AIWS_STUDIO_BRIDGE_TOKEN;
  if (!token || !/^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}$/.test(base)) throw Error("内部工具服务未配置");
  const timeout = AbortSignal.timeout(90000);
  const response = await fetch(`${base}/api/internal/assistant/tools/${name}`, {
    method: "POST", redirect: "error",
    headers: {"Content-Type": "application/json", Authorization: `Bearer ${token}`},
    body: JSON.stringify(body),
    signal: signal ? AbortSignal.any([timeout, signal]) : timeout,
  });
  if (!response.ok) throw Error(`内部工具请求失败 (${response.status})`);
  return result(await response.json());
}

export default {
  id: "studio-bridge",
  register(api) {
    const owner = process.env.AIWS_FEISHU_OPEN_ID;
    const direct = owner && `agent:studio:feishu:direct:${owner.toLowerCase()}`;
    // 工具工厂没有 messageId。只从官方渠道的入站事件读取，创建工具时固定本轮消息。
    let inbound;
    api.on("message_received", (event, ctx) => {
      if (direct && ctx.channelId === "feishu" && (event.sessionKey ?? ctx.sessionKey) === direct
          && event.senderId === owner && event.messageId) {
        inbound = {id: event.messageId, expires: Date.now() + 600000};
      }
    });
    api.registerTool(ctx => {
      const session = ctx.sessionKey;
      const web = /^agent:studio:aiws:[a-zA-Z0-9_-]+$/.test(session);
      const dm = direct && session === direct && ctx.messageChannel === "feishu"
        && ctx.requesterSenderId === owner && inbound?.expires > Date.now() && inbound;
      if (ctx.agentId !== "studio" || (!web && !dm)) return [];
      return (web ? names : ["studio_task"]).map(name => ({
        name, label: name,
        description: (web ? actions[name] : actions[name].replace("progress(summary), ", ""))
          + "。action 传操作名，arguments 传命名参数对象。waiting 时停止操作，等待 Web 处理。",
        parameters: {
          type: "object", required: ["action", "arguments"], additionalProperties: false,
          properties: {action: {type: "string"}, arguments: {type: "object", additionalProperties: true}},
        },
        async execute(callId, params, signal) {
          ctx.assertInvocationCurrent?.();
          if (dm && (dm !== inbound || dm.expires <= Date.now() || !["list", "pause", "create"].includes(params.action))) {
            throw Error("飞书私聊仅允许当前本人消息查询、暂停或提交任务草稿");
          }
          return forward(name, {
            session_key: session, call_id: callId, action: params.action, arguments: params.arguments,
            ...(dm ? {open_id: owner, message_id: dm.id} : {}),
          }, signal);
        },
      }));
    }, {names});
  },
};
