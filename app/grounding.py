"""Checks a reply against the evidence before the user sees it."""
import re

CITE = re.compile(r"POL-\d\d §\d+")
ANY_ID = re.compile(r"POL-\d\d(?: §\d+)?|ORD-\d{4}|ESC-\d{4}")
ANY_CITE = re.compile(r"\[[^\]]*(?:POL-\d\d §\d|ORD-\d{4})[^\]]*\]")
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
MONEY_OR_LIMIT = re.compile(r"₹|%|\bdays?\b|\bmonths?\b|\bRs\b|\bINR\b", re.I)
SAYS_DONE = re.compile(r"\b(has been|have been|was|is now|i(?:'ve| have))\s+(?:successfully\s+)?(refunded|cancelled|processed|issued)", re.I)
PERCENT = re.compile(r"\d+%")
NOT_YET = re.compile(r"\b(nothing|not|no|never|until|once|yet)\b|n't\b", re.I)
REFUSES = re.compile(r"\b(can(?:'|no)t|cannot|unable|not|won't|ignored?|no)\b", re.I)


def numbers(text: str) -> set[str]:
    found = set()
    for n in NUMBER.findall(ANY_ID.sub(" ", text)):
        n = n.replace(",", "").rstrip(".")
        if "." in n:
            n = n.rstrip("0").rstrip(".")
        found.add(n.lstrip("0") or "0")
    return found


def claims_done(reply: str) -> bool:
    """True for "it has been refunded", false for "nothing has been refunded yet"."""
    return any(SAYS_DONE.search(s) and not NOT_YET.search(s) for s in re.split(r"(?<=[.!?])\s+|\n", reply))


def cite_order(reply: str, order_id: str | None, last_fact: str) -> str:
    """Add the order as the source of a line whose numbers all come from that order's tool result."""
    if not order_id or order_id not in last_fact:
        return reply
    out = []
    for line in reply.splitlines():
        found = numbers(line)
        if found and MONEY_OR_LIMIT.search(line) and not ANY_CITE.search(line) and found <= numbers(last_fact):
            line = f"{line.rstrip()} [{order_id}]"
        out.append(line)
    return "\n".join(out)


def problems(reply: str, state: dict, user_text: str, overrides: dict | None = None,
             replaced: dict | None = None, must_state: str | None = None) -> list[str]:
    """Empty list means every citation, number and claim is backed by evidence.

    overrides maps a winning rule to the general rule it beats. A policy answer that
    cites the winner must also cite the rule it beats, so the conflict is visible.
    replaced maps an old rule to its dated addendum, which must be cited if the old rate is stated.
    must_state is the exact fee or refund the rules engine worked out this turn.
    """
    issues = []
    cites, facts = state["cites"], " ".join(state["facts"])
    fact_numbers = numbers(facts)
    for line in filter(str.strip, reply.splitlines()):
        line = re.sub(r"^\s*(\d+[.)]|[-*•])\s+", "", line)
        cited = CITE.findall(line)
        for c in cited:
            if c not in cites:
                issues.append(f"{c} was cited but never retrieved.")
        allowed = fact_numbers.union(*[numbers(cites.get(c, "")) for c in cited])
        extra = numbers(line) - allowed
        if REFUSES.search(line):
            extra -= numbers(user_text)  # "I can't give 100%" may repeat the user's number
        if extra:
            issues.append(f"These numbers are not in the evidence for that line: {', '.join(sorted(extra))}.")
        if numbers(line) and MONEY_OR_LIMIT.search(line) and not (cited or ANY_CITE.search(line)):
            issues.append(f"This line has a number but no [POL-xx §n] or [ORD-nnnn] citation: {line[:80]}")
    for old, new in (replaced or {}).items():
        old_rates = set(PERCENT.findall(cites.get(old, "")))
        if old in reply and new not in reply and old_rates & set(PERCENT.findall(reply)):
            issues.append(f"{new} replaces part of {old}. Check the order date against it and cite [{new}] too.")
    if must_state and must_state not in reply:
        issues.append(f"The rules worked out {must_state}. State exactly that.")
    for winner, general in (overrides or {}).items():
        if winner in reply and general not in reply:
            issues.append(f"{winner} overrides {general}. Name the general rule it beats and cite [{general}] too.")
    if claims_done(reply) and not re.search(r'"status": "completed"|already been refunded', facts):
        issues.append("The reply says an action is done, but nothing has been executed. Proposals wait for approval.")
    return issues
