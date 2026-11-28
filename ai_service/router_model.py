"""
E-filing router: proposes a department for a raw e-filing before the Registry marks it.

Two independent opinions are combined:
  * rules  - ccms.routing (the same router the fetch job uses): first State respondent ->
             department. Explainable, exact on known patterns.
  * model  - TF-IDF (word + character n-grams) over respondents and prayer, two logistic
             regressions trained on data/ai/efilings_labelled.csv: P(State is a respondent) and
             P(department | State).

The goal is never to miss a filing where the State is a respondent, so the State decision is an
OR: either opinion is enough, and the model's threshold is set low (cross-validated for 100%
recall). Where the two disagree, or neither is confident, the filing is flagged for review
instead of being guessed silently.
"""
from __future__ import annotations

import csv
import os
import pickle
import sys
from dataclasses import dataclass

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedKFold
from sklearn.pipeline import FeatureUnion, Pipeline

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, ROOT)
from ccms.routing import route as rule_route  # noqa: E402

DATA = os.path.join(ROOT, "pack", "data", "ai")
MODEL_PATH = os.environ.get("ROUTER_MODEL_PATH", os.path.join(HERE, "router_model.pkl"))
EVAL_PATH = os.path.join(HERE, "router_evaluation.json")  # written at build time (Dockerfile)
STATE_THRESHOLD = 0.15   # recall first: flag as State when the model gives it >= 15%
REVIEW_BELOW = 0.80


def _read(name):
    with open(os.path.join(DATA, name), encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def text_of(f: dict) -> str:
    return "%s || %s || %s" % (f.get("respondents", ""), f.get("prayer", ""), f.get("case_type", ""))


def _features():
    return FeatureUnion([
        ("word", TfidfVectorizer(ngram_range=(1, 2), min_df=1, sublinear_tf=True, lowercase=True)),
        ("char", TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), min_df=2, sublinear_tf=True)),
    ])


def _clf():
    return LogisticRegression(max_iter=3000, C=8.0, class_weight="balanced")


@dataclass
class Models:
    state: Pipeline
    dept: Pipeline


def train(rows=None) -> Models:
    rows = rows or _read("efilings_labelled.csv")
    X = [text_of(r) for r in rows]
    y_state = [1 if r["is_state_respondent"] == "Y" else 0 for r in rows]
    state = Pipeline([("f", _features()), ("m", _clf())]).fit(X, y_state)
    yr = [r for r in rows if r["is_state_respondent"] == "Y"]
    dept = Pipeline([("f", _features()), ("m", _clf())]).fit([text_of(r) for r in yr], [r["answering_department"] for r in yr])
    return Models(state, dept)


def predict(models: Models, f: dict) -> dict:
    rules = rule_route(f.get("respondents", ""))
    t = text_of(f)
    p_state = float(models.state.predict_proba([t])[0][1])
    probs = models.dept.predict_proba([t])[0]
    order = np.argsort(probs)[::-1][:3]
    alts = [{"department": models.dept.classes_[i], "probability": round(float(probs[i]), 3)} for i in order]
    ml_dept, ml_p = alts[0]["department"], alts[0]["probability"]

    is_state = rules.state_respondent or p_state >= STATE_THRESHOLD
    reasons = []
    if rules.department:
        dept, conf, source = rules.department, rules.confidence, "rules"
        reasons.append("Rule %s on %s" % (rules.rule, rules.reason))
        if ml_dept != dept and ml_p >= 0.5:
            conf = min(conf, 0.6)
            reasons.append("Model prefers %s (%.0f%%)" % (ml_dept, ml_p * 100))
        elif ml_dept == dept:
            conf = max(conf, min(0.99, (conf + ml_p) / 2 + 0.05))
    elif is_state:
        dept, conf, source = ml_dept, ml_p * 0.9, "model"
        reasons.append("No rule matched; model's best guess")
    else:
        dept, conf, source = None, 1 - p_state, "rules+model"
        reasons.append(rules.reason)

    if rules.state_respondent != (p_state >= 0.5):
        reasons.append("Rules say %s, model gives State %.0f%%" % ("State" if rules.state_respondent else "no State", p_state * 100))
    needs_review = bool(is_state and (dept is None or conf < REVIEW_BELOW)) or (rules.state_respondent != (p_state >= 0.5))
    return {
        "filing_id": f.get("filing_id"),
        "is_state_respondent": bool(is_state),
        "p_state_model": round(p_state, 3),
        "department": dept if is_state else None,
        "confidence": round(float(conf), 3),
        "source": source,
        "needs_review": needs_review,
        "alternatives": alts if is_state else [],
        "respondent_used": rules.respondent_index,
        "reasons": reasons,
    }


def evaluate(folds: int = 5, seed: int = 0) -> dict:
    """Cross-validated on the labelled filings: models never see the fold they are scored on."""
    rows = _read("efilings_labelled.csv")
    y = np.array([1 if r["is_state_respondent"] == "Y" else 0 for r in rows])
    skf = StratifiedKFold(n_splits=folds, shuffle=True, random_state=seed)
    tp = fn = fp = tn = 0
    dept_ok = dept_n = review = 0
    ml_only_ok = 0
    misses = []
    for tr, te in skf.split(rows, y):
        m = train([rows[i] for i in tr])
        for i in te:
            r = rows[i]
            p = predict(m, r)
            truth = r["is_state_respondent"] == "Y"
            if truth and p["is_state_respondent"]:
                tp += 1
            elif truth:
                fn += 1
                misses.append(r["filing_id"])
            elif p["is_state_respondent"]:
                fp += 1
            else:
                tn += 1
            review += p["needs_review"]
            if truth:
                dept_n += 1
                dept_ok += p["department"] == r["answering_department"]
                ml_only_ok += p["alternatives"] and p["alternatives"][0]["department"] == r["answering_department"]
    return {
        "folds": folds, "n": len(rows),
        "state_recall": tp / (tp + fn), "state_precision": tp / (tp + fp) if tp + fp else 0,
        "confusion": {"tp": tp, "fn": fn, "fp": fp, "tn": tn},
        "department_accuracy": dept_ok / dept_n, "department_accuracy_model_only": ml_only_ok / dept_n,
        "flagged_for_review": review, "missed_state_filings": misses,
    }


def save(models: Models, path: str = MODEL_PATH):
    with open(path, "wb") as fh:
        pickle.dump({"state": models.state, "dept": models.dept}, fh)


def load(path: str = MODEL_PATH) -> Models:
    if not os.path.exists(path):
        models = train()
        save(models, path)
        return models
    with open(path, "rb") as fh:
        d = pickle.load(fh)
    return Models(d["state"], d["dept"])


if __name__ == "__main__":
    import json
    print(json.dumps(evaluate(), indent=2))
    m = train()
    save(m)
    un = _read("efilings_unlabelled.csv")
    preds = [predict(m, r) for r in un]
    print("unlabelled:", len(preds), "state:", sum(p["is_state_respondent"] for p in preds),
          "review:", sum(p["needs_review"] for p in preds))
    for p, r in sorted(zip(preds, un), key=lambda x: x[0]["confidence"])[:15]:
        print("%.2f %-5s %-40s %s" % (p["confidence"], p["is_state_respondent"], p["department"], r["respondents"][:90]))
