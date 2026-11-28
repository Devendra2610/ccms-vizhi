"""
Deterministic department router.

The answering department is the *first State respondent* in the cause title, which is
usually but not always R-1 (Union of India, banks, private parties and courts are
skipped). Each respondent is recognised in one of two ways:

  1. Secretariat form   "The Secretary to Government, <X> Department, Secretariat, ..."
     <X> is normalised (case, "&", "Dept.", "Department of X", "(Services.B)" ...) and
     matched to the 38-department master by exact name, alias, unique prefix and
     finally fuzzy match (to absorb typos such as "Pbulic" or "Mnaagement").
  2. Field office       "The Tahsildar, Hosur Taluk" -> Revenue and Disaster Management
     A table of regular expressions over the office, built from the respondents in
     the data pack and checked against the labelled e-filings.

Every decision carries a rule name, a confidence and a reason that is shown to the
officer, so a wrong route can be understood and corrected rather than silently lost.
"""
from __future__ import annotations

import difflib
import os
import re
from dataclasses import dataclass, asdict

HERE = os.path.dirname(os.path.abspath(__file__))
PACK = os.path.join(HERE, "..", "pack")


def _load_departments() -> list[str]:
    path = os.path.join(PACK, "code", "departments.txt")
    with open(path, encoding="utf-8") as fh:
        return [line.strip() for line in fh if line.strip()]


DEPARTMENTS: list[str] = _load_departments()

REVENUE = "Revenue and Disaster Management"
SCHOOL = "School Education"
HIGHER = "Higher Education"
HOME = "Home, Prohibition and Excise"
MAWS = "Municipal Administration and Water Supply"
HEALTH = "Health and Family Welfare"
RDPR = "Rural Development and Panchayat Raj"
COOP = "Co-operation, Food and Consumer Protection"
HOUSING = "Housing and Urban Development"
TRANSPORT = "Transport"
ENERGY = "Energy"


