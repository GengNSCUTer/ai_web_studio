"""解析可送审的 Agent Skills 包；始终在内存中读取，安装不执行内容。"""

from base64 import b64encode
from io import BytesIO
from pathlib import PurePosixPath
import re
import stat
from zipfile import BadZipFile, ZipFile

import yaml

MAX_BUNDLE_BYTES = 256 * 1024
BINARY_ASSETS = {".png", ".pdf", ".docx", ".pptx", ".xlsx"}


class SkillBundleError(ValueError):
    pass


def load_skill_bundle(name, data):
    if not data or len(data) > MAX_BUNDLE_BYTES:
        raise SkillBundleError("Skill 包为空或超过 256 KiB。")
    try:
        if name.lower().endswith(".zip"):
            entries = _archive_entries(data)
        elif name == "SKILL.md":
            entries = {"SKILL.md": data.decode("utf-8-sig")}
        else:
            raise SkillBundleError("请选择 SKILL.md 或 ZIP。")
        source = entries.pop("SKILL.md", "")
        match = re.fullmatch(r"---\s*\n(.+?)\n---\s*\n(.+)", source, re.S)
        if not match or len(match[1]) > 8000 or not match[2].strip():
            raise SkillBundleError("SKILL.md 必须包含 YAML 元数据和执行说明。")
        if any(isinstance(token, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken)) for token in yaml.scan(match[1])):
            raise SkillBundleError("Skill YAML 不支持引用或锚点。")
        metadata = yaml.safe_load(match[1])
        slug = metadata.get("name") if isinstance(metadata, dict) else None
        description = metadata.get("description") if isinstance(metadata, dict) else None
        if (not isinstance(slug, str) or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", slug)
                or len(slug) > 64 or not isinstance(description, str) or not description.strip() or len(description) > 1024):
            raise SkillBundleError("Skill 名称或说明无效。")
        tools = metadata.get("allowed-tools", "")
        if not isinstance(tools, str):
            raise SkillBundleError("allowed-tools 必须是以空格分隔的目录工具标识。")
        return slug, description.strip(), match[2].strip(), list(dict.fromkeys(tools.split())), entries
    except (UnicodeError, yaml.YAMLError, BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise SkillBundleError("Skill 包无法解析，请使用 UTF-8 Markdown 或有效 ZIP。") from exc


def _archive_entries(data):
    with ZipFile(BytesIO(data)) as archive:
        files = archive.infolist()
        if len(files) > 80 or sum(item.file_size for item in files) > MAX_BUNDLE_BYTES:
            raise SkillBundleError("Skill 解压后的空间或文件数量超限。")
        entries = {}
        for item in files:
            path = PurePosixPath(item.filename)
            mode = stat.S_IFMT(item.external_attr >> 16)
            if (item.filename.startswith(("/", "\\")) or "\\" in item.filename or ":" in item.filename
                    or any(part in {".", "..", ""} for part in item.filename.rstrip("/").split("/"))
                    or mode not in {0, stat.S_IFDIR, stat.S_IFREG} or item.flag_bits & 1):
                raise SkillBundleError("Skill 包包含非法路径、链接或加密文件。")
            if item.is_dir():
                continue
            key = path.as_posix()
            if key in entries:
                raise SkillBundleError("Skill 包内存在重名文件。")
            raw = archive.read(item)
            entries[key] = ({"base64": b64encode(raw).decode("ascii")} if path.suffix.lower() in BINARY_ASSETS
                            else raw.decode("utf-8-sig"))
    if "SKILL.md" not in entries:
        roots = {key.split("/", 1)[0] for key in entries}
        if len(roots) == 1 and all("/" in key for key in entries):
            entries = {key.split("/", 1)[1]: value for key, value in entries.items()}
    for key in entries:
        if key == "SKILL.md":
            continue
        path = PurePosixPath(key)
        suffixes = {"scripts": {".py"}, "references": {".md", ".txt", ".json", ".csv"},
                    "assets": {".md", ".txt", ".json", ".csv"} | BINARY_ASSETS}
        if (len(path.parts) < 2 or path.suffix.lower() not in suffixes.get(path.parts[0], set())
                or len(key) > 64 or any(not re.fullmatch(r"[\w .-]+", part) or part.startswith(".") for part in path.parts)):
            raise SkillBundleError("包内只支持 references 文本、assets 模板及 scripts 下的 Python 源码。")
    return entries
