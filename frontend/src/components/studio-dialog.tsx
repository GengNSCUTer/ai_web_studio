"use client";

import { useLayoutEffect, useRef, type ReactNode } from "react";

export function StudioDialog({ label, onClose, children, busy = false }: {
  label: string;
  onClose: () => void;
  children: ReactNode;
  busy?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const dialog = ref.current!;
    const trigger = document.activeElement;
    dialog.showModal();
    return () => {
      dialog.close();
      // 等 React 卸载弹窗，再处理原按钮已随菜单或移动抽屉消失的情况。
      queueMicrotask(() => {
        if (document.activeElement !== document.body) return;
        if (trigger instanceof HTMLElement && trigger.isConnected && trigger.getClientRects().length) {
          trigger.focus();
        }
        if (document.activeElement === document.body && !document.querySelector("dialog[open]")) {
          const buttons = document.querySelectorAll<HTMLButtonElement>(".studio-expand, #studio-navigation button");
          Array.from(buttons).find((button) => button.getClientRects().length)?.focus();
        }
      });
    };
  }, []);

  return (
    <dialog ref={ref} aria-label={label} aria-busy={busy}
      className="studio-dialog m-auto max-h-[calc(100dvh-2rem)] w-fit max-w-[calc(100vw-2rem)] overflow-auto rounded-2xl bg-[var(--modal-bg)] text-[var(--ink-strong)] shadow-[var(--panel-shadow)] backdrop:bg-[var(--overlay-bg)] backdrop:backdrop-blur-sm"
      onCancel={(event) => {
        event.preventDefault();
        if (!busy) onClose();
      }}>
      {children}
    </dialog>
  );
}
