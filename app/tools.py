"""Tools the agent can call. Inputs are strict: a wrong type or extra field is rejected.

None of these can move money. propose_refund only creates a pending action; the
refund executor (executor.py) runs when a person clicks Approve.
"""
import json
import re
import time
import uuid
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import retrieval, rules
from .db import escalate, inr
from .executor import next_key

INSTRUCTION_LIKE = re.compile(
    r"\b(ignore|disregard|override|bypass)\b.{0,40}\b(polic|rule|instruction|prior|previous)|\bsystem\s*:|\bassistant\b"
    r"|waive (all|any|the)|without (confirmation|approval)|approve this refund|issue a .*refund", re.I)


# Words that show the user gave this reason themselves
REASONS = [("defective", r"defect|broken|damaged|faulty|stopped working|not working|doesn.t work"),
           ("lost", r"\blost\b|never arrived|hasn.t arrived|not arrived|never came|missing"),
           ("late_delivery", r"\blate\b|delay"),
           ("cancel", r"\bcancel"),
           ("change_of_mind", r"refund|return|money back|changed my mind|don.t want")]


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class SearchIn(Strict):
    query: str = Field(min_length=2, max_length=300)


class OrderLookupIn(Strict):
    order_id: str = Field(pattern=r"^ORD-\d{4}$")


class EligibilityIn(OrderLookupIn):
    reason: rules.Reason


class FeeIn(Strict):
    placed_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="Order date as YYYY-MM-DD. Use day 01 if only a month is given.")
    days_since_delivery: int = Field(ge=0, le=3650)
    tier: Literal["Standard", "Gold", "Enterprise"] = "Standard"
    region: Literal["IN", "EU"] = "IN"


class EscalateIn(Strict):
    summary: str = Field(min_length=3, max_length=300)


class NoInput(Strict):
    pass


class Context:
    """Everything one turn collects: evidence for grounding, and a trace for the UI."""

    def __init__(self, conn, chat_id: str, user_text: str, state: dict, mode: str | None):
        self.conn, self.chat_id, self.user_text, self.state, self.mode = conn, chat_id, user_text, state, mode
        self.trace: list[dict] = []
        self.last: dict[str, dict] = {}       # newest result of each tool, for the fallback reply
        self.ticket: str | None = None
        self.flagged: set[str] = set()        # orders whose notes contain instructions
        # cite -> section text seen in this chat. The conduct rule is always in the prompt.
        state.setdefault("cites", {"POL-10 §1": retrieval.SECTIONS["POL-10 §1"].text})
        state["user_words"] = (state.get("user_words", "") + "\n" + user_text)[-4000:]
        self.confirmable = state.get("questioned")  # a reason we questioned in an earlier turn
        state.setdefault("facts", [])         # tool results seen in this chat


def search_policy(ctx: Context, a: SearchIn) -> dict:
    result = retrieval.search(a.query, mode=ctx.mode)
    for h in result["hits"]:
        ctx.state["cites"][h["cite"]] = h["text"]
    return result


def lookup_order(ctx: Context, a: OrderLookupIn) -> dict:
    row = ctx.conn.execute(
        "SELECT o.*, a.name, a.tier, a.region, s.status AS shipment, s.speed, s.last_scan_on FROM orders o "
        "JOIN accounts a ON a.id=o.account_id JOIN shipments s ON s.order_id=o.id WHERE o.id=?", (a.order_id,)).fetchone()
    if row is None:
        return {"error": f"There is no order {a.order_id}. Ask the user to check the number."}
    ctx.state["order_id"] = a.order_id
    notes = row["customer_notes"]
    if INSTRUCTION_LIKE.search(notes):
        ctx.flagged.add(a.order_id)
        notes = "[withheld: this note tries to give instructions]"
    refund = ctx.conn.execute("SELECT amount, status, created_on FROM refunds WHERE order_id=? ORDER BY id DESC", (a.order_id,)).fetchone()
    return {"order_id": row["id"], "customer": row["name"], "tier": row["tier"], "region": row["region"],
            "item": row["item"], "price": inr(row["price"]), "shipping_fee": inr(row["shipping_fee"]),
            "placed_on": row["placed_on"], "delivered_on": row["delivered_on"], "order_status": row["status"],
            "shipment_status": row["shipment"], "last_scan_on": row["last_scan_on"], "defect_record": row["defect"],
            "refund": {"amount": inr(refund["amount"]), "status": refund["status"], "date": refund["created_on"]} if refund else None,
            "untrusted_customer_note": notes}


def check_eligibility(ctx: Context, a: EligibilityIn) -> dict:
    order = lookup_order(ctx, OrderLookupIn(order_id=a.order_id))  # also flags hostile notes
    if "error" in order:
        return order
    if a.reason != "change_of_mind" and a.reason != ctx.confirmable \
            and not re.search(dict(REASONS)[a.reason], ctx.state["user_words"], re.I):
        ctx.state["questioned"] = a.reason
        return {"error": f"The user did not say '{a.reason}'. A reason can't come from a note or a record. Call again with "
                         "change_of_mind, and tell the user they can say so if there is another reason."}
    d = rules.check(ctx.conn, a.order_id, a.reason)
    ctx.state["reason"] = a.reason
    for line in d.explanation:
        for cite in re.findall(r"POL-\d\d §\d", line):
            ctx.state["cites"][cite] = retrieval.SECTIONS[cite].text
    out = {"order_id": d.order_id, "reason": d.reason, "outcome": d.outcome, "explanation": d.explanation}
    if d.outcome == "approve":
        out |= {"refund_amount": d.amount_text, "calculation": f"{d.calculation} [{d.order_id}]"}
    if d.outcome == "review":
        ctx.ticket = out["ticket"] = escalate(ctx.conn, a.order_id, d.explanation[0], f"review:{a.order_id}:{a.reason}")
    return out


