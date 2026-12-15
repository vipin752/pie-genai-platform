"""In-memory conversation/run store. See models.py's module docstring for
why this is memory-only and what that means.

Everything here is bounded, oldest first out, so a long-running process
does not grow without limit."""

from __future__ import annotations

from pie_genai.conversations.models import Conversation, Message, Run


class ConversationNotFoundError(KeyError):
    pass


class RunNotFoundError(KeyError):
    pass


class ConversationStore:
    def __init__(
        self,
        max_conversations: int = 1_000,
        max_messages_per_conversation: int = 200,
        max_runs: int = 5_000,
    ) -> None:
        self._conversations: dict[str, Conversation] = {}
        self._runs: dict[str, Run] = {}
        self._max_conversations = max_conversations
        self._max_messages = max_messages_per_conversation
        self._max_runs = max_runs

    def create_conversation(self) -> Conversation:
        conv = Conversation()
        self._conversations[conv.id] = conv
        while len(self._conversations) > self._max_conversations:
            self.delete_conversation(next(iter(self._conversations)))
        return conv

    def get_conversation(self, conversation_id: str) -> Conversation:
        try:
            return self._conversations[conversation_id]
        except KeyError as exc:
            raise ConversationNotFoundError(conversation_id) from exc

    def list_conversations(self) -> list[Conversation]:
        return sorted(self._conversations.values(), key=lambda c: c.created_at, reverse=True)

    def delete_conversation(self, conversation_id: str) -> None:
        self._conversations.pop(conversation_id, None)
        # Runs hold the answers, so deleting a conversation deletes them too.
        self._runs = {
            run_id: run
            for run_id, run in self._runs.items()
            if run.conversation_id != conversation_id
        }

    def add_message(self, conversation_id: str, message: Message) -> None:
        messages = self.get_conversation(conversation_id).messages
        messages.append(message)
        del messages[: -self._max_messages]
        # Recently used conversations are the last to be dropped.
        self._conversations[conversation_id] = self._conversations.pop(conversation_id)

    def save_run(self, run: Run) -> None:
        self._runs[run.id] = run
        while len(self._runs) > self._max_runs:
            del self._runs[next(iter(self._runs))]

    def get_run(self, run_id: str) -> Run:
        try:
            return self._runs[run_id]
        except KeyError as exc:
            raise RunNotFoundError(run_id) from exc
