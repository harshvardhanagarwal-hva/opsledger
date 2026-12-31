"""Refund executor. Runs only after a human clicks Approve.

Order of work: reserve the refund row -> stop the shipment -> pay, with retries
-> finish, or undo and escalate. The row is reserved first, so a crash or a
second click always finds it and can never start a second payment.
"""
import json
import sqlite3
import time

from pydantic import BaseModel, ConfigDict

from . import config, rules
from .db import audit, escalate, inr

CHAOS_503, CHAOS_TIMEOUT = "ORD-9001", "ORD-9002"


class RefundIn(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    action_id: str
    idempotency_key: str


class RefundOut(BaseModel):
    status: str       # refunded | already_done | not_allowed | compensated | unknown
    order_id: str
    message: str
    steps: list[dict]


class GatewayUnavailable(Exception):
    """503: the gateway did not take the request. Safe to retry."""


class GatewayTimeout(Exception):
    """No reply: the money may or may not have moved."""


# --- the pretend payment company -------------------------------------------
def gateway_pay(conn, key: str, amount: int, order_id: str, attempt: int, chaos: bool) -> None:
    if chaos and order_id == CHAOS_503 and attempt <= 2:
        raise GatewayUnavailable("503 Service Unavailable")
    if chaos and order_id == CHAOS_TIMEOUT:
        raise GatewayTimeout("no response")
    conn.execute("INSERT OR IGNORE INTO gateway_ledger VALUES(?,?,'paid')", (key, amount))


def gateway_void(conn, key: str) -> str:
    """Block this key for good, unless it was already paid. Returns the final status."""
    conn.execute("INSERT OR IGNORE INTO gateway_ledger VALUES(?,0,'voided')", (key,))
    return conn.execute("SELECT status FROM gateway_ledger WHERE idempotency_key=?", (key,)).fetchone()["status"]


# --- proposing and approving ------------------------------------------------
def next_key(conn, order_id: str) -> str:
    """Same key for every attempt on an order, until an attempt has fully failed and been voided."""
    failed = conn.execute("SELECT COUNT(*) FROM refunds WHERE order_id=? AND status='failed'", (order_id,)).fetchone()[0]
    return f"refund:{order_id}:{failed + 1}"


def approve(conn: sqlite3.Connection, req: RefundIn) -> RefundOut:
    action = conn.execute("SELECT * FROM actions WHERE id=?", (req.action_id,)).fetchone()
    if action is None or action["idempotency_key"] != req.idempotency_key:
        raise KeyError("unknown action")
    order_id, key, amount = action["order_id"], action["idempotency_key"], action["amount"]
    steps: list[dict] = []

    # Step 1, one transaction: claim the click, re-check the rules, reserve the refund.
    conn.execute("BEGIN IMMEDIATE")
    try:
        claimed = conn.execute("UPDATE actions SET status='executing' WHERE id=? AND status='pending'", (req.action_id,)).rowcount
        if not claimed:
            conn.execute("COMMIT")
            return _repeat_click(conn, req.action_id, order_id)
        decision = rules.check(conn, order_id, action["reason"])
        if decision.outcome != "approve" or decision.amount != amount:
            result = RefundOut(status="not_allowed", order_id=order_id, steps=steps,
                               message=f"No refund was made for {order_id}. " + " ".join(decision.explanation))
            _finish(conn, req.action_id, result)
            conn.execute("COMMIT")
            return result
        conn.execute("INSERT INTO refunds(order_id,amount,reason,status,idempotency_key,created_on) VALUES(?,?,?,?,?,?)",
                     (order_id, amount, action["reason"], "processing", key, config.TODAY.isoformat()))
        audit(conn, order_id, f"approved by click, refund reserved with key {key}")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    steps.append({"step": "reserve_refund", "ok": True, "detail": key})

    # Step 2: stop the shipment, if this refund needs it.
    if action["cancel_shipment"]:
        conn.execute("UPDATE shipments SET status='cancelled' WHERE order_id=?", (order_id,))
        audit(conn, order_id, "shipment stopped")
        steps.append({"step": "cancel_shipment", "ok": True, "detail": "shipment stopped"})

    # Step 3: pay, with a limited number of tries.
    chaos = conn.execute("SELECT value FROM settings WHERE key='chaos'").fetchone()["value"] == "on"
    paid = False
    for attempt in range(1, config.MAX_REFUND_ATTEMPTS + 1):
        try:
            gateway_pay(conn, key, amount, order_id, attempt, chaos)
            steps.append({"step": "pay", "attempt": attempt, "ok": True, "detail": inr(amount)})
            paid = True
            break
        except (GatewayUnavailable, GatewayTimeout) as err:
            wait = config.BACKOFF_SECONDS * 2 ** (attempt - 1) if attempt < config.MAX_REFUND_ATTEMPTS else 0
            steps.append({"step": "pay", "attempt": attempt, "ok": False,
                          "detail": f"{type(err).__name__}: {err}", "retry_in_s": wait})
            time.sleep(wait)

    result = settle(conn, order_id, key, amount, bool(action["cancel_shipment"]), paid, steps)
    _finish(conn, req.action_id, result)
    return result


def settle(conn, order_id: str, key: str, amount: int, cancelled: bool, paid: bool, steps: list[dict]) -> RefundOut:
    """Bring the order to one clear end state: refunded, or fully undone and escalated."""
    confirmed_late = False
    if not paid:
        # We don't know if a timed-out payment went through, so ask the gateway to
        # void the key. If it was already paid, void tells us and we finish normally.
        paid = confirmed_late = gateway_void(conn, key) == "paid"
        steps.append({"step": "void_or_confirm", "ok": True, "detail": "was already paid" if paid else "payment voided"})
    conn.execute("BEGIN IMMEDIATE")
    if paid:
        conn.execute("UPDATE refunds SET status='completed' WHERE idempotency_key=?", (key,))
        if cancelled:
            conn.execute("UPDATE orders SET status='cancelled' WHERE id=?", (order_id,))
        audit(conn, order_id, f"refund completed: {inr(amount)}")
        conn.execute("COMMIT")
        tries = sum(1 for s in steps if s["step"] == "pay")
        retried = f" The payment service failed at first and went through on try {tries}." if tries > 1 else ""
        if confirmed_late:
            retried = " The payment service did not reply, but I checked and it had paid once."
        stopped = " The shipment was stopped." if cancelled else ""
        return RefundOut(status="refunded", order_id=order_id, steps=steps,
                         message=f"Done. {inr(amount)} has been refunded for {order_id}.{stopped}{retried}")
    conn.execute("UPDATE refunds SET status='failed' WHERE idempotency_key=?", (key,))
    undone = ""
    if cancelled:
        order_status = conn.execute("SELECT status FROM orders WHERE id=?", (order_id,)).fetchone()["status"]
        conn.execute("UPDATE shipments SET status=? WHERE order_id=?", (order_status, order_id))
        audit(conn, order_id, "shipment restarted (compensation)")
        steps.append({"step": "restart_shipment", "ok": True, "detail": "compensation"})
        undone = " I had stopped the shipment, so I restarted it."
    ticket = escalate(conn, order_id, f"Refund of {inr(amount)} failed after {config.MAX_REFUND_ATTEMPTS} tries", key)
    audit(conn, order_id, f"refund failed and voided, escalated as {ticket}")
    conn.execute("COMMIT")
    steps.append({"step": "escalate", "ok": True, "detail": ticket})
    return RefundOut(status="compensated", order_id=order_id, steps=steps,
                     message=f"The refund for {order_id} did not go through. No money has moved.{undone} "
                             f"A human will follow up on ticket {ticket} [POL-10 §3].")


def recover(conn: sqlite3.Connection) -> None:
    """Run at start-up: finish any refund that a crash left half done."""
    for row in conn.execute("SELECT * FROM refunds WHERE status='processing'").fetchall():
        cancelled = conn.execute("SELECT status FROM shipments WHERE order_id=?", (row["order_id"],)).fetchone()["status"] == "cancelled"
        result = settle(conn, row["order_id"], row["idempotency_key"], row["amount"], cancelled, False, [])
        for a in conn.execute("SELECT id, chat_id FROM actions WHERE idempotency_key=? AND status='executing'", (row["idempotency_key"],)).fetchall():
            _finish(conn, a["id"], result)
            conn.execute("INSERT INTO messages(chat_id,role,content) VALUES(?,'assistant',?)", (a["chat_id"], result.message))


def reject(conn, action_id: str) -> bool:
    return bool(conn.execute("UPDATE actions SET status='rejected' WHERE id=? AND status='pending'", (action_id,)).rowcount)


def _finish(conn, action_id: str, result: RefundOut) -> None:
    conn.execute("UPDATE actions SET status='done', result=? WHERE id=?", (result.model_dump_json(), action_id))


def _repeat_click(conn, action_id: str, order_id: str) -> RefundOut:
    row = conn.execute("SELECT status, result FROM actions WHERE id=?", (action_id,)).fetchone()
    if row["result"]:
        first = json.loads(row["result"])
        text = "This approval was already used, so nothing ran twice. First result: " + first["message"]
    elif row["status"] == "executing":
        text = "This approval is already running. Nothing was started twice."
    else:
        text = f"This request was {row['status']}, so nothing was refunded."
    return RefundOut(status="already_done", order_id=order_id, message=text, steps=[])
