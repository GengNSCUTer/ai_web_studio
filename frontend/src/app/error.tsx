"use client";

import { StudioStatus } from "@/components/studio-status";

export default function ErrorPage() {
  return <StudioStatus title="页面暂时无法显示" detail="请重新加载页面，或返回首页稍后再试。" retry />;
}
