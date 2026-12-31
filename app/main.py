"""HTTP API. Each browser gets its own copy of the demo database, so testers don't clash."""
import threading
from collections import defaultdict
from contextlib import asynccontextmanager, closing
from typing import Annotated

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import config, db, executor, retrieval
from .agent import run_turn

MAX_WORKSPACES = 300
locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
Token = Annotated[str, Field(pattern=r"^[a-z0-9]{8,40}$")]  # safe to use in a file name


@asynccontextmanager
async def lifespan(_: FastAPI):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    for path in config.DATA_DIR.glob("*.db"):
        with closing(db.connect(path)) as conn:
            executor.recover(conn)
    yield


app = FastAPI(title="OpsLedger", lifespan=lifespan)


def open_db(workspace: str, reset: bool = False):
    path = config.DATA_DIR / f"{workspace}.db"
    with locks["seed:" + workspace]:
        if reset:
            path.unlink(missing_ok=True)
        if not path.exists():
            files = sorted(config.DATA_DIR.glob("*.db"), key=lambda p: p.stat().st_mtime)
            for old in files[: max(0, len(files) - MAX_WORKSPACES + 1)]:
                old.unlink(missing_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.unlink(missing_ok=True)
            with closing(db.connect(tmp)) as conn:
                db.seed(conn)
            tmp.rename(path)
    return closing(db.connect(path))


class Base(BaseModel):
    workspace: Token


class ChatIn(Base):
    chat_id: Token
    message: str = Field(min_length=1, max_length=1000)


class ApproveIn(Base):
    action_id: str
    idempotency_key: str


class ChaosIn(Base):
    on: bool


@app.get("/")
def index():
    return FileResponse(config.ROOT / "static" / "index.html")


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/policies")
def policies():
    return {s.cite: {"title": s.title, "text": s.text} for s in retrieval.SECTIONS.values()}


@app.post("/api/chat")
def chat(body: ChatIn):
    with locks[body.workspace], open_db(body.workspace) as conn:
        return run_turn(conn, body.chat_id, body.message.strip() or "?")


@app.post("/api/approve")
def approve(body: ApproveIn):
    with open_db(body.workspace) as conn:
        try:
            result = executor.approve(conn, executor.RefundIn(action_id=body.action_id, idempotency_key=body.idempotency_key))
        except KeyError:
            raise HTTPException(404, "Unknown approval")
        if result.status != "already_done":
            conn.execute("INSERT INTO messages(chat_id,role,content) SELECT chat_id,'assistant',? FROM actions WHERE id=?",
                         (result.message, body.action_id))
        return result


@app.post("/api/reject")
def reject(body: ApproveIn):
    with open_db(body.workspace) as conn:
        return {"rejected": executor.reject(conn, body.action_id)}


@app.post("/api/chaos")
def chaos(body: ChaosIn):
    with open_db(body.workspace) as conn:
        conn.execute("UPDATE settings SET value=? WHERE key='chaos'", ("on" if body.on else "off",))
    return {"on": body.on}


@app.post("/api/reset")
def reset(body: Base):
    with locks[body.workspace], open_db(body.workspace, reset=True):
        return {"ok": True}


@app.get("/api/state")
def state(workspace: Token):
    with open_db(workspace) as conn:
        rows = lambda sql: [dict(r) for r in conn.execute(sql)]
        return {
            "today": config.TODAY.isoformat(),
            "chaos": conn.execute("SELECT value FROM settings WHERE key='chaos'").fetchone()["value"] == "on",
            "orders": rows("SELECT o.id, a.name, a.tier, a.region, o.item, o.price, o.status, s.status AS shipment, "
                           "o.delivered_on, o.customer_notes FROM orders o JOIN accounts a ON a.id=o.account_id "
                           "JOIN shipments s ON s.order_id=o.id ORDER BY o.id"),
            "refunds": rows("SELECT id, order_id, amount, status, idempotency_key, created_on FROM refunds ORDER BY id DESC"),
            "escalations": rows("SELECT id, order_id, reason FROM escalations ORDER BY id DESC"),
            "audit": rows("SELECT id, order_id, event FROM audit ORDER BY id DESC LIMIT 40"),
        }
