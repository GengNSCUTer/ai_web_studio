"""按单次普通 Auto 请求授权补查本人问题。摘录只进入本次回答的可裁剪参考层。"""

import json

from fastapi import HTTPException
from sqlalchemy import select

from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.personal import PersonalHandoff, PersonalTask
from app.models.project import Project
from app.repositories.conversation_repo import ConversationRepository
from app.repositories.project_repo import ProjectRepository
from app.schemas.conversation import QuestionSearch
from app.services.agent_graph.context_reads import BoundRead, ContextReader
from app.services.conversation_service import ConversationService
from app.services.memory_extraction_policy import REDACTED, redact_source, requests_no_persistence
from app.services.memory_injection_policy import memory_opt_out
from app.services.tools.action_guard import _denies
from app.services.tools.file_intent import _clauses
from app.services.tools.sensitive_text import contains_personal, contains_secret


def ordinary_conversation(db, user_id, project_id, conversation_id):
    return bool(db.scalar(select(Conversation.id).join(Project, Project.id == Conversation.project_id).where(
        Conversation.id == conversation_id, Conversation.user_id == user_id,
        Project.id == project_id, Project.user_id == user_id,
        ~select(PersonalTask.id).where(PersonalTask.conversation_id == Conversation.id).exists(),
        ~select(PersonalHandoff.task_id).where(PersonalHandoff.conversation_id == Conversation.id).exists())))


def _denial_text(part):
    """只在判定副本中隔开词尾的“别”，保留英文词界和原始检索文本。"""
    if "别" not in part:
        return part
    previous = ""
    result = []
    for ch in part:
        # 仅排除明确的非否定词尾，其他含糊请求保留拒绝语义。
        if ch == "别" and previous in {"分", "类", "识", "级", "特"}:
            ch = "、"
        result.append(ch)
        if not ch.isspace():
            previous = ch
    return "".join(result)


def _private(text, search_actions=()):
    if (requests_no_persistence(text) or memory_opt_out(text) or contains_secret(text)
            or contains_personal(text) or REDACTED in redact_source(text)):
        return True
    value = "".join(text.casefold().split())
    if any(word in value for word in ("隐私", "保密", "私密", "不要外传", "仅限本轮", "private", "confidential")):
        return True
    topics = ("历史", "上次", "以前", "之前", "过去", "旧问题", "其他会话", "其它会话", "聊天记录", "对话记录", "记忆",
              "长期记忆", "过往", "其他对话", "旧对话", "旧会话")
    # 本轮拒绝跨会话回看时，即使同时勾选也不开放读取。
    negatives = ("不想", "不希望", "不要", "不用", "不能", "无需", "禁止", "不得", "请勿", "勿", "不查", "不看", "不读", "不使用",
                 "不允许", "不参考", "不访问", "不回顾", "不检索", "不搜")
    english = ("history", "memory", "memories", "past", "previous", "prior", "old chats")
    reads = ("查", "搜", "读", "看", "参考", "回顾", "用我", "使用我", "调取", "翻")
    if any(word in value for word in ("只看本轮", "只用本轮", "仅限当前会话", "仅根据本轮", "仅看本条")):
        return True
    english_targets = tuple(word.split() for word in english) + ((["search"],) if search_actions else ())
    for part, _ in _clauses(text.casefold().replace(",", "，")):
        clause = "".join(part.split())
        mentions_history = any(topic in clause for topic in topics)
        if mentions_history and any(word in clause for word in negatives):
            return True
        targets = topics + search_actions + (reads if mentions_history else ())
        if _denies(_denial_text(part), targets, english_targets):
            return True
        if (any(word in clause for word in ("don't", "don’t", "donot", "never", "without", "ignore"))
                and any(word in part for word in english)):
            return True
    return False


def _binding(row):
    return [row.conversation_id, row.id, row.generation_id, row.updated_at.isoformat()]


