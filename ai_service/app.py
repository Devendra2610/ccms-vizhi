"""
CCMS AI service (FastAPI). Runs as its own process; the CCMS app calls it over REST.

    POST /route                 propose a department for one raw e-filing
    POST /route/batch           many filings at once
    GET  /route/evaluation      cross-validated metrics on the labelled filings
    POST /assistant/ask         answer a question about one case from its history
    GET  /health

    uvicorn ai_service.app:app --port 8100
"""
from __future__ import annotations

import functools
import json
import threading
import os
import sys

from fastapi import FastAPI
from pydantic import BaseModel, Field

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from ai_service import assistant, router_model  # noqa: E402

app = FastAPI(title="CCMS AI service", version="1.0",
              description="E-filing department router and case assistant for CCMS.")


class Filing(BaseModel):
    filing_id: str | None = None
    court: str | None = None
    case_type: str | None = None
    petitioner: str | None = None
    respondents: str = Field(..., description="Cause title respondents, e.g. 'R-1 The Secretary to Government, ...; R-2 ...'")
    prayer: str | None = ""


class Batch(BaseModel):
    filings: list[Filing]


class AskDoc(BaseModel):
    id: str
    text: str
    at: str | None = ""
    source: str | None = ""


class Ask(BaseModel):
    case_id: str
    case_no: str
    question: str = Field(..., max_length=500)
    documents: list[AskDoc]


@functools.lru_cache(maxsize=1)
def models():
    return router_model.load()


_eval_lock = threading.Lock()


@functools.lru_cache(maxsize=1)
def _evaluation():
    if os.path.exists(router_model.EVAL_PATH):  # precomputed at build time
        with open(router_model.EVAL_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    return router_model.evaluate()


def evaluation():
    with _eval_lock:  # the warm-up thread and a first visitor must not train it twice at once
        return _evaluation()


@app.on_event("startup")
def _warm():
    models()


@app.get("/health")
def health():
    return {"status": "ok", "llm": bool(assistant.LLM_BASE_URL), "llm_model": assistant.LLM_MODEL if assistant.LLM_BASE_URL else None}


@app.get("/llm/models")
def llm_models():
    try:
        return {"configured": assistant.LLM_MODELS, "available": assistant.available_models()}
    except Exception as e:
        return {"configured": assistant.LLM_MODELS, "error": "%s" % e}


@app.post("/route")
def route_one(f: Filing):
    return router_model.predict(models(), f.model_dump())


@app.post("/route/batch")
def route_batch(b: Batch):
    m = models()
    return [router_model.predict(m, f.model_dump()) for f in b.filings]


@app.get("/route/evaluation")
def route_evaluation():
    return evaluation()


@app.post("/assistant/ask")
def ask(q: Ask):
    return assistant.ask(q.case_id, q.case_no, q.question, [d.model_dump() for d in q.documents])
