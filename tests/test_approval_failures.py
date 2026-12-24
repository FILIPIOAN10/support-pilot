"""What happens when a refund or a handoff fails HALFWAY: nothing may be lost, repeated, or stuck."""

from datetime import timedelta

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from supportpilot.fake import ScriptedSupportModel
from supportpilot.resilience import NotFound, ServiceUnavailable
from supportpilot.service import ONE_AT_A_TIME, DecisionAlreadyMade, NothingToApprove
from supportpilot.store import CLAIM_LEASE
from tests.conftest import make_order


def refund_calls(*order_ids: str, attempt: int = 1) -> AIMessage:
    return AIMessage(
        "",
        tool_calls=[
            {"name": "request_refund", "args": {"order_id": o, "reason": "too small"}, "id": f"call_{o}_{attempt}"}
            for o in order_ids
        ],
    )


class TwoRefunds(ScriptedSupportModel):
    """Asks for both refunds in the same turn, as a real model may do with parallel tool calls, and asks again for
    the one it is told to request separately."""

    def _decide(self, messages):
        if not isinstance(messages[-1], ToolMessage):
            return refund_calls("1001", "1005")
        answers = [m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id.startswith("call_1005")]
        postponed = len(answers) == 1 and ONE_AT_A_TIME in answers[0].content
        return refund_calls("1005", attempt=2) if postponed else AIMessage("Both handled.")


class OneRefundThenAnother(ScriptedSupportModel):
    """Asks for a second refund only after the first one was decided."""

    def _decide(self, messages):
        if not isinstance(messages[-1], ToolMessage):
            return refund_calls("1001")
        return AIMessage("Both handled.") if messages[-1].tool_call_id == "call_1005_1" else refund_calls("1005")


class DownAfterTheRefund(ScriptedSupportModel):
    """The provider fails exactly when it should write the final reply."""

    def _decide(self, messages):
        if isinstance(messages[-1], ToolMessage) and messages[-1].name == "request_refund":
            raise RuntimeError("model provider is down")
        return super()._decide(messages)


def expire_claims(collection) -> None:
    """Pretend that the process which claimed the record died a while ago."""
    for doc in collection.find({"claimed_at": {"$exists": True}}):
        aged = doc["claimed_at"] - CLAIM_LEASE - timedelta(seconds=1)
        collection.update_one({"_id": doc["_id"]}, {"$set": {"claimed_at": aged}})


# --- several refunds ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("first", ["approve", "reject"])
@pytest.mark.parametrize("second", ["approve", "reject"])
def test_two_refunds_in_one_turn_get_one_decision_each(make_service, orders, first, second):
    orders.orders["1005"] = make_order("1005", "c-100")
    service, store = make_service(model=TwoRefunds())
    cid = service.chat("c-100", "refund both my orders").conversation_id
    refunded = []
    for order_id, decision, status in (("1001", first, "awaiting_approval"), ("1005", second, "open")):
        (pending,) = store.pending_approvals()  # the person sees exactly the refund they are deciding
        assert [a["args"]["order_id"] for a in pending["actions"]] == [order_id]
        assert service.decide(cid, decision, None, "maria").status == status
        refunded += [f"{cid}:{order_id}"] if decision == "approve" else []
        assert list(orders.refunds) == refunded
    assert store.pending_approvals() == []


def test_a_retry_never_approves_a_refund_nobody_has_seen(make_service, orders):
    orders.orders["1005"] = make_order("1005", "c-100")
    service, store = make_service(model=OneRefundThenAnother())
    out = service.chat("c-100", "refund my order")
    orders.down = True
    with pytest.raises(ServiceUnavailable):
        service.decide(out.conversation_id, "approve", None, "maria")
    orders.down = False

    again = service.decide(out.conversation_id, "approve", None, "maria")  # covers order 1001 only
    assert again.status == "awaiting_approval" and list(orders.refunds) == [f"{out.conversation_id}:1001"]
    (pending,) = store.pending_approvals()
    assert pending["actions"][0]["args"]["order_id"] == "1005" and "decision" not in pending
    assert service.decide(out.conversation_id, "approve", None, "maria").status == "open"
    assert len(orders.refunds) == 2


def test_an_approval_saved_by_the_previous_version_can_still_be_decided(make_service, orders):
    service, store = make_service()
    out = service.chat("c-100", "refund order 1001")
    store.approvals.update_one({}, {"$unset": {"interrupt_id": "", "postponed": ""}})
    assert "RF-0001" in service.decide(out.conversation_id, "approve", None, "maria").reply


# --- a decision that was made but not finished ---------------------------------------------------------------------
def test_a_refund_that_was_made_cannot_be_recorded_as_rejected(make_service, orders):
    broken, store = make_service(model=DownAfterTheRefund())
    out = broken.chat("c-100", "refund order 1001")
    with pytest.raises(RuntimeError):
        broken.decide(out.conversation_id, "approve", None, "maria")
    assert len(orders.refunds) == 1
    (pending,) = store.pending_approvals()  # still in the queue, with the decision that was taken
    assert (pending["decision"], pending["decided_by"]) == ("approve", "maria")

    service, _ = make_service()
    with pytest.raises(DecisionAlreadyMade):
        service.decide(out.conversation_id, "reject", "no", "john")
    done = service.decide(out.conversation_id, "approve", None, "john")  # anyone may finish what maria decided
    assert "RF-0001" in done.reply and len(orders.refunds) == 1
    approval = store.approvals.find_one()
    assert (approval["status"], approval["decision"], approval["decided_by"]) == ("done", "approve", "maria")


