from pathlib import Path
from pathlib import PurePosixPath
from collections.abc import Iterable
import posixpath
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from docx import Document
from docx.opc.exceptions import OpcError
from docx.table import Table
from openpyxl.utils.exceptions import InvalidFileException
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from lxml.etree import XMLSyntaxError

from app.core.config import settings


class DocumentParseError(ValueError):
    """文档没有合法的本地解析结果。"""


class DocumentParseLimitExceeded(DocumentParseError):
    """解析超出资源上限，调用方必须显式报告失败。"""


def owned_upload_path(user_id: str, path: Path) -> Path | None:
    user_root = (Path(settings.upload_dir) / user_id).resolve()
    resolved = path.resolve()
    # 普通上传只写用户目录的直属文件。导出、索引等内部产物仍由专用授权入口访问。
    return resolved if resolved.parent == user_root and resolved.is_file() else None


class FileParserService:
    SUPPORTED_TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".docx"}
    SUPPORTED_PDF_EXTENSIONS = {".pdf"}
    SUPPORTED_EXTENSIONS = SUPPORTED_TEXT_EXTENSIONS | SUPPORTED_PDF_EXTENSIONS | {".pptx", ".xlsx"}
    PREVIEW_CHARS = 24_000
    MAX_OFFICE_UNPACKED_BYTES = 128 * 1024 * 1024

    def parse_file(self, file_path: Path, max_chars: int | None = None) -> str | None:
        limit = settings.document_parse_max_chars if max_chars is None else max_chars
        try:
            return self._parse_file(file_path, limit)
        except DocumentParseError:
            raise
        except (PdfReadError, OSError, ValueError, KeyError, BadZipFile, OpcError, XMLSyntaxError,
                InvalidFileException, ET.ParseError) as exc:
            raise DocumentParseError("无法读取文档的有效正文") from exc

    def _parse_file(self, file_path: Path, limit: int) -> str | None:
        suffix = file_path.suffix.lower()
        if suffix == ".docx":
            with ZipFile(file_path) as archive:
                self._check_office_size(archive)
            return self._join_parts(self._parse_docx(file_path), "\n", limit)
        if suffix in self.SUPPORTED_PDF_EXTENSIONS:
            return self._join_parts(self._parse_pdf(file_path), "\n\n", limit)
        if suffix == ".pptx":
            return self._join_parts(self._parse_pptx(file_path), "\n\n", limit)
        if suffix == ".xlsx":
            return self._join_parts(self._parse_xlsx(file_path), "\n", limit)
        if suffix not in self.SUPPORTED_TEXT_EXTENSIONS:
            return None
        with file_path.open(encoding="utf-8", errors="ignore", newline="") as source:
            return self._join_parts((source.read(max(0, limit) + 1),), "", limit)

    @classmethod
    def _check_office_size(cls, archive: ZipFile) -> None:
        if sum(item.file_size for item in archive.infolist()) > cls.MAX_OFFICE_UNPACKED_BYTES:
            raise DocumentParseLimitExceeded("Office 文档解压后大小超过解析上限")

    def _parse_docx(self, file_path: Path) -> Iterable[str]:
        document = Document(str(file_path))
        for block in document.iter_inner_content():
            if isinstance(block, Table):
                yield from ("\t".join(cell.text for cell in row.cells) for row in block.rows)
            else:
                yield block.text

    def _parse_pdf(self, file_path: Path) -> Iterable[str]:
        reader = PdfReader(str(file_path))
        for page in reader.pages:
            yield page.extract_text() or ""

    def _parse_xlsx(self, file_path: Path) -> Iterable[str]:
        from openpyxl import load_workbook

        with ZipFile(file_path) as archive:
            self._check_office_size(archive)
        book = load_workbook(file_path, read_only=True, data_only=True, keep_links=False)
        try:
            for sheet in book.worksheets:
                yield f"## {sheet.title}"
                # 使用真实行数据，避免错误的表格 dimension 产生大量虚拟空单元格。
                sheet.reset_dimensions()
                for row in sheet.values:
                    if any(value is not None for value in row):
                        yield "\t".join(str(value) if value is not None else "" for value in row)
        finally:
            book.close()

    def _parse_pptx(self, file_path: Path) -> Iterable[str]:
        # 使用演示文稿关系表中的展示顺序；文件名数字顺序也不一定等于用户排序。
        p = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
        a = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
        r = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
        with ZipFile(file_path) as archive:
            self._check_office_size(archive)
            presentation = ET.fromstring(archive.read("ppt/presentation.xml"))
            relationships = ET.fromstring(archive.read("ppt/_rels/presentation.xml.rels"))
            targets = {item.get("Id"): item for item in relationships}
            for page, slide in enumerate(presentation.iter(p + "sldId"), 1):
                relation = targets.get(slide.get(r + "id"))
                if relation is None or relation.get("TargetMode") == "External":
                    raise ValueError("PPTX 幻灯片关系缺失或包含外部目标")
                target = relation.get("Target", "")
                if not relation.get("Type", "").endswith("/slide") or not target:
                    raise ValueError("PPTX 幻灯片关系类型不合法")
                path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else "ppt/" + target)
                if not path.startswith("ppt/slides/") or ".." in PurePosixPath(path).parts:
                    raise ValueError("PPTX 幻灯片路径越界")
                root = ET.fromstring(archive.read(path))
                paragraphs = []
                for paragraph in root.iter(a + "p"):
                    # 同一段落的 run 直接连接，避免给英文标识符人为插入空格。
                    text = "".join(node.text or "" for node in paragraph.iter(a + "t")).strip()
                    if text:
                        paragraphs.append(text)
                if paragraphs:
                    yield f"## 幻灯片 {page}\n\n" + "\n".join(paragraphs)

    @staticmethod
    def _join_parts(parts: Iterable[str], separator: str, limit: int) -> str | None:
        retained = []
        chars = 0
        for part in parts:
            chars += len(part) + (len(separator) if retained else 0)
            if chars > limit:
                raise DocumentParseLimitExceeded(f"文档解析文本超过 {limit} 字符上限")
            retained.append(part)
        content = separator.join(retained)
        return content if content.strip() else None
