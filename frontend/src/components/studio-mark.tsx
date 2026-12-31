import { useId } from "react";

export function StudioMark({ className }: { className?: string }) {
  const id = useId();
  return (
    <svg viewBox="0 0 64 64" width="32" height="32" className={className} aria-hidden="true">
      <defs>
        <linearGradient id={id} x1="0" y1="0" x2="1" y2=".6">
          <stop stopColor="#ae9aff" />
          <stop offset=".56" stopColor="#8062f9" />
          <stop offset="1" stopColor="#5242cf" />
        </linearGradient>
      </defs>
      {[0, 90, 180, 270].map((angle) => (
        <g key={angle} transform={`rotate(${angle} 32 32)`}>
          <path fill={`url(#${id})`} d="M10 23Q25 19 30 3Q32-1 34 3L41 19L32 28Z" />
          <path fill="#4534bb" d="M32 28 41 19 34 3Q36 17 32 28Z" />
        </g>
      ))}
    </svg>
  );
}
