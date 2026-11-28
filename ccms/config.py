import os
from datetime import datetime, timedelta

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PACK = os.path.join(ROOT, "pack")

# sqlite:///path.db locally, postgresql://... in production
DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///" + os.path.join(ROOT, "ccms.db"))
MIDDLEWARE_URL = os.environ.get("MIDDLEWARE_URL", "http://localhost:8025")
AI_SERVICE_URL = os.environ.get("AI_SERVICE_URL", "http://localhost:8100")
SECRET_KEY = os.environ.get("SECRET_KEY", "dev-only-not-secret")

# Fetch job
FETCH_EVERY_MINUTES = int(os.environ.get("FETCH_EVERY_MINUTES", "120"))
# Records reach the middleware up to 90 min after the Registry's "marked" time (max seen in the
# pack); every run re-reads this much history so a late record is still inside some window.
FETCH_LOOKBACK = timedelta(hours=int(os.environ.get("FETCH_LOOKBACK_HOURS", "6")))
FETCH_TIMEOUT = float(os.environ.get("FETCH_TIMEOUT", "40"))
FETCH_ATTEMPTS = int(os.environ.get("FETCH_ATTEMPTS", "3"))
SCHEDULER_ENABLED = os.environ.get("SCHEDULER_ENABLED", "1") == "1"

# Demo clock. The data pack is a snapshot taken on 24 Nov 2026 09:00 IST. When CCMS_NOW is set the
# app behaves as if it is that moment (plus the time since the process started), so "hearing
# tomorrow" means what it meant to Mr. Senthil. Leave unset to use the real clock.
CCMS_NOW = os.environ.get("CCMS_NOW", "")

# Case assistant: any OpenAI-compatible endpoint serving an open-source model
# (Ollama: http://localhost:11434/v1, model llama3.2; Groq: https://api.groq.com/openai/v1, llama-3.1-8b-instant)
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "")
LLM_MODEL = os.environ.get("LLM_MODEL", "llama3.2")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")

_boot_real = datetime.now()


def ist_now() -> datetime:
    """Naive datetime in IST (every time in the system and the data pack is IST)."""
    from datetime import timezone
    real = datetime.now(timezone(timedelta(hours=5, minutes=30))).replace(tzinfo=None, microsecond=0)
    if CCMS_NOW:
        base = datetime.strptime(CCMS_NOW, "%Y-%m-%d %H:%M")
        return (base + (datetime.now() - _boot_real)).replace(microsecond=0)
    return real
