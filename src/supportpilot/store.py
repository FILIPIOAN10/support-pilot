"""MongoDB: the records around a conversation. (The messages themselves live in the LangGraph checkpoint, same database.)

Why a document store here: a conversation is one self-contained record that is read and written whole, its shape
changes as the agent grows (new fields, new tools) and there are no joins - the textbook fit for documents.
The relational database stays where integrity across tables matters (project 1: documents <-> chunks).
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from pymongo import DESCENDING, ReturnDocument
from pymongo.database import Database

log = logging.getLogger(__name__)

# How long a claimed approval or handoff belongs to the process that claimed it. Longer than any real run, so a claim
# older than this means that the process died: the record is offered again instead of staying locked forever.
CLAIM_LEASE = timedelta(minutes=10)


def _now() -> datetime:
    return datetime.now(UTC)


def _waiting(claimed_status: str) -> dict[str, Any]:
    """Records that wait for a person: never claimed, or claimed by a process that died."""
    return {"$or": [{"status": "pending"}, {"status": claimed_status, "claimed_at": {"$lt": _now() - CLAIM_LEASE}}]}


class Store:
    def __init__(self, db: Database):
        self.conversations = db["conversations"]
        self.approvals = db["approvals"]
        self.handoffs = db["handoffs"]

    def ensure_indexes(self) -> None:
        self.conversations.create_index([("customer_id", 1), ("updated_at", DESCENDING)])
        self.approvals.create_index([("status", 1), ("requested_at", 1)])
        self.approvals.create_index("conversation_id")
        self.handoffs.create_index([("status", 1), ("requested_at", 1)])
        self.handoffs.create_index("conversation_id")

    # --- conversations -------------------------------------------------------------------------------------------
    def new_conversation(self, customer_id: str) -> str:
        conversation_id = uuid4().hex
        self.conversations.insert_one(
            {
                "_id": conversation_id,
                "customer_id": customer_id,
                "status": "open",
                "created_at": _now(),
                "updated_at": _now(),
                "usage": {"input_tokens": 0, "output_tokens": 0},
            }
        )
        return conversation_id

    def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        return self.conversations.find_one({"_id": conversation_id})

    def touch(self, conversation_id: str, status: str, usage: dict[str, int] | None = None) -> None:
        update: dict[str, Any] = {"$set": {"status": status, "updated_at": _now()}}
        if usage:
            update["$inc"] = {f"usage.{k}": v for k, v in usage.items()}
        self.conversations.update_one({"_id": conversation_id}, update)

    def add_usage(self, conversation_id: str, usage: dict[str, int]) -> None:
        """Tokens spent outside a chat turn (a colleague's draft), so the conversation's cost stays complete."""
        self.conversations.update_one({"_id": conversation_id}, {"$inc": {f"usage.{k}": v for k, v in usage.items()}})

    # --- approvals ------------------------------------------------------------------------------------------------
    #   pending -> deciding -> done
    #      ^----------'   the run failed, or its process died: back in the queue, WITH the decision that was taken
    def open_approval(
        self, conversation_id: str, customer_id: str, actions: list[dict[str, Any]], interrupt_id: str
    ) -> None:
        """One record per pause of the agent: the same pause reported twice (a retried run) is not a second approval.
        A person decides about ONE refund, the first; the agent is told to ask again for the postponed ones."""
        self.approvals.update_one(
            {"conversation_id": conversation_id, "interrupt_id": interrupt_id},
            {
                "$setOnInsert": {
                    "customer_id": customer_id,
                    "actions": actions[:1],
                    "postponed": len(actions) - 1,
                    "status": "pending",
                    "requested_at": _now(),
                }
            },
            upsert=True,
        )

    def pending_approvals(self) -> list[dict[str, Any]]:
        return list(self.approvals.find(_waiting("deciding")).sort("requested_at", 1))

    def pending_approval(self, conversation_id: str) -> dict[str, Any] | None:
        return self.approvals.find_one({"conversation_id": conversation_id} | _waiting("deciding"))

    def claim_approval(
        self, conversation_id: str, decision: str, note: str | None, admin: str
    ) -> dict[str, Any] | None:
        """Atomic: of two admins clicking at once, exactly one gets the document, the other gets None.

        The decision is written BEFORE anything runs, and it is final: if the run fails halfway, the refund may already
        exist, so the approval can only be finished with the same decision, never turned into the opposite one."""
        waiting = {"conversation_id": conversation_id} | _waiting("deciding")
        claim = {"status": "deciding", "claimed_at": _now()}
        first = {"decision": decision, "note": note, "decided_by": admin, "decided_at": _now()}
        return self.approvals.find_one_and_update(
            waiting | {"decision": None}, {"$set": claim | first}, return_document=ReturnDocument.AFTER
        ) or self.approvals.find_one_and_update(
            waiting | {"decision": decision}, {"$set": claim}, return_document=ReturnDocument.AFTER
        )

    # claimed_at in the filter = "only if the claim is still mine", not taken over by someone else after the lease
    def release_approval(self, claim: dict[str, Any]) -> None:
        """The run failed: back in the queue, so the same decision can be retried."""
        self.approvals.update_one(
            {"_id": claim["_id"], "claimed_at": claim["claimed_at"]}, {"$set": {"status": "pending"}}
        )

    def finish_approval(self, claim: dict[str, Any]) -> None:
        self.approvals.update_one(
            {"_id": claim["_id"], "claimed_at": claim["claimed_at"]}, {"$set": {"status": "done"}}
        )

    # --- handoffs: conversations the agent passed to a person ------------------------------------------------------
    def open_handoff(self, conversation_id: str, customer_id: str, reason: str) -> None:
        self.handoffs.insert_one(
            {
                "conversation_id": conversation_id,
                "customer_id": customer_id,
                "reason": reason,
                "status": "pending",
                "requested_at": _now(),
            }
        )

    def pending_handoffs(self) -> list[dict[str, Any]]:
        return list(self.handoffs.find(_waiting("answering")).sort("requested_at", 1))

    def pending_handoff(self, conversation_id: str) -> dict[str, Any] | None:
        return self.handoffs.find_one({"conversation_id": conversation_id} | _waiting("answering"))

    def claim_handoff(self, conversation_id: str) -> dict[str, Any] | None:
        """Atomic like claim_approval: two colleagues answering at once, only one reply goes out."""
        return self.handoffs.find_one_and_update(
            {"conversation_id": conversation_id} | _waiting("answering"),
            {"$set": {"status": "answering", "claimed_at": _now()}},
            return_document=ReturnDocument.AFTER,
        )

    def release_handoff(self, claim: dict[str, Any]) -> None:
        """The reply could not be saved: the customer is still waiting, so the conversation goes back in the queue."""
        self.handoffs.update_one(
            {"_id": claim["_id"], "claimed_at": claim["claimed_at"]}, {"$set": {"status": "pending"}}
        )

    def finish_handoff(self, claim: dict[str, Any], admin: str) -> None:
        self.handoffs.update_one(
            {"_id": claim["_id"], "claimed_at": claim["claimed_at"]},
            {"$set": {"status": "answered", "answered_by": admin, "answered_at": _now()}},
        )

    # --- erasure --------------------------------------------------------------------------------------------------
    def conversation_ids(self, customer_id: str) -> list[str]:
        return [c["_id"] for c in self.conversations.find({"customer_id": customer_id}, {"_id": 1})]

    def delete_customer(self, customer_id: str) -> None:
        self.approvals.delete_many({"customer_id": customer_id})
        self.handoffs.delete_many({"customer_id": customer_id})
        self.conversations.delete_many({"customer_id": customer_id})
