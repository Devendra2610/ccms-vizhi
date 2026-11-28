"""REST client for the AI service. If the service is down, routing falls back to the local rules
and the assistant says it is unavailable; nothing in the main workflow waits on it."""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from . import config
from .routing import route


def _post(path: str, body: dict, timeout: float = 60):
    req = urllib.request.Request(config.AI_SERVICE_URL.rstrip("/") + path, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get(path: str, timeout: float = 120):
    with urllib.request.urlopen(config.AI_SERVICE_URL.rstrip("/") + path, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def suggest(respondents: str, prayer: str = "") -> dict:
    try:
        out = _post("/route", {"respondents": respondents, "prayer": prayer}, timeout=10)
        out["service"] = "ai"
        return out
    except Exception:
        r = route(respondents)
        return {"department": r.department, "confidence": r.confidence, "is_state_respondent": r.state_respondent,
                "needs_review": r.department is None, "alternatives": [], "reasons": [r.reason], "service": "rules (AI service unreachable)"}


def route_batch(filings: list[dict]) -> list[dict] | None:
    try:
        return _post("/route/batch", {"filings": filings}, timeout=60)
    except Exception:
        return None


def evaluation() -> dict | None:
    try:
        return _get("/route/evaluation")
    except Exception:
        return None


def ask(case: dict, question: str, documents: list[dict]) -> dict:
    try:
        return _post("/assistant/ask", {"case_id": str(case["id"]), "case_no": case["case_no"], "question": question,
                                        "documents": documents}, timeout=90)
    except Exception as e:
        return {"answer": "The case assistant is unavailable right now (%s). The full history is shown below." % type(e).__name__,
                "sources": [], "mode": "unavailable"}


def health() -> dict | None:
    try:
        return _get("/health", timeout=5)
    except Exception:
        return None
