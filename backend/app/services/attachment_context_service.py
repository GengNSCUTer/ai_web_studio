from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

from app.services.file_parser_service import DocumentParseError, FileParserService, owned_upload_path


PARTIAL_ATTACHMENT_GUIDANCE = "附件正文只覆盖部分原文或未保留，全篇任务须明确说明缺失范围，不得声称已读全文。"


@dataclass(frozen=True)
class AttachmentChunk:
    attachment_id: str | None
    file_name: str
    index: int
    text: str
    score: int
    start: int = 0

    def render(self) -> str:
        return f"[附件片段: {self.file_name} #{self.index + 1} | score={self.score}]\n{self.text}"


@dataclass(frozen=True)
class AttachmentContextResult:
    context_text: str | None
    chunks: list[AttachmentChunk] = field(default_factory=list)
    diagnostics: dict[str, int] = field(default_factory=dict)
    details: dict[str, object] = field(default_factory=dict)

    def with_retained_chunks(self, chunks: list[AttachmentChunk]) -> AttachmentContextResult:
        text = "\n\n".join(chunk.render() for chunk in chunks)
        removed_chars = sum(len(chunk.text) for chunk in self.chunks) - sum(len(chunk.text) for chunk in chunks)
        diagnostics = dict(self.diagnostics)
        diagnostics.update(
            attachment_chunks_selected=len(chunks), attachment_context_chars=len(text),
            attachment_truncated_chunks=diagnostics.get("attachment_truncated_chunks", 0) + len(self.chunks) - len(chunks),
            attachment_truncated_chars=diagnostics.get("attachment_truncated_chars", 0) + removed_chars,
        )
        return replace(self, context_text=text or None, chunks=chunks, diagnostics=diagnostics,
                       details={**self.details, "attachment_chunks": AttachmentContextService._build_chunk_details(chunks)})