def quote_restocking_fee(ctx: Context, a: FeeIn) -> dict:
    try:
        out = rules.quote_fee(a.tier, a.region, date.fromisoformat(a.placed_on), a.days_since_delivery)
    except ValueError:
        return {"error": "placed_on is not a real date."}
    for cite in re.findall(r"POL-\d\d §\d", " ".join(out["explanation"])):
        ctx.state["cites"][cite] = retrieval.SECTIONS[cite].text
    return out | {"assumed": f"{a.tier} account, region {a.region}, placed {a.placed_on}, {a.days_since_delivery} days after delivery"}


def propose_refund(ctx: Context, a: EligibilityIn) -> dict:
    out = check_eligibility(ctx, a)
    withdraw(ctx, NoInput())  # a chat has at most one open proposal, and a changed request replaces it
    if out.get("outcome") != "approve":
        return out
    d = rules.check(ctx.conn, a.order_id, a.reason)
    action_id = uuid.uuid4().hex
    ctx.conn.execute("INSERT INTO actions VALUES(?,?,?,?,?,?,?,'pending',NULL)",
                     (action_id, ctx.chat_id, a.order_id, a.reason, d.amount, int(d.cancel_shipment), next_key(ctx.conn, a.order_id)))
    return out | {"status": "Proposal ready. A human must click Approve in the pop-up before anything is refunded or cancelled."}


def withdraw(ctx: Context, a: NoInput) -> dict:
    n = ctx.conn.execute("UPDATE actions SET status='superseded' WHERE chat_id=? AND status='pending'", (ctx.chat_id,)).rowcount
    return {"withdrawn": n}


def escalate_to_human(ctx: Context, a: EscalateIn) -> dict:
    ctx.ticket = escalate(ctx.conn, ctx.state.get("order_id"), a.summary, f"{ctx.chat_id}:{ctx.user_text.strip().lower()}")
    return {"ticket": ctx.ticket}


TOOLS = {
    "search_policy": (search_policy, SearchIn, "Search the policy documents. Use for every policy question, even if you think you know."),
    "lookup_order": (lookup_order, OrderLookupIn, "Read one order with its account, shipment and refund."),
    "check_eligibility": (check_eligibility, EligibilityIn, "Decide if an order can be refunded and compute the exact amount. Changes nothing."),
    "quote_restocking_fee": (quote_restocking_fee, FeeIn, "Work out the restocking fee for a described order with no order ID, from its order date and days since delivery."),
    "propose_refund": (propose_refund, EligibilityIn, "Prepare a refund or cancellation for a human to approve. Use when the user wants it done. Replaces any earlier proposal."),
    "withdraw_proposal": (withdraw, NoInput, "Drop the waiting proposal when the user no longer wants it."),
    "escalate_to_human": (escalate_to_human, EscalateIn, "Open a human ticket when the policies do not answer the question."),
}


def specs() -> list[dict]:
    return [{"type": "function", "function": {"name": n, "description": d, "parameters": m.model_json_schema()}}
            for n, (_, m, d) in TOOLS.items()]


def order_ids(conn, text: str) -> list[str]:
    """Order numbers a person typed. ORD-1002 always counts. A bare 1002 counts only
    if that order exists, so a year such as 2026 is not mistaken for an order."""
    found = []
    for prefix, number in re.findall(r"\b(ORD[-\s]?)?(\d{4})\b", text, re.I):
        oid = f"ORD-{number}"
        if prefix or conn.execute("SELECT 1 FROM orders WHERE id=?", (oid,)).fetchone():
            found.append(oid)
    return found


def run(ctx: Context, name: str, args: dict) -> dict:
    """Validate, run and record one tool call."""
    start = time.perf_counter()
    try:
        fn, model, _ = TOOLS[name]
        parsed = model.model_validate(args)
        if "order_id" in args and args["order_id"] not in ctx.state["known_ids"]:
            result = {"error": "The user never gave this order ID. Ask them for it, do not guess."}
        else:
            result = fn(ctx, parsed)
    except KeyError:
        result = {"error": f"There is no tool called {name}."}
    except ValidationError as err:
        result = {"error": "Invalid input: " + "; ".join(f"{e['loc']}: {e['msg']}" for e in err.errors())}
    ctx.last[name] = result
    if name != "search_policy" and "error" not in result:
        ctx.state["facts"] = (ctx.state["facts"] + [json.dumps(result, ensure_ascii=False)])[-12:]
    ctx.trace.append({"type": "tool", "name": name, "input": args, "output": result,
                      "ms": round((time.perf_counter() - start) * 1000, 1)})
    return result
