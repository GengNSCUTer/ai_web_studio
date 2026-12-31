"use client";

import { FormEvent, useEffect, useState } from "react";
import { ArrowRight, Eye, EyeOff, Languages, LockKeyhole, Mail, Monitor, Moon, Sun, UserRound } from "lucide-react";
import { StudioMark } from "./studio-mark";
import "./studio-auth.css";

type AuthMode = "login" | "register";

type AuthScreenProps = {
  initialError?: string | null;
};

type AuthFormState = {
  username: string;
  email: string;
  password: string;
};

const INITIAL_FORM: AuthFormState = {
  username: "",
  email: "",
  password: "",
};

function resolveAuthErrorMessage(error: unknown, english: boolean) {
  if (!(error instanceof Error)) {
    return english ? "Please try again later." : "操作失败，请稍后重试。";
  }

  const rawMessage = error.message.trim();
  let detail = rawMessage;

  try {
    const parsed = JSON.parse(rawMessage) as { detail?: string };
    if (typeof parsed.detail === "string" && parsed.detail.trim()) {
      detail = parsed.detail.trim();
    }
  } catch {
    // 保留服务端返回的纯文本错误。
  }

  if (english) return detail || "Please try again later.";

  if (detail === "Invalid email or password") {
    return "邮箱或密码错误，请重新输入。";
  }

  if (detail === "Username or email already exists") {
    return "用户名或邮箱已存在，请更换后重试。";
  }

  if (detail === "Not authenticated") {
    return "当前未登录，请重新登录。";
  }

  if (detail.startsWith("Authentication failed:")) {
    return "登录或注册失败，请稍后重试。";
  }

  return detail || "操作失败，请稍后重试。";
}

