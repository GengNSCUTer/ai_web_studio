from __future__ import annotations

from dataclasses import dataclass

from app.services.tools.providers.amap import AmapToolProvider


@dataclass
class QueryRewriteResult:
    original_query: str
    rewritten_query: str
    did_rewrite: bool
    reason: str = ""
    extracted_places: list[str] | None = None


class QueryRewriteService:
    """普通规划仅用近期地点补全距离追问，Auto 直接把原文交给模型。"""

    REFERENCES = ("他们", "它们", "这些", "那些", "这几个", "那几个", "上面", "前面", "刚才")
    PLACE_SUFFIXES = tuple("村 镇 乡 街道 区 县 市 省 路 街 大道 学校 大学 医院 酒店 公司 园区 机场 车站 站 广场 中心 大厦 公园".split())

    def rewrite(self, *, query: str, recent_messages: list[object] | None = None) -> QueryRewriteResult:
        original_query = (query or "").strip()
        if not original_query:
            return QueryRewriteResult(original_query=query, rewritten_query=query, did_rewrite=False)

        if not self._should_rewrite(original_query):
            return QueryRewriteResult(original_query=original_query, rewritten_query=original_query, did_rewrite=False)

        destination = self._extract_destination(original_query)
        if not destination:
            return QueryRewriteResult(
                original_query=original_query,
                rewritten_query=original_query,
                did_rewrite=False,
                reason="未识别到目标地点。",
            )

        places = self._extract_recent_places(recent_messages or [], exclude=destination)
        if not places:
            return QueryRewriteResult(
                original_query=original_query,
                rewritten_query=original_query,
                did_rewrite=False,
                reason="最近历史中没有可用地点候选。",
            )

        rewritten = f"{'、'.join(places[:4])}分别到{destination}有多远"
        return QueryRewriteResult(
            original_query=original_query,
            rewritten_query=rewritten,
            did_rewrite=True,
            reason="检测到地图距离类指代问题，已用最近历史地点改写为独立查询。",
            extracted_places=places[:4],
        )

    def _should_rewrite(self, query: str) -> bool:
        return any(word in query for word in self.REFERENCES) and any(
            word in query for word in (*AmapToolProvider.DISTANCE, "开车多久", "步行多久", "要多久", "多久到"))

    @staticmethod
    def _extract_destination(query: str) -> str | None:
        route = AmapToolProvider._extract_route_query(query)
        return route[1] if route else None

    def _extract_recent_places(self, recent_messages: list[object], *, exclude: str) -> list[str]:
        places: list[str] = []
        recent = recent_messages[-8:]
        # 先看用户原文，减少助手答复中无关地名的影响。
        for preferred_role in ("user", "assistant"):
            for message in reversed(recent):
                content = getattr(message, "content", None) if not isinstance(message, dict) else message.get("content")
                role = getattr(message, "role", None) if not isinstance(message, dict) else message.get("role")
                if role != preferred_role or not content:
                    continue
                text = str(content).partition("。")[0]
                for label in ("这两个地点", "这些地点", "两个地点", "地点"):
                    text = text.replace(label, "")
                candidates = AmapToolProvider.split_places(text)
                for candidate in candidates:
                    place = candidate.partition("位于")[0].strip("、【】[]“”‘’")
                    if len(candidates) == 1 and not place.endswith(self.PLACE_SUFFIXES):
                        continue
                    if not 2 <= len(place) <= 30 or place in places or place in exclude or exclude in place:
                        continue
                    places.append(place)
                    if len(places) >= 4:
                        return places
                if len(places) >= 2:
                    return places
        return places