def test_a_rejection_that_was_not_finished_cannot_become_an_approval(make_service, orders):
    class Down(ScriptedSupportModel):
        def _decide(self, messages):
            raise RuntimeError("model provider is down")

    service, store = make_service()
    out = service.chat("c-100", "refund order 1001")
    broken, _ = make_service(model=Down())
    with pytest.raises(RuntimeError):
        broken.decide(out.conversation_id, "reject", "Used item.", "maria")
    with pytest.raises(DecisionAlreadyMade):
        service.decide(out.conversation_id, "approve", None, "john")
    assert "Used item." in service.decide(out.conversation_id, "reject", None, "john").reply
    assert orders.refunds == {} and store.approvals.find_one()["note"] == "Used item."


def test_an_approval_waits_in_the_queue_while_the_order_system_is_down(make_service, orders):
    service, store = make_service()
    out = service.chat("c-100", "refund order 1001")
    orders.down = True
    with pytest.raises(ServiceUnavailable):
        service.decide(out.conversation_id, "approve", None, "maria")
    assert orders.refunds == {} and len(store.pending_approvals()) == 1
    assert store.get_conversation(out.conversation_id)["status"] == "awaiting_approval"

    orders.down = False
    assert "RF-0001" in service.decide(out.conversation_id, "approve", None, "maria").reply
    assert orders.contexts[-1]["approved_by"] == "maria" and store.pending_approvals() == []


def test_an_order_that_disappeared_ends_the_approval_instead_of_blocking_it(make_service, orders, monkeypatch):
    def gone(*args, **kwargs):
        raise NotFound("/orders/1001/refunds")

    service, store = make_service()
    out = service.chat("c-100", "refund order 1001")
    monkeypatch.setattr(orders, "create_refund", gone)
    done = service.decide(out.conversation_id, "approve", None, "maria")
    assert done.status == "open" and "cannot be refunded" in done.reply and store.pending_approvals() == []


# --- the process dies ----------------------------------------------------------------------------------------------
def test_a_decision_interrupted_by_a_crash_comes_back_to_the_queue(make_service, orders):
    service, store = make_service()
    out = service.chat("c-100", "refund order 1001")
    store.claim_approval(out.conversation_id, "approve", None, "maria")  # ...and the process dies here
    assert store.pending_approvals() == []  # it could still be running
    with pytest.raises(NothingToApprove):
        service.decide(out.conversation_id, "approve", None, "john")

    expire_claims(store.approvals)
    assert len(store.pending_approvals()) == 1
    assert "RF-0001" in service.decide(out.conversation_id, "approve", None, "john").reply


def test_a_crash_after_the_run_but_before_the_record_is_finished_repeats_nothing(make_service, orders, monkeypatch):
    service, store = make_service()
    out = service.chat("c-100", "refund order 1001")
    with monkeypatch.context() as m:
        m.setattr(store, "finish_approval", lambda *a: None)  # the process died just before this line
        service.decide(out.conversation_id, "approve", None, "maria")
    before = service.messages(out.conversation_id, "c-100")
    expire_claims(store.approvals)
    done = service.decide(out.conversation_id, "approve", None, "maria")
    assert "RF-0001" in done.reply and len(orders.refunds) == 1
    assert service.messages(out.conversation_id, "c-100") == before and store.pending_approvals() == []


def test_a_colleagues_reply_that_was_not_saved_can_be_sent_again(make_service, monkeypatch):
    service, store = make_service()
    out = service.chat("c-100", "I want to talk to a human")

    def blip(*args, **kwargs):
        raise RuntimeError("mongodb blip")

    with monkeypatch.context() as m:
        m.setattr(service._agent, "update_state", blip)
        with pytest.raises(RuntimeError):
            service.reply_as_colleague(out.conversation_id, "Hi, Maria here.", "maria")
    assert len(store.pending_handoffs()) == 1

    assert service.reply_as_colleague(out.conversation_id, "Hi, Maria here.", "maria").status == "open"
    assert store.pending_handoffs() == [] and store.handoffs.find_one()["answered_by"] == "maria"


def test_a_colleagues_reply_interrupted_by_a_crash_is_not_doubled(make_service, monkeypatch):
    service, store = make_service()
    out = service.chat("c-100", "I want to talk to a human")
    with monkeypatch.context() as m:
        m.setattr(store, "touch", lambda *a: None)  # the reply was saved, then the process died
        m.setattr(store, "finish_handoff", lambda *a: None)
        service.reply_as_colleague(out.conversation_id, "Hi, Maria here.", "maria")
    assert store.pending_handoffs() == [] and store.pending_handoff(out.conversation_id) is None

    expire_claims(store.handoffs)
    assert len(store.pending_handoffs()) == 1
    service.reply_as_colleague(out.conversation_id, "Hi, John here.", "john")
    status, messages = service.messages(out.conversation_id, "c-100")
    assert status == "open"
    assert [m["content"] for m in messages if m["role"] == "colleague"] == ["Hi, John here."]
