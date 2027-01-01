import "server-only";

import { cookies } from "next/headers";
import { AUTH_COOKIE_NAME } from "@/lib/auth";
import { fetchBackend } from "@/lib/backend";
import type { User } from "@/lib/types";
import { AuthScreen } from "./auth-screen";
import { StudioStatus } from "./studio-status";

export async function getPageSession() {
  const token = (await cookies()).get(AUTH_COOKIE_NAME)?.value;
  if (!token) return { fallback: <AuthScreen /> };

  try {
    const response = await fetchBackend("/api/auth/me", {
      headers: { authorization: `Bearer ${token}` },
    });
    if (response.status === 401) {
      return { fallback: <AuthScreen initialError="登录状态已失效，请重新登录。" /> };
    }
    if (response.ok) {
      const currentUser = (await response.json()) as User;
      if (currentUser?.id) return { token, currentUser };
    }
  } catch {
    // 网络异常或响应不可解析时保留原会话，页面只显示可重试的通用提示。
  }
  return { fallback: <StudioStatus title="暂时无法验证登录状态" detail="请检查网络连接，稍后重新加载页面。" retry /> };
}
