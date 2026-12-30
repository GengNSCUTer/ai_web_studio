// 每个标签页只记录尚未收到有效响应的请求标识。取消预览不会撤销已发出的请求。
export function handoffKey(account: string, project: string, run: string) {
  return "handoff:" + JSON.stringify([account, project, run]);
}

export function reserveHandoff(key: string, pending: string | null, separate: boolean) {
  if (sessionStorage.getItem(key) !== pending)
    throw Error("续办状态已变化，请重新核对。");
  if (pending && !separate) return pending;
  const id = crypto.randomUUID();
  sessionStorage.setItem(key, id);
  if (sessionStorage.getItem(key) !== id) throw Error("无法保存续办请求。");
  return id;
}

export function finishHandoff(key: string, id: string) {
  if (sessionStorage.getItem(key) === id) sessionStorage.removeItem(key);
}
