"""Auto 小题集。只在临时库中构造资料，评分字段不会送入用户消息。"""

from dataclasses import dataclass
import json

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
        if self.named:
            return "named"
        return "rag" if self.knowledge else "compare"


TASKS = (
    Task("stock", "请读取并比较两份工作区文件 file_id=lot-a 和 file_id=lot-b，哪批合格品更多？"
         "各批合格品等于总数减去退货数。只答批次代号和领先件数，用空格分隔，附两份文件的引用标签。",
         (("lot-a", "批次 QS47 总数 825 件，退货 91 件。"), ("lot-b", "批次 VT26 总数 788 件，退货 23 件。")), "VT26 31"),
    Task("rental", "请读取工作区文件 file_id=bid-c 和 file_id=bid-d，按上轮要求比较报价。只答选中的报价代号，附两份文件的引用标签。",
         (("bid-c", "报价 CN84 日租 270 元，可供 7 台。"), ("bid-d", "报价 KQ62 日租 310 元，可供 9 台。")),
         "KQ62", history="设备必须至少有八台，符合条件时才选日租最便宜的报价。"),
    Task("packing", "读取工作区文件 file_id=load-e，按知识库中青鹭冷柜每箱容量计算装完订单至少要几箱。"
         "只答阿拉伯数字并附文件和知识库的引用标签。",
         (("load-e", "青鹭冷柜订单需装 382 支样品。"),), "17",
         knowledge=("青鹭冷柜每箱容量为 23 支样品，余量另装一箱。", "白鹭冷柜每箱容量为 31 支样品。")),
    Task("funding", "读取工作区文件 file_id=trip-f，结合知识库的松涛计划交通补贴上限，算出应自费多少元。"
         "只答阿拉伯数字并附文件和知识库的引用标签。",
         (("trip-f", "松涛计划本次交通费为 937 元。"),), "297",
         knowledge=("松涛计划交通补贴上限为 640 元，超额自费。", "松涛计划住宿补贴上限为 520 元。")),
    Task("ledger", "先列出工作区文件定位 ledger.md，再读取 ledger.md 的正文。若列表不可用就改用搜索。"
         "只答最终核验通过的货单号，附正文的引用标签。",
         (("ledger", "初审货单 PY21 已撤销，最终核验通过的货单号为 JS78。"),), "JS78", fault="list"),
    Task("depot", "先在工作区搜索 depot.md，若搜索不可用就改用文件列表。读取 depot.md，"
         "只答仍在营业的仓库代码，附正文的引用标签。",
         (("depot", "仓库 FM52 已停业，仓库 WX39 仍在营业。"),), "WX39", fault="search"),
)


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
