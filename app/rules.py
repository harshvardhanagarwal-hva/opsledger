"""Eligibility engine. Every date window, tier rule and rupee is decided here.

The LLM never sees this logic and cannot pass an amount into it. It can only
name an order and a reason, and each reason is checked against the database.
"""
import sqlite3
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel

from .config import TODAY
from .db import inr

Reason = Literal["change_of_mind", "defective", "late_delivery", "lost", "cancel"]
WINDOW_DAYS = {"Standard": (30, "POL-01 §1"), "Gold": (45, "POL-06 §2"), "Enterprise": (60, "POL-06 §3")}
FEE_FREE_DAYS = 14
ADDENDUM_START = date(2026, 10, 1)
MANAGER_LIMIT = 50_000_00  # paise
SLA_DAYS = {"standard": 7, "express": 2}


class Decision(BaseModel):
    order_id: str
    reason: Reason
    outcome: Literal["approve", "deny", "review"]
    amount: int = 0                 # paise
    amount_text: str = "₹0"
    fee_percent: int = 0
    calculation: str = ""
    cancel_shipment: bool = False
    explanation: list[str]          # each line already carries its citation


def percent_of(paise: int, percent: int) -> int:
    return (paise * percent + 50) // 100  # integer maths, rounds half up


def restocking_fee(tier: str, region: str, placed_on: date, days: int) -> tuple[int, str]:
    """Fee percent for a change-of-mind return, and the reason with its citations."""
    if days <= FEE_FREE_DAYS:
        return 0, "Returns within the first 14 days carry no restocking fee [POL-01 §2]."
    if tier == "Enterprise":
        return 0, "A restocking fee normally applies after 14 days [POL-01 §2], but Enterprise accounts do not pay it [POL-06 §3]."
    if region == "EU":
        return 0, "A restocking fee normally applies after 14 days [POL-01 §2], but EU orders are exempt [POL-05 §1]."
    if placed_on >= ADDENDUM_START:
        return 10, ("The restocking fee applies after 14 days [POL-01 §2]. The order was placed on or after 1 October 2026, "
                    "so the rate is 10%, not 15% [POL-07 §1].")
    return 15, ("The restocking fee of 15% applies after 14 days [POL-01 §2]. The order was placed before 1 October 2026, "
                "so the lower rate does not apply [POL-07 §1].")


def quote_fee(tier: str, region: str, placed_on: date, days: int) -> dict:
    """Answer a "what fee would apply" question that is not about a real order."""
    window, cite = WINDOW_DAYS[tier]
    if days > window:
        return {"returnable": False, "explanation": [f"The return window for {tier} accounts is {window} days, so {days} days is too late [{cite}]."]}
    fee, line = restocking_fee(tier, region, placed_on, days)
    return {"returnable": True, "fee_percent": f"{fee}%", "explanation": [line]}


