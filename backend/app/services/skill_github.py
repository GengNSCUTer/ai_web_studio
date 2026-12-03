"""从 GitHub API 读取固定提交中的公开 Skill，导入过程不执行包内容。"""

from base64 import b64decode
from io import BytesIO
import re
from urllib.parse import quote, urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

import httpx

from app.services.skill_bundle import MAX_BUNDLE_BYTES, SkillBundleError


async def fetch_github_skill(url, directory, ref):
    parsed = urlsplit(url)
    repo = parsed.path.strip("/")
    if (parsed.scheme != "https" or parsed.netloc != "github.com" or parsed.query or parsed.fragment
            or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo) or any(part in {".", ".."} for part in repo.split("/"))):
        raise SkillBundleError("请输入公开 GitHub 仓库地址，分支和 Skill 目录请单独填写。")
    if directory and (any(not re.fullmatch(r"[\w .-]+", part) or part.startswith(".") for part in directory.split("/"))):
        raise SkillBundleError("Skill 目录必须是仓库内的相对路径。")
    if ref and not re.fullmatch(r"[A-Za-z0-9_./-]{1,120}", ref):
        raise SkillBundleError("Git 引用格式无效。")
    repo = repo.removesuffix(".git")
    base = f"/repos/{repo}"
    async with httpx.AsyncClient(base_url="https://api.github.com", follow_redirects=False, trust_env=False,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "AIWebStudio-SkillImport"}, timeout=12) as client:
        try:
            if not ref:
                ref = (await _json(client, base, 262144))["default_branch"]
            commit = (await _json(client, f"{base}/commits/{quote(ref, safe='')}", 2 * 1024 * 1024))["sha"]
            if not re.fullmatch(r"[a-f0-9]{40}", commit):
                raise SkillBundleError("GitHub 提交身份无效。")
            stream = BytesIO()
            with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
                await _copy_directory(client, base, directory, commit, archive)
            return stream.getvalue(), {"repository": f"https://github.com/{repo}", "directory": directory, "commit": commit}
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, SkillBundleError):
                raise
            raise SkillBundleError("GitHub 读取失败。请检查公开仓库、引用、目录或请求频率。") from exc


async def _copy_directory(client, base, directory, commit, archive):
    pending, remaining, count = [directory], MAX_BUNDLE_BYTES, 0
    while pending:
        current = pending.pop()
        result = await _json(client, f"{base}/contents/{quote(current, safe='/')}", 2 * 1024 * 1024, params={"ref": commit})
        if not isinstance(result, list):
            raise SkillBundleError("GitHub Skill 目录不存在。")
        for entry in result:
            name = entry["name"]
            path = f"{current}/{name}" if current else name
            local = path[len(directory) + 1:] if directory else path
            if not re.fullmatch(r"[\w .-]{1,100}", name) or name.startswith("."):
                continue
            if local.split("/", 1)[0] not in {"scripts", "references", "assets", "SKILL.md", "LICENSE", "LICENSE.txt", "README.md", "requirements.txt", "pyproject.toml"}:
                continue
            count += 1
            if count > 160 or len(local) > 240:
                raise SkillBundleError("GitHub Skill 包包含过多文件或路径超限。")
            if entry["type"] == "dir":
                pending.append(path)
                continue
            size = entry["size"]
            if (entry["type"] != "file" or entry.get("submodule_git_url") or not 0 <= size <= remaining
                    or not re.fullmatch(r"[a-f0-9]{40}", entry["sha"])):
                raise SkillBundleError("GitHub Skill 包存在链接、子模块或超限文件。")
            blob = await _json(client, f"{base}/git/blobs/{entry['sha']}", size * 2 + 4096)
            if blob.get("encoding") != "base64":
                raise SkillBundleError("GitHub 文件编码无效。")
            data = b64decode(blob["content"])
            if len(data) != size:
                raise SkillBundleError("GitHub 文件字节数与清单不一致。")
            remaining -= size
            archive.writestr(local, data)


async def _json(client, path, max_bytes, **kwargs):
    import json

    buffer = bytearray()
    async with client.stream("GET", path, **kwargs) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            if len(buffer) + len(chunk) > max_bytes:
                raise SkillBundleError("GitHub 读取超过导入限额。")
            buffer.extend(chunk)
    return json.loads(buffer)
