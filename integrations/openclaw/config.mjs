import {resolve} from "node:path";
import {writeFileSync} from "node:fs";
import {names} from "./bridge/index.js";

const env = process.env;
const state = env.OPENCLAW_STATE_DIR;
const owner = env.AIWS_FEISHU_OPEN_ID;
const feishu = [owner, env.AIWS_FEISHU_APP_ID, env.AIWS_FEISHU_APP_SECRET];
if (feishu.some(Boolean) && (!feishu.every(Boolean) || !/^ou_[a-zA-Z0-9_-]{1,125}$/.test(owner))) {
  throw Error("飞书需要同时配置本人 Open ID、应用 ID 和密钥");
}
const model = env.AIWS_OPENCLAW_MODEL;
const base = new URL(env.AIWS_OPENCLAW_BASE_URL);
if ((base.protocol !== "https:" && !(base.protocol === "http:" && base.hostname === "127.0.0.1"))
    || base.username || base.password || base.search || base.hash) throw Error("模型地址需要 HTTPS 或本机回环 HTTP");

const config = {
  // 只保留 Supervisor 采集的警告与错误，沿用内置凭据脱敏并遮盖飞书标识。
  logging: {level: "silent", consoleLevel: "warn", redactPatterns: ["(?:ou|om|oc)_[a-zA-Z0-9_-]+"]},
  gateway: {
    mode: "local", bind: "loopback", controlUi: {enabled: false},
    auth: {mode: "token", token: "${AIWS_OPENCLAW_TOKEN}"},
  },
  discovery: {mdns: {mode: "off"}},
  update: {checkOnStart: false, auto: {enabled: false}},
  cron: {enabled: false},
  memory: {search: {enabled: false}},
  browser: {enabled: false},
  commands: {native: false, nativeSkills: false, text: false, bash: false, config: false, restart: false},
  session: {dmScope: "per-channel-peer"},
  tools: {allow: names, toolSearch: false, codeMode: false, elevated: {enabled: false}, exec: {security: "deny"}},
  agents: {
    defaults: {
      systemAgent: {agentId: "studio"}, workspace: resolve(state, "workspace"), skipBootstrap: true,
      skills: [], model: {primary: "studioapi/" + model},
    },
    entries: {studio: {}},
  },
  models: {providers: {studioapi: {
    api: "openai-completions", baseUrl: base.href, apiKey: "${AIWS_OPENCLAW_API_KEY}",
    models: [{id: model, name: model}],
  }}},
  plugins: {
    allow: ["studio-bridge", "openai", ...(owner ? ["feishu"] : [])],
    slots: {memory: "none"},
    load: {paths: [resolve(import.meta.dirname, "bridge"), ...(owner ? [resolve(state, "node_modules/@openclaw/feishu")] : [])]},
    entries: {"studio-bridge": {enabled: true}},
  },
  channels: owner ? {feishu: {
    enabled: true, appId: "${AIWS_FEISHU_APP_ID}", appSecret: "${AIWS_FEISHU_APP_SECRET}",
    connectionMode: "websocket", dmPolicy: "allowlist", allowFrom: [owner], groupPolicy: "disabled",
    configWrites: false, reactionNotifications: "off", typingIndicator: false, resolveSenderNames: false,
    tools: {doc: false, chat: false, wiki: false, drive: false, perm: false, scopes: false, bitable: false},
  }} : {},
};
writeFileSync(env.OPENCLAW_CONFIG_PATH, JSON.stringify(config, null, 2), {mode: 0o600});
