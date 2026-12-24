import { redirect } from "next/navigation";
import { cookies } from "next/headers";
import { AuthScreen } from "@/components/auth-screen";
import { AUTH_COOKIE_NAME } from "@/lib/auth";
import { fetchBackendJson } from "@/lib/server-backend";
import type { User } from "@/lib/types";

export const dynamic = "force-dynamic";

export default async function Home() {
  const cookieStore = await cookies();
  const token = cookieStore.get(AUTH_COOKIE_NAME)?.value;

  if (!token) {
    return <AuthScreen />;
  }

  try {
    await fetchBackendJson<User>("/api/auth/me", token);
  } catch {
    return <AuthScreen initialError="登录状态已失效，请重新登录。" />;
  }

  redirect("/chat");
}
