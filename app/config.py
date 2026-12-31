"""Settings. Everything secret comes from the environment."""
import os
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


_load_dotenv()

# The demo clock is frozen so that "days since delivery" and every refund
# amount stay the same whenever the app or the evals are run.
TODAY = date(2026, 12, 31)

DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data"))
RETRIEVAL_MODE = os.getenv("RETRIEVAL_MODE", "hybrid")
MAX_AGENT_STEPS = 6          # hard cap on LLM calls in one turn
MAX_REFUND_ATTEMPTS = 3      # payment gateway tries before we compensate
BACKOFF_SECONDS = float(os.getenv("BACKOFF_SECONDS", "0.4"))  # 0.4s, 0.8s
PRICE_IN = float(os.getenv("PRICE_IN_PER_M") or 0)
PRICE_OUT = float(os.getenv("PRICE_OUT_PER_M") or 0)
