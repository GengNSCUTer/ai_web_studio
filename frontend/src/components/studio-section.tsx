"use client";

import { useSyncExternalStore, type ReactNode } from "react";
import Link from "next/link";
import { ArrowLeft, BookOpen, ListChecks, Puzzle, Settings2 } from "lucide-react";
import { StudioMark } from "@/components/studio-mark";
import styles from "./studio-section.module.css";

const sections = [
  ["tasks", "任务中心", "Tasks", ListChecks],
  ["knowledge", "知识库", "Knowledge", BookOpen],
  ["plugins", "插件中心", "Plugins", Puzzle],
  ["settings", "设置", "Settings", Settings2],
] as const;

function subscribeTheme(change: () => void) {
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  media.addEventListener("change", change);
  return () => media.removeEventListener("change", change);
}

export function StudioSection({
  section, title, subtitle, actions, children, english = false, theme,
}: {
  section: typeof sections[number][0];
  title: string;
  subtitle?: string;
  actions?: ReactNode;
  children: ReactNode;
  english?: boolean;
  theme?: string;
}) {
  const dark = useSyncExternalStore(subscribeTheme,
    () => window.matchMedia("(prefers-color-scheme: dark)").matches, () => false);
  const resolved = theme === "dark" || theme === "light" ? theme : dark ? "dark" : "light";
  return (
    <div className={styles.page} data-theme={resolved} lang={english ? "en" : "zh-CN"}>
      <header className={styles.bar}>
        <div className={styles.row}>
          <Link href="/chat" className={styles.brand}>
            <StudioMark className="size-7" /> AI Web Studio
          </Link>
          <nav aria-label={english ? "Workspace" : "工作区导航"}>
            {sections.map(([key, zh, en, Icon]) => (
              <Link key={key} href={`/${key}`} prefetch={false} aria-current={section === key ? "page" : undefined}>
                <Icon size={16} aria-hidden />{english ? en : zh}
              </Link>
            ))}
          </nav>
          <Link href="/chat" className={styles.back}><ArrowLeft size={16} aria-hidden />{english ? "Back to chat" : "返回对话"}</Link>
        </div>
      </header>
      <div className={styles.content}>
        <div className={styles.heading}>
          <div className="min-w-0">
            <h1>{title}</h1>
            {subtitle && <p>{subtitle}</p>}
          </div>
          {actions}
        </div>
        {children}
      </div>
    </div>
  );
}