def norm(s: str) -> str:
    s = s.lower()
    s = s.replace("&", " and ")
    s = re.sub(r"\bdept\b\.?", "department", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip(" ,.")


_NORM_DEPTS = {norm(d): d for d in DEPARTMENTS}

# Short or older names used in cause titles -> master name.
ALIASES = {
    "human resources management": "Human Resource Management",
    "personnel and administrative reforms": "Human Resource Management",
    "home": HOME,
    "health": HEALTH,
    "health and family welfare": HEALTH,
    "municipal administration": MAWS,
    "revenue": REVENUE,
    "rural development": RDPR,
    "backward classes": "Backward Classes and Minorities Welfare",
    "highways": "Highways and Minor Ports",
    "co-operation": COOP,
    "cooperation": COOP,
    "tourism": "Tourism, Culture and Religious Endowments",
    "adi dravidar": "Adi Dravidar and Tribal Welfare",
    "animal husbandry": "Animal Husbandry, Dairying and Fisheries",
    "agriculture": "Agriculture and Farmers Welfare",
    "labour": "Labour Welfare and Skill Development",
    "social welfare": "Social Welfare and Women Empowerment",
    "environment": "Environment, Climate Change and Forests",
    "environment and forests": "Environment, Climate Change and Forests",
    "industries": "Industries, Investment Promotion and Commerce",
    "information technology": "Information Technology and Digital Services",
    "commercial taxes": "Commercial Taxes and Registration",
    "housing": HOUSING,
    "school": SCHOOL,
    "tamil development": "Tamil Development and Information",
    "youth welfare": "Youth Welfare and Sports Development",
    "msme": "Micro, Small and Medium Enterprises",
}

# Parties that are not the State Government: skip them and look at the next respondent.
NON_STATE = re.compile(
    r"union of india|ministry of|government of india|kendriya vidyalaya|central university|"
    r"state bank of india|\bbank\b|indian oil|bharat sanchar|\bbsnl\b|life insurance corporation|"
    r"pvt\.? ltd|private respondent|^m/s\.|regional passport|provident fund|\bepfo\b|railway|"
    r"cricket association|presiding officer, labour court|educational trust|election commission of india|"
    r"^[a-z]{1,3}\. [a-z]",  # a person, e.g. "K. Rajammal"
)

# Field offices -> department. Ordered: the first match wins.
FIELD_RULES: list[tuple[str, str, str]] = [
    # (rule name, regex over the normalised respondent, department)
    ("police", r"inspector of police|superintendent of police|commissioner of police|police station|director general of police|\bprison", HOME),
    ("excise", r"prohibition and excise|\bexcise\b", HOME),
    ("municipality", r"\bmunicipality\b|commissioner, [a-z ]+ corporation|\bcorporation of [a-z]+|town panchayat|\btwad\b|water supply and drainage", MAWS),
    ("revenue-field", r"district collector|\bcollector\b|tahsildar|district revenue officer|revenue divisional officer|village administrative officer|sub-collector|commissioner of land administration", REVENUE),
    ("school-field", r"chief educational officer|district educational officer|block educational officer|director of school education|elementary education", SCHOOL),
    ("higher-edu-field", r"registrar, [a-z ]*university|[a-z]+ university|vice[- ]chancellor|government arts college|director of collegiate education|director of technical education|polytechnic", HIGHER),
    ("energy-field", r"tangedco|\btneb\b|tantransco|electricity", ENERGY),
    ("coop-field", r"registrar of co-operative societies|co-operative|district supply officer|civil supplies|consumer protection", COOP),
    ("housing-field", r"local planning authority|housing board|\btnhb\b|\btnuhdb\b|urban habitat|\bcmda\b|town and country planning|\bdtcp\b", HOUSING),
    ("transport-field", r"\btnstc\b|state transport corporation|regional transport officer|transport commissioner|\bmtc\b", TRANSPORT),
    ("health-field", r"director of public health|health services|medical college|government hospital|primary health cent|medical services|director of medical", HEALTH),
    ("rural-field", r"block development officer|district panchayat officer|panchayat union|village panchayat|director of rural development|assistant director of panchayats", RDPR),
    ("water-field", r"\bwrd\b|water resources|pwd \(wrd\)", "Water Resources"),
    ("pwd-field", r"\bpwd\b|public works", "Public Works"),
    ("highways-field", r"highways|minor ports", "Highways and Minor Ports"),
    ("social-welfare-field", r"social welfare", "Social Welfare and Women Empowerment"),
    ("forest-field", r"forest", "Environment, Climate Change and Forests"),
    ("adw-field", r"adi dravidar|tribal welfare", "Adi Dravidar and Tribal Welfare"),
    ("hrce-field", r"hr ?and ?ce\b|hindu religious|arulmigu|temple", "Tourism, Culture and Religious Endowments"),
    ("ctr-field", r"assistant commissioner \(st\)|commercial tax|sub registrar|registration department|inspector general of registration", "Commercial Taxes and Registration"),
    ("dap-field", r"differently abled", "Welfare of Differently Abled Persons"),
    ("labour-field", r"labour officer|inspector of factories|commissioner of labour|employment and training", "Labour Welfare and Skill Development"),
    ("bc-field", r"backward classes|minorities welfare", "Backward Classes and Minorities Welfare"),
    ("mines-field", r"geology and mining|\bmines\b", "Natural Resources"),
    ("agri-field", r"agriculture|horticulture", "Agriculture and Farmers Welfare"),
    ("ahd-field", r"veterinary|animal husbandry|\baavin\b|fisheries|dairy", "Animal Husbandry, Dairying and Fisheries"),
    ("sports-field", r"sports development|youth welfare", "Youth Welfare and Sports Development"),
    ("handloom-field", r"handloom|co-optex|sericulture", "Handlooms and Textiles"),
    ("msme-field", r"\bsidco\b|district industries centre|\bmsme\b", "Micro, Small and Medium Enterprises"),
    ("industries-field", r"\btidco\b|\bsipcot\b|industries", "Industries, Investment Promotion and Commerce"),
    ("it-field", r"\belcot\b|e-governance|\btnega\b", "Information Technology and Digital Services"),
    ("tamil-field", r"tamil development|information and public relations", "Tamil Development and Information"),
    ("assembly-field", r"legislative assembly", "Legislative Assembly Secretariat"),
    ("treasury-field", r"treasur|pension directorate|director of pension", "Finance"),
    ("tnpsc-field", r"public service commission|\btnpsc\b", "Human Resource Management"),
]
_FIELD = [(n, re.compile(rx), d) for n, rx, d in FIELD_RULES]

SECRETARIAT = re.compile(r"to (?:the )?government,\s*(.+?)(?:,\s*secretariat|,\s*chennai|,\s*fort st|$)")


@dataclass
class RouteResult:
    department: str | None
    confidence: float
    rule: str
    respondent_index: int | None  # 1-based R-number of the respondent that decided it
    reason: str
    state_respondent: bool

    def to_dict(self) -> dict:
        return asdict(self)


def split_respondents(respondents: str) -> list[str]:
    out = []
    for part in (respondents or "").split(";"):
        part = re.sub(r"^\s*R-?\d+\s*", "", part.strip())
        if part:
            out.append(part)
    return out


def match_department_name(raw: str) -> tuple[str | None, float, str]:
    """Match the <X> in '<X> Department' to the master list."""
    x = norm(raw)
    x = re.sub(r"\([^)]*\)", " ", x)          # "public (services.b)" -> "public"
    x = re.sub(r"^department of\s+", "", x)
    x = re.sub(r"\s+department$", "", x)
    x = re.sub(r"\s+", " ", x).strip(" ,.")
    if x in _NORM_DEPTS:
        return _NORM_DEPTS[x], 1.0, "exact"
    if x in ALIASES:
        return ALIASES[x], 0.97, "alias"
    starts = [d for n, d in _NORM_DEPTS.items() if n.startswith(x + " ") or n.startswith(x + ",")]
    if len(starts) == 1:
        return starts[0], 0.95, "prefix"
    candidates = list(_NORM_DEPTS.items()) + list(ALIASES.items())
    # typos: transposed or dropped letters ("Pbulic", "Mnaagement", "Mionrities")
    best, dist = None, 99
    for n, d in candidates:
        k = osa_distance(x, n)
        if k < dist:
            best, dist = d, k
    allowed = 1 if len(x) <= 8 else 2 if len(x) <= 20 else 3
    if dist <= allowed:
        return best, round(0.9 - 0.05 * dist, 2), "typo"
    best, score = None, 0.0
    for n, d in candidates:
        r = difflib.SequenceMatcher(None, x, n).ratio()
        if r > score:
            best, score = d, r
    if score >= 0.85:
        return best, round(0.5 + 0.35 * score, 2), "fuzzy"
    return None, 0.0, "unknown"


def osa_distance(a: str, b: str) -> int:
    """Optimal string alignment distance: edits where swapping two adjacent letters costs 1."""
    if abs(len(a) - len(b)) > 3:
        return 99
    prev2, prev = None, list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[len(b)]


def classify_respondent(text: str) -> tuple[str, str | None, float, str]:
    """-> (kind, department, confidence, detail); kind is SECRETARIAT, FIELD, NON_STATE or UNKNOWN."""
    n = norm(text)
    m = SECRETARIAT.search(n)
    if m:
        body = m.group(1)
        dm = re.search(r"department of (.+)$", body)
        name = dm.group(1) if dm else re.sub(r"\s+department$", "", body)
        dept, conf, how = match_department_name(name)
        if dept:
            return "SECRETARIAT", dept, conf, f"secretariat:{how}"
        return "SECRETARIAT", None, 0.0, "secretariat:unmatched"
    if NON_STATE.search(n):
        return "NON_STATE", None, 0.0, "non-state"
    for name, rx, dept in _FIELD:
        if rx.search(n):
            return "FIELD", dept, 0.9, f"field:{name}"
    return "UNKNOWN", None, 0.0, "unknown"


def route(respondents: str) -> RouteResult:
    parts = split_respondents(respondents)
    unknown_seen = False
    for i, p in enumerate(parts, start=1):
        kind, dept, conf, detail = classify_respondent(p)
        if kind == "NON_STATE":
            continue
        if dept:
            if i > 1:
                conf = round(conf * (0.9 if unknown_seen else 0.97), 2)
            return RouteResult(dept, conf, detail, i, f"R-{i}: {p[:90]}", True)
        if kind == "SECRETARIAT":
            # A Secretariat respondent we cannot name. Never fall through to R-2's department:
            # that is how a Public Department case ends up with Housing. Send it to a human.
            return RouteResult(None, 0.0, "unmatched", i,
                               f"R-{i} is a Secretariat department that matches no master name: {p[:90]}", True)
        unknown_seen = True
    if unknown_seen:
        return RouteResult(None, 0.0, "unmatched", None,
                           "A respondent looks like a State office but matches no department", True)
    return RouteResult(None, 0.0, "no-state-respondent", None, "No State Government respondent found", False)


def legacy_route(respondents: str) -> str | None:
    """The previous vendor's router, kept only for comparison in tests and the dashboard."""
    r1 = respondents.split(";")[0]
    m = re.search(r"Government,\s*(.+?)\s+Department,", r1)
    if not m:
        return None
    name = m.group(1).strip()
    return name if name in DEPARTMENTS else None
