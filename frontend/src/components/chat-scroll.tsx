import { ArrowDown } from "lucide-react";
import { useLayoutEffect, useRef, useState, type ReactNode } from "react";

type Props = {
  children: ReactNode;
  targetId: string | null;
  label: string;
};

export function ChatScroll({ children, targetId, label }: Props) {
  const viewport = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const following = useRef(true);
  const [showJump, setShowJump] = useState(false);

  function updatePosition() {
    const element = viewport.current!;
    // 只容忍小数像素取整。向上读一行时也要立即停止跟随。
    following.current = element.scrollHeight - element.clientHeight - element.scrollTop <= 1;
    setShowJump(!following.current);
  }

  function jumpToLatest() {
    const element = viewport.current!;
    element.scrollTop = element.scrollHeight;
    updatePosition();
  }

  useLayoutEffect(() => {
    const element = viewport.current!;
    const observer = new ResizeObserver(() => {
      // 流式文本、图片、工具结果和输入区高度都可能改变可视范围。
      if (following.current) element.scrollTop = element.scrollHeight;
      updatePosition();
    });
    observer.observe(element);
    observer.observe(content.current!);
    return () => observer.disconnect();
  }, []);

  useLayoutEffect(() => {
    if (!targetId) return;
    const target = document.getElementById(targetId);
    if (target) {
      following.current = false;
      target.scrollIntoView({ block: "center" });
    }
  }, [targetId]);

  return (
    <div className="relative flex min-h-0 flex-1">
      <div ref={viewport} tabIndex={0} onScroll={updatePosition}
        className="chat-scroll min-w-0 flex-1 overflow-y-auto px-3 py-4 sm:px-5">
        <div ref={content} className="mx-auto flex w-full max-w-[48rem] flex-col gap-7">
          {children}
        </div>
      </div>
      {showJump && (
        <button type="button" className="chat-jump" title={label} aria-label={label}
          onClick={() => {
            jumpToLatest();
            viewport.current?.focus({ preventScroll: true });
          }}>
          <ArrowDown size={18} />
        </button>
      )}
    </div>
  );
}
