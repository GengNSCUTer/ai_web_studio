import { StudioStatus } from "@/components/studio-status";

export default function ShareNotFound() {
  return <StudioStatus title="分享链接不可用" detail="链接可能已过期、被撤销或不存在。请联系分享者获取新链接。" />;
}
