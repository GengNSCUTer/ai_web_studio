"use client";

import Link from "next/link";
import { ArrowLeft } from "lucide-react";
import { StudioMark } from "./studio-mark";
import { StudioPage } from "./studio-theme";

export function StudioStatus({ title, detail, href = "/", back = "返回首页", theme, retry = false }: {
  title: string;
  detail: string;
  href?: string;
  back?: string;
  theme?: string;
  retry?: boolean;
}) {
  return (
    <StudioPage theme={theme}>
      <div className="mx-auto flex min-h-dvh max-w-lg flex-col items-center justify-center px-6 py-12 text-center">
        <StudioMark className="mb-6 size-14" />
        <h1 className="text-2xl font-semibold tracking-tight">{title}</h1>
        <p className="mt-3 text-sm leading-6 text-[var(--ink-soft)]">{detail}</p>
        <div className="mt-7 flex flex-wrap justify-center gap-3 text-sm">
          <Link href={href} prefetch={false}
            className="inline-flex items-center gap-2 rounded-xl border border-[var(--control-border)] px-4 py-2.5 hover:bg-[var(--soft-bg)]">
            <ArrowLeft size={16} />{back}
          </Link>
          {retry && <button type="button" onClick={() => window.location.reload()} className="primary-action rounded-xl px-5 py-2.5">重新加载</button>}
        </div>
      </div>
    </StudioPage>
  );
}

export function StudioLoading() {
  return (
    <StudioPage>
      <div role="status" className="flex min-h-dvh flex-col items-center justify-center gap-4 text-sm text-[var(--ink-soft)]">
        <StudioMark className="size-10 motion-safe:animate-pulse" />
        正在加载…
      </div>
    </StudioPage>
  );
}
