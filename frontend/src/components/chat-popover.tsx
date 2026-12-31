import { createContext, useContext, useEffect, useId, useRef, type ReactNode } from "react";
import { createPortal } from "react-dom";

// 保留菜单内的本轮选项实例，收起时仍在输入区显示授权范围。
export const ComposerSummary = createContext<HTMLDivElement | null>(null);
export function SelectedOption({ children }: { children: ReactNode }) {
  const target = useContext(ComposerSummary);
  return target ? createPortal(children, target) : null;
}

export function ChatPopover({ label, trigger, active, children }: {
  label: string;
  trigger: ReactNode;
  active?: boolean;
  children: ReactNode;
}) {
  const id = useId();
  const anchor = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const button = anchor.current!;
    const menu = panel.current!;
    const viewport = window.visualViewport;
    function position() {
      if (!menu.matches(":popover-open")) return;
      const rect = button.getBoundingClientRect();
      const top = viewport?.offsetTop ?? 0;
      const bottom = top + (viewport?.height ?? innerHeight);
      const above = rect.top - top;
      const below = bottom - rect.bottom;
      const up = above >= below;
      const height = Math.max(0, Math.max(above, below) - 20);
      menu.style.left = Math.max(10, Math.min(rect.left, innerWidth - menu.offsetWidth - 10)) + "px";
      menu.style.maxHeight = Math.min(520, height) + "px";
      menu.style.top = up ? "auto" : rect.bottom + 8 + "px";
      menu.style.bottom = up ? innerHeight - rect.top + 8 + "px" : "auto";
      // 软键盘会压缩可视区域，必要时允许菜单覆盖触发按钮。
      if (height < 180) {
        menu.style.maxHeight = Math.max(0, bottom - top - 20) + "px";
        menu.style.top = top + 10 + "px";
        menu.style.bottom = "auto";
      }
    }
    const resize = new ResizeObserver(position);
    resize.observe(button.closest("form")!);
    menu.addEventListener("toggle", position);
    window.addEventListener("resize", position);
    window.addEventListener("scroll", position, true);
    viewport?.addEventListener("resize", position);
    viewport?.addEventListener("scroll", position);
    return () => {
      resize.disconnect();
      menu.removeEventListener("toggle", position);
      window.removeEventListener("resize", position);
      window.removeEventListener("scroll", position, true);
      viewport?.removeEventListener("resize", position);
      viewport?.removeEventListener("scroll", position);
    };
  }, []);
  return (
    <>
      <button type="button" ref={anchor} aria-label={label} title={label} popoverTarget={id}
        className={active ? "chat-tool is-active" : "chat-tool"}>
        {trigger}
      </button>
      <div id={id} ref={panel} popover="auto" role="group" aria-label={label} className="chat-menu"
        onKeyDown={(event) => {
          if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
          if (event.key === "Enter" && event.target instanceof HTMLInputElement) event.preventDefault();
        }}>
        {children}
      </div>
    </>
  );
}
