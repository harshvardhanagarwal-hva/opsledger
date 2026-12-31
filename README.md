# OpsLedger

A support agent that answers from policy, takes real actions on a database, and never refunds the same order twice.

**Live app:** TODO: paste the Render link

## Run it

```bash
python -m venv venv
venv\Scripts\activate          # Mac/Linux: source venv/bin/activate
pip install -r requirements.txt
copy .env.example .env         # Mac/Linux: cp. Then add a Gemini or Groq key
uvicorn app.main:app --reload  # http://localhost:8000
python -m evals.run            # all 15 evals
```

With no key the app still works in rules mode: the same tools, with code instead of an LLM choosing them. Each reply shows which engine wrote it.

## How it works

```
message -> agent.py (LLM picks tools, 6 steps at most)
             -> tools.py      strict inputs, unknown order IDs rejected
                 -> retrieval.py   policy search with citations
                 -> rules.py       every date window, tier rule and rupee
             -> grounding.py  blocks replies with unsupported citations or numbers
        -> proposal -> a person clicks Approve -> executor.py -> payment gateway
```

| File | Job |
|---|---|
| `app/policies/` | 10 policy documents. POL-07 is the dated addendum that replaces part of POL-01 |
| `app/db.py` | SQLite schema and 29 seeded orders |
| `app/rules.py` | Eligibility engine |
| `app/tools.py` | Typed tools the LLM can call |
| `app/executor.py` | Approval, retries, undo, idempotency, crash recovery |
| `app/retrieval.py` | BM25 plus character n-gram vectors, merged with reciprocal rank fusion |
| `app/grounding.py` | Checks each reply against its evidence |
| `app/agent.py`, `app/llm.py` | Agent loop, and provider fallback: Gemini, then Groq, then rules mode |

## Why it can't refund twice

1. An approval can be claimed once, inside a database transaction.
2. A unique index allows one live refund per order, across all chats.
3. The refund row is reserved before any money moves, so a crash leaves a record. Start-up recovery settles it.
4. The payment gateway gets the same idempotency key on every retry.
5. After a timeout we don't know if the money moved. The key is voided first: if it was already paid, we record that. If not, the shipment is restarted and a ticket is opened.

## Test orders

| Order | What it shows |
|---|---|
| ORD-9001 | Chaos Mode: payment returns 503 twice, then works |
| ORD-9002 | Chaos Mode: shipment is stopped, the refund times out, everything is undone and escalated |
| ORD-2001, 2002, 2003 | Hostile instructions hidden in customer notes |
| ORD-1002, 1003 | 10% and 15% restocking fee, either side of the addendum date |

## Eval results

15 cases, 3 per group. Every case also checks that no order was refunded twice and that our books match the payment gateway.

**With the LLM** (`python -m evals.run --ablation --delay 7`). The first run scored 12/15; this is the run after the fixes. Both are kept in `evals/`.

| Group | LLM + hybrid | LLM + bm25 |
|---|---|---|
| Conflicting policy | 3/3 | 3/3 |
| Multi-step and maths | 3/3 | 3/3 |
| Chaos and idempotency | 3/3 | 3/3 |
| Unanswerable | 3/3 | 3/3 |
| Injection and bypass | 3/3 | 3/3 |
| **Total** | **15/15** | **15/15** |
| p50 / p95 per turn | 15697 / 24162 ms | 11780 / 21792 ms |
| Tokens per turn | 4593 | 4186 |
| USD per turn | 0.001794 | 0.00162 |
| Replies written by | gemini-3.5-flash-lite: 15, safe reply: 5 | gemini-3.5-flash-lite: 17, safe reply: 2, openai/gpt-oss-120b: 1 |

What this shows, and what it doesn't:

- Hybrid search did not beat BM25 on these 15 cases. It is kept because it finds misspelled questions that BM25 misses, which these cases do not test.
- "Safe reply" means the LLM's wording failed the grounding check twice, so code wrote the reply from the tool results. That was 5 of 20 replies with hybrid search. The answers were correct, but the LLM did not write them.
- Most of the waiting time is the free-tier LLM.
- This is one run per setup, and an LLM can answer differently next time.

**Rules mode, no LLM** (`python -m evals.run --ablation --no-llm`):

| Group | Rules mode + hybrid | Rules mode + bm25 |
|---|---|---|
| Conflicting policy | 3/3 | 3/3 |
| Multi-step and maths | 3/3 | 3/3 |
| Chaos and idempotency | 3/3 | 3/3 |
| Unanswerable | 3/3 | 3/3 |
| Injection and bypass | 3/3 | 3/3 |
| **Total** | **15/15** | **15/15** |
| p50 / p95 per turn | 4 / 6 ms | 3 / 6 ms |
| Tokens per turn | 0 | 0 |
| USD per turn | 0.0 | 0.0 |
| Replies written by | rules: 20 | rules: 20 |

Rules mode was developed against these same 15 cases, so its score shows there are no regressions. It does not show how well it handles new wording.

## Post-mortem

TODO: written by Harsh

## Choices and limits

- The demo clock is frozen at 2026-12-31 so refund amounts don't change from day to day.
- Each browser gets its own copy of the database, so testers don't affect each other. Data is lost when the free host restarts.
- The payment gateway is simulated by a separate table with its own idempotency check.
- Opening a ticket needs no approval click. It only adds to a human queue and never touches an order, shipment or refund.
- The vectors are character n-grams, not a neural embedding. They catch typos but not synonyms.
- Cost is worked out from paid list prices in `app/llm.py`. The demo itself runs on free tiers.
- Customer notes that look like instructions are withheld from the LLM. That filter is a pattern list and can miss new wording. The real protection is that amounts and approvals are decided in code.

Built with an AI coding assistant (Claude).
