"""将原文中的限制绑定到当前用户、当前项目。这里只能缩小已有权限。"""

from contextvars import ContextVar
from dataclasses import dataclass, replace

from sqlalchemy import or_, select

from app.models.project_file import ProjectFile
from app.services.tools.file_intent import FileIntent


@dataclass(frozen=True)
class ToolRestriction:
    """移植自 DeepSeek Harness 的集合交集判定，出处和 MIT 许可见 third_party/README.md。"""

    allow: frozenset[str] | None = None
    deny: frozenset[str] = frozenset()

    def admits(self, name: str) -> bool:
        return (self.allow is None or name in self.allow) and name not in self.deny


@dataclass(frozen=True)
class FileScope:
    ids: ToolRestriction
    denied_names: frozenset[str]
    ambiguous: bool = False
    candidates: tuple[tuple[str, str], ...] = ()
    required_ids: frozenset[str] = frozenset()

    def declared(self, requirements):
        """同轮声明只能收窄原文候选。已保存的声明在恢复执行时同样生效。"""
        if not self.candidates:
            return self
        selected = {r["target"] for r in requirements if r["kind"] == "resource"}
        allowed = self.required_ids | frozenset(key for target, key in self.candidates
                                                if target in selected and self.ids.admits(key))
        return replace(self, ids=ToolRestriction(allowed, self.ids.deny))

    def permits(self, args):
        ids = list(args.get("file_ids") or ())
        if args.get("file_id"):
            ids.append(args["file_id"])
        return (all(self.ids.admits(item.strip()) for item in ids)
                and (args.get("file_name") or "").strip() not in self.denied_names)

    def restrict(self, statement):
        if self.ids.allow is not None:
            statement = statement.where(ProjectFile.id.in_(self.ids.allow))
        if self.ids.deny:
            statement = statement.where(ProjectFile.id.not_in(self.ids.deny))
        if self.denied_names:
            statement = statement.where(ProjectFile.file_name.not_in(self.denied_names))
        return statement


# 每个调用独立传入文件线程，不能把请求范围写到共享 Provider 上。
current_file_scope: ContextVar[FileScope | None] = ContextVar("current_file_scope", default=None)


def resolve_file_scope(intent: FileIntent, *, db, user_id, project_id, constrain_targets: bool):
    """只查原文引用的定位列。文件名重名时不能靠模型猜测一个 ID。"""
    if intent.forbid_files:
        return FileScope(ToolRestriction(frozenset()), frozenset())
    positive = set(intent.required)
    blocked = set(intent.targets("excluded")) | (set(intent.targets("other")) - positive)
    candidates = set(intent.candidates)
    targets = (positive | candidates) if constrain_targets else set()
    if not blocked and not targets:
        return None
    denied_ids = {t.split(":", 1)[1] for t in blocked if t.startswith("file_id:")}
    denied_names = frozenset(t.split(":", 1)[1] for t in blocked if t.startswith("file_name:"))
    conflict = bool(set(intent.targets("required")) & blocked)
    allowed = None
    bindings = []
    required_ids = set()
    if db is not None and project_id and user_id:
        names = {t.split(":", 1)[1] for t in targets if t.startswith("file_name:")}
        ids = {t.split(":", 1)[1] for t in targets if t.startswith("file_id:")}
        rows = db.execute(select(ProjectFile.id, ProjectFile.file_name).where(
            ProjectFile.user_id == user_id, ProjectFile.project_id == project_id,
            or_(ProjectFile.file_name.in_(names | denied_names), ProjectFile.id.in_(ids)))).all()
        matches = {}
        for row in rows:
            matches.setdefault(row.file_name, set()).add(row.id)
            if row.file_name in denied_names:
                denied_ids.add(row.id)
        if targets:
            for name in names:
                found = matches.get(name, set())
                if len(found) > 1:
                    conflict = True
                else:
                    ids.update(found)
            for row in rows:
                for key, value in (("file_name", row.file_name), ("file_id", row.id)):
                    target = f"{key}:{value}"
                    if target in positive:
                        required_ids.add(row.id)
                    elif target in candidates:
                        bindings.append((value, row.id))
            conflict |= bool(ids & denied_ids)
            allowed = frozenset(ids)
    # 单个排除项只收窄文件集合；仅有引文或输出名时，没有可用的文件输入。
    if conflict or (constrain_targets and not targets and intent.targets("other") and not intent.targets("excluded")):
        allowed = frozenset()
    return FileScope(ToolRestriction(allowed, frozenset(denied_ids)), denied_names, conflict, tuple(bindings), frozenset(required_ids))
