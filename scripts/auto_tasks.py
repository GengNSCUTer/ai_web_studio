"""Auto 小题集。只在临时库中构造资料，评分字段不会送入用户消息。"""

from dataclasses import dataclass
import json
from pathlib import Path

from app.models.conversation import Conversation
from app.models.knowledge import KnowledgeBase, KnowledgeDocument, KnowledgeChunk
from app.models.message import Message
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.user import User
from app.schemas.message import ChatStreamRequest
from app.services.chat_run_service import ChatRunService
from scripts.followup_experiment import OWNER


@dataclass(frozen=True)
class Task:
    name: str
    query: str
    files: tuple[tuple[str, str], ...]
    answer: str
    history: str = ""
    knowledge: tuple[str, ...] = ()
    fault: str = ""
    excluded: tuple[tuple[str, str], ...] = ()
    named: bool = False
    distractors: tuple[tuple[str, str], ...] = ()

    def file_id(self, name):
        if self.named:
            return "record-" + str([n for n, _ in self.workspace_files].index(name))
        return "ref-" + name if self.fault else name

    @property
    def workspace_files(self):
        files = self.files + self.excluded + self.distractors
        return tuple(sorted(files)) if self.distractors else files

    @property
    def group(self):
        if self.fault:
            return "recovery"
        if self.excluded:
            return "scope"
        if self.named and not self.knowledge and len(self.files) == 1:
            return "named"
        return "rag" if self.knowledge else "compare"


def load_tasks():
    """只读取统一题本，分组和顺序与原报告接口一致。"""
    dataset = json.loads((Path(__file__).resolve().parents[1] / "backend/evals/auto.json").read_text())
    groups = {"known": [], "holdout": [], "recovery": []}
    seen = set()
    for case in dataset["cases"]:
        item = dict(case)
        name, suite = item.pop("id"), item.pop("suite")
        if (name in seen or not item.pop("title").strip()
                or item.pop("split") != ("test" if suite == "recovery" else "dev")):
            raise ValueError("Auto 题号、标题或分组错误")
        seen.add(name)
        for field in ("files", "excluded", "distractors"):
            item[field] = tuple((key, body) for key, body in item.get(field, ()))
        item["knowledge"] = tuple(item.get("knowledge", ()))
        groups[suite].append(Task(name=name, **item))
    if [len(group) for group in groups.values()] != [6, 12, 6]:
        raise ValueError("Auto 各组题数错误")
    return dataset["name"], dataset["version"], tuple(groups["known"]), tuple(groups["holdout"]), tuple(groups["recovery"])


DATASET, DATASET_VERSION, TASKS, HOLDOUT, RECOVERY = load_tasks()


def seed(db, task, model, *, thinking=False):
    db.add(Project(id="project", user_id=OWNER, name="合成工作区", default_model=model))
    db.flush()
    db.add(Conversation(id="chat", project_id="project", user_id=OWNER, model_name=model,
                        message_sequence_high_water=2 if task.history else 0))
    for name, body in task.workspace_files:
        db.add(ProjectFile(id=task.file_id(name), project_id="project", user_id=OWNER,
                           file_name=name + ".md", kind="file", storage_key="fixture", parsed_text=body))
    db.flush()
    if task.history:
        db.add_all([Message(conversation_id="chat", sequence=1, role="user", content=task.history),
                    Message(conversation_id="chat", sequence=2, role="assistant", content="好的，按这些要求比较。")])
    if task.knowledge:
        db.add(KnowledgeBase(id="kb", user_id=OWNER, name="合成规则", retrieval_mode="lexical",
                             rerank_enabled=False, max_context_chunks=1, retrieval_top_k=2))
        db.flush()
        for i, body in enumerate(task.knowledge):
            name = f"rule-{i}.md"
            db.add(KnowledgeDocument(id=name, user_id=OWNER, knowledge_base_id="kb", file_name=name,
                                     storage_key="fixture", parse_status="success", index_status="indexed"))
            db.flush()
            db.add(KnowledgeChunk(id=f"chunk-{i}", user_id=OWNER, knowledge_base_id="kb", document_id=name,
                vector_id=i+1, chunk_index=0, content=body, content_hash=f"fixture-{i}", char_count=len(body),
                token_estimate=len(body), metadata_json=json.dumps({"file_name": name})))
    db.commit()
    payload = ChatStreamRequest(conversation_id="chat", content=task.query, tool_run_mode="auto", thinking_enabled=thinking,
                                knowledge_base_id="kb" if task.knowledge else None)
    return ChatRunService(db).create(user=db.get(User, OWNER), payload=payload).id