export function AuthScreen({ initialError = null }: AuthScreenProps) {
  const [english, setEnglish] = useState(false);
  const [visible, setVisible] = useState(false);
  const [mode, setMode] = useState<AuthMode>("login");
  const [form, setForm] = useState<AuthFormState>(INITIAL_FORM);
  const [errorMessage, setErrorMessage] = useState<string | null>(initialError);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [themeMode, setThemeMode] = useState<"system" | "light" | "dark">("system");
  const [systemPrefersDark, setSystemPrefersDark] = useState(false);
  const resolvedTheme =
    themeMode === "system" ? (systemPrefersDark ? "dark" : "light") : themeMode;

  useEffect(() => {
    const mediaQuery = window.matchMedia("(prefers-color-scheme: dark)");
    const updatePreference = () => setSystemPrefersDark(mediaQuery.matches);
    updatePreference();
    mediaQuery.addEventListener("change", updatePreference);
    return () => mediaQuery.removeEventListener("change", updatePreference);
  }, []);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setIsSubmitting(true);
    setErrorMessage(null);

    try {
      const endpoint =
        mode === "login" ? "/api/session/login" : "/api/session/register";
      const payload =
        mode === "login"
          ? {
              email: form.email,
              password: form.password,
            }
          : {
              username: form.username,
              email: form.email,
              password: form.password,
            };

      const response = await fetch(endpoint, {
        method: "POST",
        headers: {
          "content-type": "application/json",
        },
        body: JSON.stringify(payload),
      });

      if (!response.ok) {
        const text = await response.text();
        throw new Error(text || `Authentication failed: ${response.status}`);
      }

      window.location.reload();
    } catch (error) {
      setErrorMessage(resolveAuthErrorMessage(error, english));
    } finally {
      setIsSubmitting(false);
    }
  }

  const login = mode === "login";
  const showPassword = visible
    ? (english ? "Hide password" : "隐藏密码")
    : (english ? "Show password" : "显示密码");
  const themes = [
    ["system", english ? "System" : "跟随系统", Monitor],
    ["light", english ? "Light" : "浅色", Sun],
    ["dark", english ? "Dark" : "深色", Moon],
  ] as const;
  return (
    <main data-theme={resolvedTheme} lang={english ? "en-US" : "zh-CN"} className="studio-auth">
      <header className="studio-auth-bar">
        <div className="flex items-center gap-2 text-[18px] font-semibold tracking-tight">
          <StudioMark className="size-8" /> AI Web Studio
        </div>
        <div className="flex items-center gap-2">
          <button type="button" className="flex items-center gap-1.5 rounded-lg p-2 text-[13px]"
            aria-label={english ? "切换为中文" : "Switch to English"}
            onClick={() => setEnglish(!english)}>
            <Languages size={16} />{english ? "中文" : "EN"}
          </button>
          <div className="flex rounded-xl bg-[var(--soft-bg)] p-1">
            {themes.map(([value, label, Icon]) => (
              <button key={value} type="button" onClick={() => setThemeMode(value)}
                className="grid size-8 place-items-center rounded-lg" title={label}
                aria-label={label} aria-pressed={themeMode === value}>
                <Icon size={16} />
              </button>
            ))}
          </div>
        </div>
      </header>
      <section className="studio-art" data-login={login}>
        <div className="relative z-10">
          <h2>{english ? <>Bring your ideas<br />into focus.</> : <>让想法<br />在对话中成形。</>}</h2>
          <p>{english ? "Create with your own knowledge base."
            : "连接你的知识库，从一个问题开始创作。"}</p>
        </div>
        <StudioWaves />
      </section>
      <section className="studio-credentials">
        <form onSubmit={handleSubmit}>
          <h1 className="text-[30px] font-semibold tracking-tight">
            {login ? (english ? "Welcome back" : "欢迎回来") : (english ? "Create an account" : "创建账号")}
          </h1>
          <p className="mt-2 mb-8 text-[15px] text-[var(--ink-muted)]">
            {login ? (english ? "Sign in to AI Web Studio" : "登录 AI Web Studio，继续你的工作")
              : (english ? "Get started with AI Web Studio" : "注册并进入 AI Web Studio")}
          </p>
          {errorMessage && <div role="alert" className="mb-4 rounded-xl bg-[var(--danger-bg)] p-3 text-sm break-words text-[var(--danger-text)]">{errorMessage}</div>}
          {!login && (
            <label>
              {english ? "Username" : "用户名"}
              <span><UserRound /><input name="username" autoComplete="username"
                value={form.username} onChange={(event) => setForm({ ...form, username: event.target.value })}
                placeholder={english ? "Your name" : "请输入用户名"} required /></span>
            </label>
          )}
          <label>
            {english ? "Email" : "邮箱"}
            <span><Mail /><input type="email" name="email" autoComplete="email"
              value={form.email} onChange={(event) => setForm({ ...form, email: event.target.value })}
              placeholder="you@example.com" required /></span>
          </label>
          <div className="relative">
            <label>
              {english ? "Password" : "密码"}
              <span><LockKeyhole /><input type={visible ? "text" : "password"} name="password"
                autoComplete={login ? "current-password" : "new-password"} value={form.password}
                className="pr-8" onChange={(event) => setForm({ ...form, password: event.target.value })}
                placeholder={login ? (english ? "Enter your password" : "请输入密码") : (english ? "At least 8 characters" : "至少 8 位")} minLength={8} required /></span>
            </label>
            <button type="button" className="absolute right-1.5 bottom-1.5 grid size-9 place-items-center rounded-lg text-[var(--ink-muted)] hover:text-[var(--ink-strong)]"
              aria-label={showPassword} title={showPassword} onClick={() => setVisible(!visible)}>
              {visible ? <EyeOff size={17} /> : <Eye size={17} />}
            </button>
          </div>
          <button type="submit" disabled={isSubmitting}
            className="primary-action mt-7 flex h-12 w-full items-center justify-center gap-2 rounded-xl text-[15px] font-medium transition disabled:opacity-55">
            {isSubmitting ? (english ? "Submitting…" : "提交中…")
              : login ? (english ? "Sign in" : "登录") : (english ? "Create account" : "注册并进入")}
            <ArrowRight size={17} />
          </button>
          <div className="mt-6 text-center text-sm text-[var(--ink-soft)]">
            {login ? (english ? "New here?" : "还没有账号？") : (english ? "Already registered?" : "已有账号？")}
            <button type="button" disabled={isSubmitting} className="ml-1 font-medium text-[var(--accent-strong)] hover:underline"
              onClick={() => {
                setMode(login ? "register" : "login");
                setVisible(false);
                setErrorMessage(null);
              }}>
              {login ? (english ? "Sign up" : "注册") : (english ? "Sign in" : "登录")}
            </button>
          </div>
        </form>
      </section>
    </main>
  );
}

function StudioWaves() {
  return (
    <svg viewBox="0 0 800 600" preserveAspectRatio="none" aria-hidden="true">
      <defs>
        <linearGradient id="wave-ink" x2="1" y2=".2">
          <stop stopColor="#c8a8ff" />
          <stop offset=".37" stopColor="#7452ed" />
          <stop offset=".7" stopColor="#684dfa" />
          <stop offset="1" stopColor="#a398ff" />
        </linearGradient>
      </defs>
      <g fill="none" stroke="url(#wave-ink)">
        {Array.from({ length: 88 }, (_, i) => {
          const t = i / 87;
          return <path key={i} opacity={0.18 + t * 0.54} strokeWidth={1.2}
            d={`M-40 ${240 + t * 285} C230 ${620 - t * 550} 410 ${30 + t * 650} 870 ${55 + t * 170}`} />;
        })}
        {Array.from({ length: 54 }, (_, i) => (
          <path key={i} opacity={0.28} strokeWidth={0.9}
            d={`M-50 ${530 + i * 3} C230 ${450 - i * 6} 540 ${680 - i * 9} 890 ${150 + i * 9}`} />
        ))}
      </g>
    </svg>
  );
}
