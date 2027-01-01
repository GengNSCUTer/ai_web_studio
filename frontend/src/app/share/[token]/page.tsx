import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { ArrowUpRight, Paperclip } from "lucide-react";
import { MessageMarkdown } from "@/components/message-markdown";
import { StudioMark } from "@/components/studio-mark";
import { StudioPage } from "@/components/studio-theme";
import { StudioStatus } from "@/components/studio-status";
import { fetchBackend } from "@/lib/backend";
import type { PublicConversationShare } from "@/lib/types";

export const dynamic = "force-dynamic";
export const metadata: Metadata = {
  title: "分享的对话 · AI Web Studio",
  robots: { index: false, follow: false },
  referrer: "no-referrer",
};

async function fetchShare(token: string): Promise<PublicConversationShare | null> {
  const response = await fetchBackend(`/api/shares/${encodeURIComponent(token)}`);
  if (response.status === 404 || response.status === 410) return null;
  if (!response.ok) throw new Error("无法读取分享内容");
  return response.json();
}

const timeFormat = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
  timeZone: "Asia/Shanghai",
});

function ShareTime({ value }: { value: string | null }) {
  if (!value || !Number.isFinite(Date.parse(value))) return null;
  return <time dateTime={value}>{timeFormat.format(new Date(value))}</time>;
}

export default async function SharePage({ params }: { params: Promise<{ token: string }> }) {
  const { token } = await params;
  let share: PublicConversationShare | null;
  try {
    share = await fetchShare(token);
  } catch {
    return <StudioStatus title="暂时无法加载对话" detail="服务暂时不可用，请稍后重试。" retry />;
  }
  if (!share) notFound();

  return (
    <StudioPage>
      <header className="flex items-center justify-between border-b border-[var(--hairline)] px-4 py-3 sm:px-8">
        <span className="flex items-center gap-2 font-semibold tracking-tight"><StudioMark className="size-7" />AI Web Studio</span>
        <Link href="/" prefetch={false} className="flex items-center gap-1 rounded-lg px-2 py-2 text-sm text-[var(--accent-strong)] hover:bg-[var(--accent-soft)]">
          打开工作台<ArrowUpRight size={16} />
        </Link>
      </header>
      <section className="mx-auto max-w-3xl space-y-8 px-5 pt-8 pb-16 sm:px-6 sm:pt-12">
        <header className="border-b border-[var(--hairline)] pb-6">
          <p className="text-sm font-medium text-[var(--accent-strong)]">分享的对话</p>
          <h1 className="mt-2 text-2xl text-balance font-semibold tracking-tight sm:text-3xl">{share.title}</h1>
          <div className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-sm text-[var(--ink-soft)]">
            <span>{share.model_name}</span>
            <ShareTime value={share.updated_at || share.created_at} />
          </div>
        </header>
        {!share.messages.length && <p className="text-center text-sm text-[var(--ink-soft)]">这段对话还没有消息。</p>}
        {share.messages.map((message) => {
          const user = message.role === "user";
          return (
            <article key={message.id} className={user ? "ml-auto w-fit max-w-[92%] rounded-2xl bg-[var(--message-user-bg)] px-4 py-3" : ""}>
              <div className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-[var(--ink-soft)]">
                <span className="flex items-center gap-2 text-sm font-medium text-[var(--ink-strong)]">
                  {!user && <StudioMark className="size-6" />}{user ? "用户" : "助手"}
                </span>
                <ShareTime value={message.created_at} />
              </div>
              {user ? <p className="text-[15px] leading-7 whitespace-pre-wrap">{message.content}</p>
                : <MessageMarkdown content={message.content} />}
              {message.attachments?.map((attachment) => (
                <p key={attachment.id} className="mt-3 flex items-start gap-1.5 text-xs leading-5 text-[var(--ink-soft)]">
                  <Paperclip size={14} className="mt-0.5 shrink-0" />{attachment.file_name}
                </p>
              ))}
            </article>
          );
        })}
      </section>
    </StudioPage>
  );
}
