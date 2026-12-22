// Next 已解码动态路由参数。禁止二次编码、分隔符和 URL 规范化改变上游路由。
export function publicApiPath(parts: string[]) {
  if (
    !parts.length ||
    parts[0].toLowerCase() === "internal" ||
    parts.some(
      (part) =>
        !part || part === "." || part === ".." || /[%/\\?#\s]/.test(part),
    )
  )
    return null;
  return "/api/" + parts.map(encodeURIComponent).join("/");
}
