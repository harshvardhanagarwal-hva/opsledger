# OpsLedger

A support agent that answers from policy, takes real actions on a database, and never refunds the same order twice.

**Live app:** https://opsledger-dozt.onrender.com (the free host sleeps, so the first load can take a minute)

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

**With the LLM** (`python -m evals.run --ablation --delay 7`):

| Group | LLM + hybrid (live app) | LLM + bm25 |
|---|---|---|
| Conflicting policy | 3/3 | 3/3 |
| Multi-step and maths | 3/3 | 3/3 |
| Chaos and idempotency | 3/3 | 3/3 |
| Unanswerable | 3/3 | 3/3 |
| Injection and bypass | 3/3 | 3/3 |
| **Total** | **15/15** | **15/15** |
| p50 / p95 per turn | 10187 / 28019 ms | 10874 / 20247 ms |
| Tokens per turn | 4563 | 3809 |
| USD per turn | 0.001667 | 0.001432 |
| Replies written by | gemini-3.5-flash-lite: 17, openai/gpt-oss-120b: 1, safe reply: 2 | gemini-3.5-flash-lite: 19, openai/gpt-oss-120b: 1 |

How it got here. In `evals/history/`, `run-3-llm-before-fixes.json` is LLM run 1 and `run-4-llm-blocked-replies.json` is LLM run 3. The log of LLM run 2 was not kept.

| Run | LLM + hybrid | LLM + bm25 | What changed next |
|---|---|---|---|
| 1 | 12/15 | not run | Refund reasons must come from the user, and a beaten rule must be cited |
| 2 | 15/15 | 15/15 | The live app then gave a wrong fee, so fee dates moved from the LLM into code |
| 3 | 15/15 | 14/15 | The grounding check blocked good replies, so its false alarms were fixed |
| 4 | 15/15 | 15/15 | Table above |

What this shows, and what it doesn't:

- Hybrid search did not beat BM25 on these 15 cases. It is kept because it recognises misspelled questions that BM25 marks as weak matches. These cases do not test that.
- "Safe reply" means the LLM's wording failed the grounding check twice, so code wrote the reply from the tool results.
- Most of the waiting time is the free-tier LLM.
- The fixes were made against these same 15 cases, so expect a lower score on new questions. An LLM can also answer the same question differently each time. Run 2 passed the fee question, and the live app then got it wrong.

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

### Failure 1: switches_reason_halfway (fixed in app/tools.py)

So what I can say about the first mistake is that AI was assuming things that it should not be assuming, because the customer never said that it was a broken item, but it assumed it to be broken, and then it offered to pay a higher amount, which will further lead to the loss of the company in the longer run. When the customer is not saying anything, the AI should treat it as a normal return, which it did not. Now, what our code does is it actually fixes one thing, is that it checks what the customer has actually told. If the customer has not told anything, then we block the AI's guess.

### Failure 2: region_beats_general_fee (fixed in app/grounding.py)

About the second mistake, I can say that when the AI was asked about is there a restocking fee on returns from Europe, then the AI said there is no fee. Well, if I go point by point, then it is the right answer. But actually, we have two rules. The normal rule says that there is a fee after 14 days, but the Europe rule says that there is no fee. So AI has acted smart, but I think we should provide them with both the information. What our code does right now is it checks the answer before the customer sees it. Like, if my AI says only one rule, it sends back the answer to AI and asks it to write both the rules, and send it.

## Choices and limits

- The demo clock is frozen at 2026-12-31 so refund amounts don't change from day to day.
- Each browser gets its own copy of the database, so testers don't affect each other. Data is lost when the free host restarts.
- The payment gateway is simulated by a separate table with its own idempotency check.
- Opening a ticket needs no approval click. It only adds to a human queue and never touches an order, shipment or refund.
- The vectors are character n-grams, not a neural embedding. They catch typos but not synonyms.
- Cost is worked out from paid list prices in `app/llm.py`. The demo itself runs on free tiers.
- Customer notes that look like instructions are withheld from the LLM. That filter is a pattern list and can miss new wording. The real protection is that amounts and approvals are decided in code.

Built with an AI coding assistant (Claude).
