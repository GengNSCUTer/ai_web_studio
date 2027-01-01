"use client";

import { useSyncExternalStore, type ReactNode } from "react";

function subscribeTheme(change: () => void) {
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  media.addEventListener("change", change);
  return () => media.removeEventListener("change", change);
}

export function useStudioTheme(theme?: string) {
  const dark = useSyncExternalStore(subscribeTheme,
    () => window.matchMedia("(prefers-color-scheme: dark)").matches, () => false);
  return theme === "dark" || theme === "light" ? theme : dark ? "dark" : "light";
}

export function StudioPage({ children, theme }: { children: ReactNode; theme?: string }) {
  const resolved = useStudioTheme(theme);
  return (
    <main className="min-h-dvh bg-[var(--panel-bg)] text-[var(--ink-strong)] [overflow-wrap:anywhere]" data-theme={resolved}>
      {children}
    </main>
  );
}
