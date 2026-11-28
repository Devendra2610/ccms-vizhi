import pytest
from fastapi.testclient import TestClient

from ai_service import router_model
from ai_service.app import app

client = TestClient(app)


def test_route_endpoint_state_filing():
    r = client.post("/route", json={"respondents": "R-1 Union of India, rep. by its Secretary, Ministry of Finance, New Delhi; "
                                                   "R-2 The Tahsildar, Hosur Taluk", "prayer": "patta transfer"})
    body = r.json()
    assert r.status_code == 200
    assert body["is_state_respondent"] and body["department"] == "Revenue and Disaster Management"
    assert body["respondent_used"] == 2


def test_route_endpoint_private_filing():
    body = client.post("/route", json={"respondents": "R-1 State Bank of India, rep. by its Branch Manager, Lalgudi Branch",
                                       "prayer": "education loan"}).json()
    assert not body["is_state_respondent"] and body["department"] is None


@pytest.mark.slow
def test_real_data_cross_validated_recall_on_labelled_filings():
    ev = router_model.evaluate(folds=5)
    assert ev["state_recall"] == 1.0          # never miss a filing where the State is a respondent
    assert ev["department_accuracy"] >= 0.98


def test_assistant_answers_from_case_records_only():
    docs = [{"id": "facts", "text": "Case WP/1/2026. Current status: With ASO. Assigned ASO: U1134."},
            {"id": "n:1", "at": "24-11-2026", "source": "Ticket", "text": "GP office says the case is listed tomorrow in Court 39."},
            {"id": "e:2", "at": "20-11-2026", "source": "CCMS", "text": "Received from the High Court middleware via MANUAL_SYNC."}]
    body = client.post("/assistant/ask", json={"case_id": "t1", "case_no": "WP/1/2026", "question": "Which court is it listed in?",
                                                "documents": docs}).json()
    assert "Court 39" in body["answer"] or any("Court 39" in s["text"] for s in body["sources"][:3])
    assert body["sources"][0]["id"] == "facts"
