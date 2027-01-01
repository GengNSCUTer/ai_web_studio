"use client";

import { FormEvent, useState } from "react";
import { ArrowRight, Eye, EyeOff, Languages, LockKeyhole, Mail, Monitor, Moon, Sun, UserRound } from "lucide-react";
import { useStudioTheme } from "./studio-theme";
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

const authErrors = {
  invalid: ["邮箱或密码错误，请重新输入。", "Invalid email or password."],
  duplicate: ["用户名或邮箱已存在，请更换后重试。", "Username or email already exists."],
  username: ["用户名需为 3 至 64 个字符。", "Use 3 to 64 characters for the username."],
  password: ["密码需为 8 至 128 个字符。", "Use 8 to 128 characters for the password."],
  email: ["请输入有效的邮箱地址。", "Enter a valid email address."],
  validation: ["请检查填写的信息后重试。", "Check your details and try again."],
  unavailable: ["暂时无法完成请求，请稍后重试。", "Please try again later."],
} as const;

async function authError(response: Response): Promise<keyof typeof authErrors> {
  // 校验错误可能包含原始输入，只根据字段名称和已知错误选择本地文案。
  const body = await response.json().catch(() => null);
  if (body?.detail === "Invalid email or password") return "invalid";
  if (body?.detail === "Username or email already exists") return "duplicate";
  if (response.status === 422) {
    const field = body?.detail?.[0]?.loc?.at?.(-1);
    if (field === "username" || field === "email" || field === "password") return field;
    return "validation";
  }
  return "unavailable";
}

export function AuthScreen({ initialError = null }: AuthScreenProps) {
  const [english, setEnglish] = useState(false);
  const [visible, setVisible] = useState(false);
  const [mode, setMode] = useState<AuthMode>("login");
  const [form, setForm] = useState<AuthFormState>(INITIAL_FORM);
  const [error, setError] = useState<keyof typeof authErrors | null>(null);
  const [initialNotice, setInitialNotice] = useState(initialError);
  const errorMessage = error ? authErrors[error][english ? 1 : 0] : initialNotice;
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [themeMode, setThemeMode] = useState<"system" | "light" | "dark">("system");
  const resolvedTheme = useStudioTheme(themeMode);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setInitialNotice(null);
    setError(null);
    // 与后端一样按 Unicode 码点计数，不截断已有密码。
    const passwordLength = Array.from(form.password).length;
    const nameLength = Array.from(form.username).length;
    if (mode === "register" && (nameLength < 3 || nameLength > 64)) return setError("username");
    if (passwordLength < 8 || passwordLength > 128) return setError("password");
    if (Array.from(form.email).length > 255) return setError("email");
    setIsSubmitting(true);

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
        setError(await authError(response));
        return;
      }

      window.location.reload();
    } catch {
      setError("unavailable");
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
                setInitialNotice(null);
                setError(null);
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
