import {execve} from "node:process";
import {resolve} from "node:path";

const env = process.env;
if (process.argv[2] === "start" && (env.AIWS_LEGACY_EXECUTION ?? "1") !== "1") throw Error("旧执行已停用");
for (const key of ["OPENCLAW_TOKEN", "STUDIO_BRIDGE_TOKEN", "OPENCLAW_API_KEY", "OPENCLAW_MODEL"]) {
  if (!env["AIWS_" + key]?.trim()) throw Error("缺少 AIWS_" + key);
}
if (env.AIWS_STUDIO_BRIDGE_TOKEN === env.AIWS_OPENCLAW_TOKEN) throw Error("两个服务令牌必须独立");
function localPort(url, scheme) {
  const match = new RegExp("^" + scheme + "://127[.]0[.]0[.]1:([1-9][0-9]{0,4})$").exec(url);
  if (!match || Number(match[1]) > 65535) throw Error("必须使用 127.0.0.1 和有效端口");
  return match[1];
}
const port = localPort(env.AIWS_OPENCLAW_URL, "ws");
localPort(env.AIWS_STUDIO_BRIDGE_URL, "http");
await import("./config.mjs");
const args = process.argv[2] === "start" ? ["gateway", "run", "--port", port] : ["config", "validate"];
execve(process.execPath, [process.execPath, resolve("node_modules/openclaw/openclaw.mjs"), ...args], env);
