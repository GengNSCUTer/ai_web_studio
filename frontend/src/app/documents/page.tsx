import { redirect } from "next/navigation";

export default async function DocumentsPage({ searchParams }: { searchParams: Promise<{ run?: string }> }) {
  const { run } = await searchParams;
  const params = new URLSearchParams({ view: "artifacts" });
  if (typeof run === "string" && /^[0-9a-f-]{36}$/i.test(run)) params.set("run", run);
  redirect(`/tasks?${params}`);
}
