import csv
import os

import pytest

from ccms.config import PACK
from ccms.routing import legacy_route, route

PUBLIC_SECY = "R-1 The Secretary to Government, Public Department, Secretariat, Chennai 600 009"


@pytest.mark.parametrize("respondents, dept", [
    (PUBLIC_SECY, "Public"),
    # Mr. Senthil's case: "Dept." and a sub-section in brackets
    ("R-1 The Secretary to Government, Public (Services.B) Dept., Secretariat, Chennai 600 009; R-2 The Tahsildar, Hosur Taluk", "Public"),
    ("R-1 The Secretary to Government, Home, Prohibition & Excise Department, Secretariat, Chennai", "Home, Prohibition and Excise"),
    ("R-1 The Secretary to Government, Department of Municipal Administration and Water Supply, Secretariat, Chennai", "Municipal Administration and Water Supply"),
    ("R-1 The Additional Chief Secretary to Government, HUMAN RESOURCE MANAGEMENT Department, Secretariat, Chennai", "Human Resource Management"),
    ("R-1 The Principal Secretary to Government, Human Resources Management Department, Secretariat, Chennai", "Human Resource Management"),
    ("R-1 The Secretary to Government, Home Department, Secretariat, Chennai 600 009", "Home, Prohibition and Excise"),
    ("R-1 The Additional Chief Secretary to Government, Health Department, Secretariat, Chennai", "Health and Family Welfare"),
    # typos seen in the data
    ("R-1 The Secretary to Government, Pbulic Department, Secretariat, Chennai 600 009", "Public"),
    ("R-1 The Principal Secretary to Government, Revenue and Disaster Mnaagement Department, Secretariat, Chennai", "Revenue and Disaster Management"),
    ("R-1 The Additional Chief Secretary to Government, Backward Classes and Mionrities Welfare Department, Secretariat", "Backward Classes and Minorities Welfare"),
    # "Public" must not be read as "Public Works", and vice versa
    ("R-1 The Secretary to Government, Public Works Department, Secretariat, Chennai", "Public Works"),
    # field offices (T-105: a Municipality is Municipal Administration's)
    ("R-1 The Commissioner, Hosur Municipality", "Municipal Administration and Water Supply"),
    ("R-1 The District Collector, Tirunelveli District, Tirunelveli", "Revenue and Disaster Management"),
    ("R-1 The Tahsildar, Bhavani Taluk, Chengalpattu District", "Revenue and Disaster Management"),
    ("R-1 The Inspector of Police, Melur Police Station", "Home, Prohibition and Excise"),
    ("R-1 The Commissioner of Police, Salem City", "Home, Prohibition and Excise"),
    ("R-1 The Superintending Engineer, TANGEDCO, Theni Electricity Distribution Circle", "Energy"),
    ("R-1 The Registrar, Krishnagiri University", "Higher Education"),
    ("R-1 The Member Secretary, Local Planning Authority, Dindigul", "Housing and Urban Development"),
    ("R-1 The Joint Registrar of Co-operative Societies, Namakkal Region", "Co-operation, Food and Consumer Protection"),
    ("R-1 The Executive Engineer, WRD, Sivagangai", "Water Resources"),
    ("R-1 The Executive Engineer, PWD (Buildings), Salem", "Public Works"),
    ("R-1 The Joint Commissioner, HR&CE, Kancheepuram", "Tourism, Culture and Religious Endowments"),
    # the first State respondent answers, not R-1
    ("R-1 Union of India, rep. by its Secretary, Ministry of Finance, New Delhi; R-2 The Tahsildar, Hosur Taluk", "Revenue and Disaster Management"),
    ("R-1 K. Rajammal (private respondent); R-2 The Secretary to Government, Finance Department, Secretariat", "Finance"),
])
def test_routes_variants(respondents, dept):
    assert route(respondents).department == dept


@pytest.mark.parametrize("respondents", [
    # sound like the State, are not
    "R-1 The Tamil Nadu Mercantile Bank Ltd., rep. by its Manager",
    "R-1 The Tamil Nadu Cricket Association, rep. by its Secretary, Chennai",
    "R-1 Central University of Tamil Nadu, rep. by its Registrar, Thiruvarur",
    "R-1 The Secretary, Sri Meenakshi Educational Trust, Sivagangai; R-2 R. Selvi",
    "R-1 Union of India, rep. by its Secretary, Ministry of Railways, New Delhi; R-2 The General Manager, Southern Railway",
    "R-1 M/s. Kumbakonam Textiles Pvt. Ltd., rep. by its Managing Director; R-2 The Presiding Officer, Labour Court",
])
def test_non_state_parties_are_not_routed(respondents):
    r = route(respondents)
    assert r.department is None and not r.state_respondent


def test_unreadable_secretariat_department_never_falls_through_to_r2():
    r = route("R-1 The Secretary to Government, Xyzzy Department, Secretariat; R-2 The Registrar, Erode University")
    assert r.department is None and r.state_respondent and r.rule == "unmatched"


def test_legacy_router_misses_senthils_case():
    respondents = "R-1 The Secretary to Government, Public (Services.B) Dept., Secretariat, Chennai 600 009"
    assert legacy_route(respondents) is None
    assert route(respondents).department == "Public"


# ---------------------------------------------------------------- against the real data in the pack

def _csv(*parts):
    with open(os.path.join(PACK, *parts), encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_real_data_every_high_court_case_is_routed():
    hc = _csv("data", "hc_middleware_cases.csv")
    unrouted = [h["case_no"] for h in hc if not route(h["respondents"]).department]
    legacy_unrouted = [h for h in hc if not legacy_route(h["respondents"])]
    assert len(hc) == 6198
    assert unrouted == []
    assert len(legacy_unrouted) == 1189  # what the old router left for the CCMS cell


def test_real_data_agrees_with_every_manual_routing_by_ccms_cell():
    """The CCMS cell routed 1,191 cases by hand; those decisions are ground truth."""
    hc = _csv("data", "hc_middleware_cases.csv")
    by = {h["case_no"]: h for h in hc} | {h["sr_no"]: h for h in hc}
    manual = [c for c in _csv("data", "ccms_cases.csv") if c["routed_by"] == "CCMS_CELL"]
    wrong = [(c["case_no"], c["routed_department"], route(by[c["case_no"]]["respondents"]).department)
             for c in manual if route(by[c["case_no"]]["respondents"]).department != c["routed_department"]]
    assert len(manual) == 1191
    assert wrong == []


def test_real_data_labelled_efilings_never_miss_a_state_respondent():
    rows = _csv("data", "ai", "efilings_labelled.csv")
    missed = [r["filing_id"] for r in rows if r["is_state_respondent"] == "Y" and not route(r["respondents"]).state_respondent]
    wrong_dept = [r["filing_id"] for r in rows
                  if r["is_state_respondent"] == "Y" and route(r["respondents"]).department != r["answering_department"]]
    false_state = [r["filing_id"] for r in rows if r["is_state_respondent"] == "N" and route(r["respondents"]).state_respondent]
    assert missed == [] and wrong_dept == [] and false_state == []
