// 临时占位、自动计划和导入历史均不能作为本人的普通问题。
export function isSavedQuestion(message: {
  role: string;
  origin?: string;
  status: string;
  isEphemeral?: boolean;
  content: string;
}) {
  return message.role === "user" && message.origin === "chat" && message.status === "done"
    && !message.isEphemeral && !!message.content.trim();
}
