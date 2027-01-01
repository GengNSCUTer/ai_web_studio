import { redirect } from "next/navigation";
import { getPageSession } from "@/components/studio-session";

export const dynamic = "force-dynamic";

export default async function Home() {
  const session = await getPageSession();
  if (session.fallback) return session.fallback;

  redirect("/chat");
}