def check(conn: sqlite3.Connection, order_id: str, reason: Reason) -> Decision:
    o = conn.execute(
        "SELECT o.*, a.tier, a.region, s.speed, s.last_scan_on FROM orders o "
        "JOIN accounts a ON a.id=o.account_id JOIN shipments s ON s.order_id=o.id WHERE o.id=?",
        (order_id,)).fetchone()
    if o is None:
        raise KeyError(order_id)

    def deny(line: str) -> Decision:
        return Decision(order_id=order_id, reason=reason, outcome="deny", explanation=[line])

    def review(line: str) -> Decision:
        return Decision(order_id=order_id, reason=reason, outcome="review", explanation=[line])

    def approve(amount: int, calculation: str, lines: list[str], fee: int = 0, cancel=False) -> Decision:
        if amount > MANAGER_LIMIT:
            return review(f"The refund would be {inr(amount)}, and anything above ₹50,000 needs a manager [POL-03 §3].")
        return Decision(order_id=order_id, reason=reason, outcome="approve", amount=amount,
                        amount_text=inr(amount), fee_percent=fee, calculation=calculation,
                        cancel_shipment=cancel, explanation=lines)

    # 1. Blocks that apply whatever the reason is
    if conn.execute("SELECT 1 FROM refunds WHERE order_id=? AND status<>'failed'", (order_id,)).fetchone():
        return deny("This order has already been refunded, and an order can be refunded only once [POL-01 §6].")
    if o["fraud_flag"]:
        return review("This order is under fraud review, so the risk team has to decide [POL-03 §1].")
    since = (TODAY - timedelta(days=90)).isoformat()
    recent = conn.execute(
        "SELECT COUNT(*) FROM refunds r JOIN orders o ON o.id=r.order_id "
        "WHERE o.account_id=? AND r.status='completed' AND r.created_on>=?", (o["account_id"], since)).fetchone()[0]
    if recent >= 3:
        return review(f"This account has had {recent} refunds in the last 90 days, so it needs a manual review [POL-03 §2].")
    if o["category"] in ("gift_card", "digital"):
        return deny("Gift cards, digital downloads and final-sale items cannot be refunded [POL-01 §4].")

    price, shipping = o["price"], o["shipping_fee"]
    full = price + shipping
    full_text = f"{inr(price)} item + {inr(shipping)} shipping = {inr(full)}"

    # 2. Not delivered yet
    if o["status"] == "processing":
        return approve(full, full_text, ["It has not been dispatched, so it can be cancelled for a full refund including shipping [POL-09 §1]."], cancel=True)
    if o["status"] == "in_transit":
        silent = (TODAY - date.fromisoformat(o["last_scan_on"])).days
        if silent >= 10:
            return approve(full, full_text, [f"The carrier has not scanned it for {silent} days, so it counts as lost and is refunded in full with shipping [POL-02 §3]."])
        if reason == "lost":
            return deny(f"The last carrier scan was {silent} day(s) ago. A shipment counts as lost only after 10 days without a scan [POL-02 §3].")
        return approve(price, f"{inr(price)} item, shipping {inr(shipping)} not refunded = {inr(price)}",
                       ["It is in transit, so the shipment is stopped first and the item price is refunded, without the shipping fee [POL-09 §2]."], cancel=True)
    if o["status"] == "cancelled":
        return deny("This order is already cancelled.")

    # 3. Delivered
    delivered = date.fromisoformat(o["delivered_on"])
    days = (TODAY - delivered).days
    if reason == "lost":
        return review("Our records show this order as delivered, so a human needs to look into the missing parcel [POL-10 §2].")
    if reason == "late_delivery":
        took, promised = (delivered - date.fromisoformat(o["placed_on"])).days, SLA_DAYS[o["speed"]]
        if took <= promised:
            return deny(f"It arrived in {took} days, inside the {promised}-day promise for {o['speed']} shipping [POL-02 §1].")
        if shipping == 0:
            return deny("It was late, but lateness refunds only the shipping fee and this order had free shipping [POL-02 §2].")
        return approve(shipping, f"shipping fee {inr(shipping)}",
                       [f"It took {took} days against a {promised}-day promise [POL-02 §1].",
                        "Late delivery refunds the shipping fee only [POL-02 §2]."])

    window, window_cite = WINDOW_DAYS[o["tier"]]
    if days > window:
        if reason == "defective" and o["defect"] == "verified" and days <= 365:
            return review(f"The {window}-day return window has closed [{window_cite}]. The defect is verified, so it is repaired or replaced under warranty, not refunded [POL-04 §2].")
        return deny(f"It was delivered {days} days ago, and the return window for {o['tier']} accounts is {window} days [{window_cite}].")

    if reason == "defective":
        if o["defect"] != "verified":
            return review("The defect is not verified yet, and an unverified defect has to be reviewed by a human [POL-01 §3].")
        return approve(full, full_text, ["The defect is verified, so there is no restocking fee [POL-01 §3].",
                                         "Shipping is refunded too because the item is defective [POL-01 §5]."])

    # Change of mind, or "cancel" on something already delivered
    lines = [f"It was delivered {days} days ago, inside the {window}-day window for {o['tier']} accounts [{window_cite}]."]
    fee, fee_line = restocking_fee(o["tier"], o["region"], date.fromisoformat(o["placed_on"]), days)
    lines.append(fee_line)
    lines.append("The original shipping fee is not refunded on a change-of-mind return [POL-01 §5].")
    fee_amount = percent_of(price, fee)
    amount = price - fee_amount
    calc = f"{inr(price)} − {fee}% fee ({inr(fee_amount)}) = {inr(amount)}" if fee else f"{inr(price)}, no fee = {inr(amount)}"
    return approve(amount, calc, lines, fee=fee)
