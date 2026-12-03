"""解析可送审的 Agent Skills 包；始终在内存中读取，安装不执行内容。"""

from base64 import b64encode
import ast
from io import BytesIO
from pathlib import PurePosixPath
import re
import stat
from zipfile import BadZipFile, ZipFile

import yaml

MAX_BUNDLE_BYTES = 2 * 1024 * 1024
BINARY_ASSETS = {".png", ".jpg", ".jpeg", ".webp", ".pdf", ".docx", ".pptx", ".xlsx", ".parquet"}
TEXT_ASSETS = {".md", ".txt", ".json", ".csv", ".tsv", ".yaml", ".yml", ".toml", ".sql"}


class SkillBundleError(ValueError):
    pass


def load_skill_bundle(name, data):
    if not data or len(data) > MAX_BUNDLE_BYTES:
        raise SkillBundleError("Skill 包为空或超过 2 MiB。")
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
        details = _metadata(metadata, entries)
        return slug, description.strip(), match[2].strip(), list(dict.fromkeys(tools.split())), entries, details
    except (UnicodeError, yaml.YAMLError, BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise SkillBundleError("Skill 包无法解析，请使用 UTF-8 Markdown 或有效 ZIP。") from exc


def _archive_entries(data):
    with ZipFile(BytesIO(data)) as archive:
        files = archive.infolist()
        if len(files) > 160 or sum(item.file_size for item in files) > MAX_BUNDLE_BYTES:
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
        if key in {"LICENSE", "LICENSE.txt", "README.md", "requirements.txt", "pyproject.toml"}:
            continue
        suffixes = {"scripts": {".py"}, "references": TEXT_ASSETS, "assets": TEXT_ASSETS | BINARY_ASSETS | {".html", ".css"}}
        if (len(path.parts) < 2 or path.suffix.lower() not in suffixes.get(path.parts[0], set())
                or len(key) > 240 or any(not re.fullmatch(r"[\w .-]+", part) or part.startswith(".") for part in path.parts)):
            raise SkillBundleError("包内只支持 references 文本、assets 模板及 scripts 下的 Python 源码。")
    return entries


def _metadata(metadata, entries):
    result = {}
    for field, limit in (("license", 512), ("compatibility", 500)):
        if field in metadata:
            value = metadata[field]
            if not isinstance(value, str) or len(value) > limit:
                raise SkillBundleError(f"Skill 的 {field} 声明无效。")
            result[field] = value
    labels = metadata.get("metadata", {})
    if not isinstance(labels, dict) or len(labels) > 32 or any(not isinstance(key, str) or len(key) > 64
            or not isinstance(value, str) or len(value) > 512 for key, value in labels.items()):
        raise SkillBundleError("Skill metadata 必须为简短的字符串键值映射。")
    runtime = labels.get("runtime", "office")
    if runtime not in {"office", "data", "coding", "browser"}:
        raise SkillBundleError("Skill 声明的镜像类型不受支持。")
    dependencies = labels.get("dependencies", "").split()
    if len(dependencies) > 32 or any(not re.fullmatch(r"[A-Za-z0-9][\w.=<>,!-]{0,79}", dep) for dep in dependencies):
        raise SkillBundleError("依赖声明必须使用包名和版本约束。")
    flags = set()
    for path, source in entries.items():
        if not path.startswith("scripts/"):
            continue
        try:
            tree = ast.parse(source, filename=path)
        except (SyntaxError, RecursionError, ValueError) as exc:
            raise SkillBundleError(f"脚本无法解析：{path}") from exc
        for node in ast.walk(tree):
            if isinstance(node, ast.Import | ast.ImportFrom):
                names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                flags.update(name.split(".")[0] for name in names if name.split(".")[0] in {
                    "subprocess", "socket", "requests", "urllib", "httpx", "ctypes", "pickle", "marshal", "playwright"})
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"exec", "eval", "__import__"}:
                flags.add(node.func.id)
    server, tools = labels.get("mcp-server"), labels.get("mcp-tools", "").split()
    if server or tools:
        if (runtime != "coding" or not server or server not in entries or not server.startswith("scripts/")
                or not 1 <= len(tools) <= 16 or any(not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", tool) for tool in tools)):
            raise SkillBundleError("stdio MCP 声明需要 Coding 镜像、包内 Python 启动文件和工具清单。")
        result["stdio_mcp"] = {"server": server, "tools": tools}
    return dict(result, metadata=labels, runtime=runtime, dependencies=dependencies, review_flags=sorted(flags))
