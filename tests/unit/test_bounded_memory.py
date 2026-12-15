"""In-memory stores must stay a fixed size however long the service runs."""

import pytest
from fastapi.testclient import TestClient

from pie_genai.api.app import create_app
from pie_genai.conversations.models import Message, MessageRole, Run
from pie_genai.conversations.store import (
    ConversationNotFoundError,
    ConversationStore,
    RunNotFoundError,
)
from pie_genai.llm.usage import UsageRecord, UsageTracker
from pie_genai.tools.base import ToolExecutionResult
from pie_genai.tools.execution import ToolAuditLog


def _message(conv_id: str, text: str = "x") -> Message:
    return Message(conversation_id=conv_id, role=MessageRole.USER, content=text)


def test_oldest_idle_conversation_is_dropped_first():
    store = ConversationStore(max_conversations=2)
    first, second = store.create_conversation(), store.create_conversation()
    store.add_message(first.id, _message(first.id))  # first is now the more recent
    store.create_conversation()
    assert store.get_conversation(first.id)
    with pytest.raises(ConversationNotFoundError):
        store.get_conversation(second.id)


def test_messages_and_runs_are_capped_at_the_newest():
    store = ConversationStore(max_messages_per_conversation=3, max_runs=3)
    conv = store.create_conversation()
    runs = []
    for i in range(10):
        store.add_message(conv.id, _message(conv.id, str(i)))
        runs.append(Run(conversation_id=conv.id, message_id="m"))
        store.save_run(runs[-1])
    assert [m.content for m in conv.messages] == ["7", "8", "9"]
    assert store.get_run(runs[-1].id)
    with pytest.raises(RunNotFoundError):
        store.get_run(runs[0].id)


def test_deleting_a_conversation_deletes_its_answers():
    store = ConversationStore()
    conv = store.create_conversation()
    run = Run(conversation_id=conv.id, message_id="m")
    store.save_run(run)
    store.delete_conversation(conv.id)
    with pytest.raises(RunNotFoundError):
        store.get_run(run.id)


def test_usage_totals_survive_dropped_records():
    usage = UsageTracker(max_records=2)
    for i in range(10):
        usage.record(UsageRecord("m", "p", success=i % 2 == 0, retryable_failure=False, latency_ms=1, tokens=5))
    assert len(usage.all()) == 2
    assert (usage.total_tokens(), usage.total_tokens("m"), usage.total_tokens("other")) == (50, 50, 0)
    assert (usage.success_rate("m"), usage.success_rate("other")) == (0.5, None)


def test_audit_log_is_capped():
    log = ToolAuditLog(max_records=2)
    for i in range(5):
        log.record(ToolExecutionResult(f"t{i}", "a", True, True, None, None, 0.0))
    assert [r.tool_id for r in log.all()] == ["t3", "t4"]


@pytest.mark.parametrize("content", ["", "x" * 8_001])
def test_empty_or_oversized_messages_are_rejected(content):
    client = TestClient(create_app())
    conv = client.post("/api/v1/conversations").json()["id"]
    assert client.post(f"/api/v1/conversations/{conv}/messages", json={"content": content}).status_code == 422
