"use client";
import { createContext, useContext, useState, type ReactNode } from "react";
const Feedback = createContext<(message: string) => void>(() => {});
export function useFeedback() {
  return useContext(Feedback);
}
export function ActionFeedback({ children }: { children: ReactNode }) {
  const [message, set] = useState("");
  return (
    <Feedback.Provider value={set}>
      {children}
      {message && (
        <div
          role="status"
          className="fixed bottom-6 left-1/2 z-50 flex w-max max-w-[90vw] -translate-x-1/2 items-center gap-4 rounded-2xl bg-slate-900 px-5 py-3 text-sm text-white shadow-lg"
        >
          <p>{message}</p>
          <button aria-label="关闭提示" onClick={() => set("")}>
            ✕
          </button>
        </div>
      )}
    </Feedback.Provider>
  );
}