class QuestionHistory:
    def __init__(self, assembly, sessions, user_id, run_id):
        self.sessions = sessions
        self.user_id, self.project, self.conversation = user_id, assembly.project_id, assembly.conversation_id
        self.run_id, self.assistant_id = run_id, assembly.assistant_id
        self.generation, self.message_id = assembly.assistant_generation_id, assembly.user_message_id
        self.query = assembly.query
        self.matches = {}
        self.used = False

    def authorized(self, db):
        run = db.get(ChatRun, self.run_id)
        if (not run or run.status != "running" or run.source != "chat" or run.schedule_id
                or run.execution_mode != "interactive" or run.user_id != self.user_id
                or run.conversation_id != self.conversation or run.project_id != self.project
                or run.user_message_id != self.message_id or run.assistant_message_id != self.assistant_id
                or run.generation_id != self.generation):
            return False
        request = json.loads(run.request_json)
        payload = request["payload"]
        if (request.get("kind") != "new" or payload.get("question_history_project_id") != self.project
                or payload.get("conversation_id") != self.conversation or payload.get("content") != self.query
                or payload.get("tool_run_mode") != "auto" or payload.get("skill_key")
                or payload.get("team_mode") or payload.get("parallel_analysis")):
            return False
        current = db.execute(ConversationRepository.question_scope(self.user_id, self.project).where(
            Message.id == self.message_id, Message.conversation_id == self.conversation)).first()
        return bool(current and current.content == self.query and db.scalar(select(Message.id).where(
            Message.id == self.assistant_id, Message.conversation_id == self.conversation,
            Message.generation_id == self.generation, Message.role == "assistant", Message.status == "streaming")))

    async def read(self, focus):
        self.used = True
        candidates = {}

        def accept(row):
            if (len(self.matches) + len(candidates) >= 3 or row.id in self.matches
                    or len(row.content) > 4000 or _private(row.content)):
                return False
            candidates[row.id] = row
            return True

        with self.sessions() as db:
            if not self.authorized(db):
                return 0
            service = ConversationService(ConversationRepository(db), ProjectRepository(db))
            page = service.search_questions(self.user_id, QuestionSearch(project_id=self.project, keyword=focus),
                                            exclude_conversation=self.conversation, accept=accept)
        if not page or not page.items:
            return 0
        matches = {hit.message_id: (candidates[hit.message_id], hit.excerpt) for hit in page.items}
        return BoundRead([_binding(row) for row, _ in matches.values()], lambda: self.matches.update(matches))

    def render(self):
        if self.matches:
            return json.dumps([excerpt for _, excerpt in self.matches.values()], ensure_ascii=False)

    def check_publication(self, db, *, lock=True):
        if self.authorized(db):
            stmt = ConversationRepository.question_scope(self.user_id, self.project).where(
                Message.conversation_id != self.conversation, Message.id.in_(self.matches))
            rows = db.execute(stmt.with_for_update(read=True) if lock else stmt).all()
            if len(rows) == len(self.matches) and all(row == self.matches[row.id][0] for row in rows):
                return
        raise HTTPException(409, "历史问题的授权范围或原文已变化")

    async def verify(self):
        with self.sessions() as db:
            self.check_publication(db, lock=False)

    def guard(self, previous):
        async def verify():
            if previous:
                await previous()
            await self.verify()
        return verify


def question_reader(assembly, sessions, user_id, persistence, search_actions):
    if (not assembly.project_id or assembly.project_id != persistence.question_history_project_id
            or persistence.shared_budget or persistence.handoff or _private(assembly.query, search_actions)):
        return None
    history = QuestionHistory(assembly, sessions, user_id, persistence.claim.run_id)
    assembly.question_history = history
    return ContextReader("仅当需要回忆本人在本工作区其他会话问过的问题时补查。focus 取原问题中的主题词（2至80字）。"
                         "仅返回新增背景条数，摘录仅供回答阶段理解，不能用于事实核验或工具调用。",
                         history.read, lambda text: len(text) <= 80 and "\x00" not in text and not _private(text))
