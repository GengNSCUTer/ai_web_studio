import assert from "node:assert/strict";
import test from "node:test";
import plugin, {names} from "./bridge/index.js";

function register(t) {
  process.env.AIWS_FEISHU_OPEN_ID = "ou_test";
  process.env.AIWS_STUDIO_BRIDGE_TOKEN = "fake-test";
  process.env.AIWS_STUDIO_BRIDGE_URL = "http://127.0.0.1:12345";
  const api = {
    on(name, hook) { this[name] = hook; },
    registerTool(factory) { this.factory = factory; },
  };
  plugin.register(api);
  t.mock.method(globalThis, "fetch", async (url, params) => {
    api.request = {url, ...JSON.parse(params.body)};
    assert.equal(params.redirect, "error");
    return Response.json({status: "ok", data: {}, message: ""});
  });
  return api;
}

test("任务会话只将工具上下文身份交给后端", async t => {
  const api = register(t);
  const context = {agentId: "studio", sessionKey: "agent:studio:aiws:run"};
  const tools = api.factory(context);
  assert.deepEqual(tools.map(tool => tool.name), names);
  assert.deepEqual(api.factory({...context, agentId: "other"}), []);
  await tools[0].execute("call", {action: "list_files", arguments: {}, session_key: "fake", open_id: "fake"});
  assert.deepEqual(api.request, {
    url: "http://127.0.0.1:12345/api/internal/assistant/tools/studio_project",
    call_id: "call", session_key: context.sessionKey, action: "list_files", arguments: {},
  });
});

test("飞书只允许本人当前私聊消息派活、查询或暂停", async t => {
  const api = register(t);
  const context = {
    agentId: "studio", sessionKey: "agent:studio:feishu:direct:ou_test",
    messageChannel: "feishu", requesterSenderId: "ou_test",
  };
  const receive = (senderId, messageId) => api.message_received(
    {senderId, messageId, sessionKey: context.sessionKey}, {channelId: "feishu"},
  );
  receive("ou_other", "wrong");
  assert.deepEqual(api.factory(context), []);
  receive("ou_test", "om_test");
  assert.deepEqual(api.factory({...context, requesterSenderId: "ou_other"}), []);
  assert.deepEqual(api.factory({...context, sessionKey: "agent:studio:feishu:group:ou_test"}), []);
  const tools = api.factory(context);
  assert.deepEqual(tools.map(tool => tool.name), ["studio_task"]);
  const tool = tools[0];
  await assert.rejects(tool.execute("call", {action: "approve", arguments: {}}));
  await tool.execute("call", {action: "list", arguments: {}, message_id: "spoof"});
  assert.equal(api.request.message_id, "om_test");
  assert.equal(api.request.open_id, "ou_test");
  receive("ou_test", "om_new");
  await assert.rejects(tool.execute("call", {action: "create", arguments: {}}));
});