class AttachmentContextService:
    CHUNK_SIZE = 1200
    CHUNK_OVERLAP = 160

    def build_context(
        self,
        *,
        attachments: list[object],
        query: str,
        max_chars: int,
        user_id: str | None = None,
        max_tokens: int | None = None,
        count_tokens: Callable[[str], int] | None = None,
    ) -> AttachmentContextResult:
        file_attachments = [item for item in attachments if getattr(item, "kind", None) == "file"]
        chunks, incomplete = (self._build_chunks(file_attachments=file_attachments, query=query, user_id=user_id)
                              if file_attachments else ([], []))
        selected = self._select_chunks(chunks=chunks, max_chars=max_chars, max_tokens=max_tokens,
                                       count_tokens=count_tokens, query=query)

        truncated_chunks = max(0, len(chunks) - len(selected))
        truncated_chars = sum(len(chunk.text) for chunk in chunks) - sum(len(chunk.text) for chunk in selected)
        details = {
            "attachment_chunks": self._build_chunk_details(selected),
            "attachment_unavailable_files": incomplete,
        }
        context_text = "\n\n".join(chunk.render() for chunk in selected)
        return AttachmentContextResult(
            context_text=context_text or None,
            chunks=selected,
            diagnostics={
                "attachment_files_seen": len(file_attachments),
                "attachment_chunks_total": len(chunks),
                "attachment_chunks_selected": len(selected),
                "attachment_context_chars": len(context_text),
                "attachment_truncated_chunks": truncated_chunks,
                "attachment_truncated_chars": truncated_chars,
                "attachment_unavailable_count": len(incomplete),
            },
            details=details,
        )

    def _build_chunks(self, *, file_attachments: list[object], query: str, user_id: str | None):
        query_terms = self._extract_terms(query)
        chunks: list[AttachmentChunk] = []
        incomplete: list[str] = []
        parser = FileParserService()
        for attachment in file_attachments:
            file_name = getattr(attachment, "file_name", None) or "attachment"
            parsed_text = getattr(attachment, "parsed_text", None) or ""
            storage_path = getattr(attachment, "storage_path", None)
            if user_id and storage_path:
                path = owned_upload_path(user_id, Path(storage_path))
                try:
                    full_text = parser.parse_file(path) if path else None
                except DocumentParseError:
                    full_text = None
                if full_text is None:
                    incomplete.append(file_name)
                else:
                    parsed_text = full_text
            if not parsed_text.strip():
                continue
            attachment_id = getattr(attachment, "id", None)
            for index, (start, chunk_text) in enumerate(self._split_text(parsed_text)):
                if not chunk_text.strip():
                    continue
                score = self._score_chunk(chunk_text, query_terms=query_terms, index=index)
                chunks.append(
                    AttachmentChunk(
                        attachment_id=attachment_id,
                        file_name=file_name,
                        index=index,
                        text=chunk_text,
                        score=score,
                        start=start,
                    )
                )

        chunks.sort(key=lambda item: (-item.score, item.file_name, item.index))
        return chunks, incomplete

    @classmethod
    def _split_text(cls, text: str) -> Iterator[tuple[int, str]]:
        start = 0
        while start < len(text):
            end = min(len(text), start + cls.CHUNK_SIZE)
            yield start, text[start:end]
            if end >= len(text):
                break
            start = max(end - cls.CHUNK_OVERLAP, start + 1)

    @staticmethod
    def _extract_terms(query: str) -> set[str]:
        normalized = query.lower()
        ascii_terms = {
            item
            for item in re.findall(r"[a-zA-Z0-9_]{2,}", normalized)
            if len(item) >= 2
        }
        cjk_terms = {
            item
            for item in re.findall(r"[\u4e00-\u9fff]{2,}", normalized)
            if len(item) >= 2
        }

        cjk_bigrams: set[str] = set()
        for term in cjk_terms:
            cjk_bigrams.update(term[index : index + 2] for index in range(max(0, len(term) - 1)))

        return ascii_terms | cjk_terms | cjk_bigrams

    @staticmethod
    def _score_chunk(text: str, *, query_terms: set[str], index: int) -> int:
        terms = Counter(re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]{2,}", text.lower()))
        for term, count in list(terms.items()):
            if not term.isascii():
                for offset in range(len(term) - 1):
                    piece = term[offset:offset + 2]
                    if piece != term:
                        terms[piece] += count
        score = sum(10 + min(terms[term], 5) for term in terms.keys() & query_terms)

        # 文件开头通常包含标题、摘要、目录等高价值信息，给一个轻量先验。
        if index == 0:
            score += 3
        elif index <= 2:
            score += 1
        return score

    @staticmethod
    def _select_chunks(*, chunks: list[AttachmentChunk], max_chars: int, max_tokens: int | None,
                       count_tokens: Callable[[str], int] | None, query: str) -> list[AttachmentChunk]:
        selected: list[AttachmentChunk] = []
        used_chars = 0
        used_tokens = 0
        for chunk in chunks:
            separator = "\n\n" if selected else ""
            rendered = separator + chunk.render()
            tokens = count_tokens(rendered) if count_tokens else 0
            if (len(rendered) + used_chars > max_chars
                    or (max_tokens is not None and used_tokens + tokens > max_tokens)):
                if not selected:
                    excerpt = AttachmentContextService._fit_excerpt(chunk, query, max_chars, max_tokens, count_tokens)
                    if excerpt:
                        selected.append(excerpt)
                        break
                continue
            selected.append(chunk)
            used_chars += len(rendered)
            used_tokens += tokens
        selected.sort(key=lambda item: (item.file_name, item.index))
        if count_tokens and max_tokens is not None:
            while selected and count_tokens("\n\n".join(chunk.render() for chunk in selected)) > max_tokens:
                selected.pop(min(range(len(selected)), key=lambda index: selected[index].score))
        return selected

    @staticmethod
    def _fit_excerpt(chunk, query, max_chars, max_tokens, count_tokens):
        head = len(chunk.render()) - len(chunk.text)
        high = min(len(chunk.text), max_chars - head)
        lower = chunk.text.lower()
        terms = AttachmentContextService._extract_terms(query)
        matches = [(len(term), offset) for term in terms if (offset := lower.find(term)) >= 0]
        anchor = max(matches, default=(0, 0))[1]
        best = None
        low = 1
        while low <= high:
            size = (low + high) // 2
            start = min(max(0, anchor - size // 3), len(chunk.text) - size)
            candidate = replace(chunk, start=chunk.start + start, text=chunk.text[start:start + size])
            if max_tokens is None or count_tokens is None or count_tokens(candidate.render()) <= max_tokens:
                best = candidate
                low = size + 1
            else:
                high = size - 1
        return best

    @staticmethod
    def _build_chunk_details(chunks: list[AttachmentChunk]) -> list[dict[str, object]]:
        details: list[dict[str, object]] = []
        for chunk in chunks[:4]:
            preview = chunk.text[:180].strip()
            expanded_preview = chunk.text[:520].strip()
            details.append(
                {
                    "attachment_id": chunk.attachment_id,
                    "file_name": chunk.file_name,
                    "index": chunk.index + 1,
                    "score": chunk.score,
                    "char_count": len(chunk.text),
                    "source_start": chunk.start,
                    "source_end": chunk.start + len(chunk.text),
                    "preview": preview,
                    "expanded_preview": expanded_preview,
                }
            )
        return details
