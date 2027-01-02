"""按消息快照和连续序号定位同一会话紧邻的成功生成。"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import aliased

from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.message import Message


@dataclass(frozen=True)
class PreviousChatTurn:
    conversation_id: str
    current_user_message_id: str
    user_message_id: str
    user_generation_id: str
    assistant_message_id: str
    assistant_generation_id: str


def previous_chat_run(turn: PreviousChatTurn, user_id: str, project_id: str | None, *columns):
    previous_user = aliased(Message)
    assistant = aliased(Message)
    current_message = aliased(Message)
    # 历史预检可能排除部分消息。用持久化序号识别物理删除留下的缺口。
    return (select(*columns)
        .select_from(ChatRun)
        .join(Conversation, Conversation.id == ChatRun.conversation_id)
        .join(previous_user, previous_user.id == ChatRun.user_message_id)
        .join(assistant, assistant.id == ChatRun.assistant_message_id)
        .join(current_message, current_message.id == turn.current_user_message_id)
        .where(
            ChatRun.source == "chat", previous_user.origin == "chat",
            assistant.origin == "chat", current_message.origin == "chat",
            ChatRun.user_id == user_id, ChatRun.project_id == project_id,
            Conversation.id == turn.conversation_id, Conversation.user_id == user_id,
            Conversation.project_id == project_id,
            previous_user.conversation_id == Conversation.id, assistant.conversation_id == Conversation.id,
            current_message.conversation_id == Conversation.id,
            previous_user.id == turn.user_message_id, previous_user.generation_id == turn.user_generation_id,
            previous_user.role == "user", previous_user.status == "done",
            assistant.id == turn.assistant_message_id, assistant.role == "assistant", assistant.status == "done",
            current_message.role == "user", assistant.history_mode == "complete",
            assistant.sequence == current_message.sequence - 1, previous_user.sequence == assistant.sequence - 1,
            ChatRun.generation_id == turn.assistant_generation_id, assistant.generation_id == ChatRun.generation_id,
            ChatRun.status == "succeeded", assistant.content != "",
        ))
