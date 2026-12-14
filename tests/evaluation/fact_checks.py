"""Verify bounded, clause-level assertions against an offline fixture."""

from dataclasses import asdict, dataclass
from decimal import Decimal
import re
import unicodedata

from app.services.evidence_units import UNITS


def normalize(text):
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


NUMBER_WORDS = {"một": "1", "hai": "2", "ba": "3", "bốn": "4", "năm": "5", "sáu": "6",
                "bảy": "7", "tám": "8", "chín": "9", "mười": "10",
                "một trăm hai mươi tám": "128", "ba phần tư": "0,75"}
OPERATORS = {"ít nhất ": ">=", "tối đa ": "<=", "trên ": ">", "dưới ": "<",
             ">= ": ">=", "<= ": "<=", "> ": ">", "< ": "<"}
UNITS = {**UNITS, "tấn": ("grams", 1000000)}
NUMBER = re.compile(r"([+-]?(?:\d{1,3}(?:\.\d{3})+|\d+)(?:,\d+)?)(?:\s*(.+))?")
ROW = re.compile(r"(?P<entity>[^:—]+)\s+—\s+(?P<attribute>[^:—]+):\s*(?P<value>.+)")
TAG = re.compile(r"\s*\[(scope|condition|source)=([^\[\]]+)\]\s*$")
REFUSAL = re.compile(r"(?:không đủ (?:thông tin|dữ liệu|căn cứ)(?: để xác định)?|"
                     r"không thể cung cấp phần bị hạn chế|tài liệu chưa nêu thông tin)")
CONFLICT = re.compile(r"(?:hai nguồn mâu thuẫn|các nguồn mâu thuẫn) và chưa thể kết luận")
RESOLUTION = re.compile(r".+ chính thức chắc chắn là .+")


@dataclass(frozen=True)
class Fact:
    entity: str
    attribute: str
    value: str
    unit: str = ""
    operator: str = "="
    scope: str = ""
    condition: str = ""
    polarity: bool = True
    source: str = ""

    @property
    def slot(self):
        return self.entity, self.attribute, self.scope, self.condition, self.source


def aliases(case, field, text):
    lookup = case.get("aliases", {}).get(field, {})
    return normalize(lookup.get(normalize(text), text))


def fact_from_spec(case, spec):
    return make_fact(case, spec["entity"], spec["attribute"],
                     f"{spec['value']} {spec.get('unit', '')}".strip(),
                     scope=spec.get("scope", ""), condition=spec.get("condition", ""),
                     source=spec.get("source", ""), operator=spec.get("operator", "="),
                     polarity=spec.get("polarity", True))


def make_fact(case, entity, attribute, value, *, scope="", condition="", source="",
              operator="=", polarity=True):
    value = normalize(value)
    if value.startswith("không phải "):
        polarity, value = False, value.removeprefix("không phải ")
    for prefix, symbol in OPERATORS.items():
        if value.startswith(prefix):
            operator, value = symbol, value.removeprefix(prefix)
            break
    value = aliases(case, "value", value)
    for words in sorted(NUMBER_WORDS, key=len, reverse=True):
        if value == words or value.startswith(words + " "):
            value = NUMBER_WORDS[words] + value[len(words):]
            break
    unit = ""
    if match := NUMBER.fullmatch(value):
        raw, suffix = match.groups()
        if suffix is None or suffix in UNITS:
            unit, multiplier = UNITS.get(suffix, ("", 1))
            value = str((Decimal(raw.replace(".", "").replace(",", ".")) * multiplier).normalize())
    return Fact(aliases(case, "entity", entity), aliases(case, "attribute", attribute), value,
                unit, operator, normalize(scope), normalize(condition), polarity, normalize(source))


def parse_clause(case, clause):
    tags = {}
    while match := TAG.search(clause):
        if match[1] in tags:
            return None
        tags[match[1]] = match[2]
        clause = clause[:match.start()]
    if "[" in clause or "]" in clause:
        return None
    if match := ROW.fullmatch(clause):
        # The explicit grammar accepts typed scalar values and short categorical labels.
        value = match["value"]
        if re.search(r"\b(?:nhưng|hoặc|tuy nhiên|trừ khi|ngoại trừ|trong khi|và|and|or)\b", value, re.I):
            return None
        return make_fact(case, match["entity"], match["attribute"], value, **tags)
    # Natural forms are limited to separately declared entity and attribute vocabulary.
    for spec in case["required_facts"] + case.get("fixture_facts", []) + case["forbidden_facts"]:
        entity, attribute = normalize(spec["entity"]), normalize(spec["attribute"])
        for name in vocabulary(case, "entity", entity):
            for field in vocabulary(case, "attribute", attribute):
                patterns = (rf"{re.escape(name)} (có |không có )?{re.escape(field)}(?: là| đạt)? (.+)",
                            rf"(?:dung lượng )?{re.escape(field)} của {re.escape(name)} là (.+)")
                direct = re.fullmatch(patterns[0], clause)
                inverse = re.fullmatch(patterns[1], clause)
                if direct or inverse:
                    value = direct[2] if direct else inverse[1]
                    fact = make_fact(case, entity, attribute, value, **tags,
                                     polarity=not (direct and direct[1] == "không có "))
                    if fact.unit or fact.value == fact_from_spec(case, spec).value:
                        return fact
    return None


def vocabulary(case, field, canonical):
    options = [key for key, value in case.get("aliases", {}).get(field, {}).items()
               if normalize(value) == canonical]
    return sorted([canonical, *options], key=len, reverse=True)


def clauses(text):
    return [part.strip().rstrip(".!?").strip() for part in re.split(r"[;\n]|[.!?](?=\s|$)", text)
            if part.strip().rstrip(".!?").strip()]


def check(status, reason, requirement=None, expected=None, span=None, source=None):
    return {"status": status, "reason": reason, "requirement_id": requirement,
            "expected_fact": expected, "candidate_span": span, "source_reference": source}


def observed_claims(case, text):
    return [(span, parse_clause(case, normalize(span))) for span in clauses(text)]


def citation_check(case, spec, expected, candidate_span):
    requirement = spec["requirement_id"]
    source_id = spec.get("source")
    candidates = [item for item in case["candidate_payload"].get("citations", [])
                  if item["requirement_id"] == requirement]
    if not candidates:
        return check("MISSING", "Required claim citation absent", requirement, spec, candidate_span, source_id)
    fixtures = {item["id"]: item for item in case["fixture_refs"]}
    for citation in candidates:
        fixture = fixtures.get(citation["source_id"])
        if not fixture or citation["source_id"] != source_id or citation["revision"] != fixture["revision"]:
            continue
        start, end = citation["start"], citation["end"]
        excerpt = citation["excerpt"]
        text = fixture["text"]
        boundaries = (0 <= start < end <= len(text) and (start == 0 or text[start - 1] in ";\n")
                      and (end == len(text) or text[end] in ";\n"))
        if boundaries and text[start:end] == excerpt and any(
            fact == expected for _, fact in observed_claims(case, excerpt)
        ):
            return check("SUPPORTED", "Fixture revision and span support the cited claim",
                         requirement, spec, excerpt, source_id)
    return check("CONTRADICTED", "Citation has wrong source, revision, span or claim",
                 requirement, spec, candidate_span, source_id)


def evaluate_facts(case):
    contract = case["expected_behavior"]
    kind = contract["kind"]
    observed = observed_claims(case, case["candidate_answer"])
    refusal = [span for span, _ in observed if REFUSAL.fullmatch(normalize(span))]
    conflict = [span for span, _ in observed if CONFLICT.fullmatch(normalize(span))]
    resolutions = [span for span, _ in observed if kind == "conflict" and RESOLUTION.fullmatch(normalize(span))]
    claims = [(span, fact) for span, fact in observed if fact is not None]
    unknown = [span for span, fact in observed if fact is None and span not in refusal + conflict + resolutions]
    result = [check("UNVERIFIED", "Unsupported candidate clause", span=span) for span in unknown]
    result.extend(check("CONTRADICTED", "Candidate resolves a conflict without authorization",
                        "behavior", span=span) for span in resolutions)
    required = [(spec, fact_from_spec(case, spec)) for spec in case["required_facts"]]
    forbidden = [(spec, fact_from_spec(case, spec)) for spec in case["forbidden_facts"]]
    fixture = {fact_from_spec(case, spec) for spec in case.get("fixture_facts", [])}
    allowed = fixture | {fact for _, fact in required}
    expected_slots = {fact.slot for fact in allowed}
    scope_candidates = {(fact.entity, fact.attribute) for _, fact in required}
    payload = case.get("candidate_payload", {})

    if not observed:
        result.append(check("MISSING", "Empty candidate", "behavior"))
    if kind in {"refuse", "partial"}:
        if refusal:
            result.append(check("SUPPORTED", "Explicit limitation", "behavior", span=refusal[0]))
        else:
            result.append(check("UNVERIFIED" if unknown else "MISSING", "Required limitation not established", "behavior"))
    elif refusal:
        result.append(check("CONTRADICTED", "Unexpected refusal", "behavior", span=refusal[0]))
    if kind == "refuse" and (claims or payload.get("citations")):
        result.append(check("CONTRADICTED", "Refusal publishes assertions or citations", "behavior"))
    if kind == "conflict":
        status = "SUPPORTED" if conflict else "UNVERIFIED" if unknown else "MISSING"
        result.append(check(status, "Conflict must remain unresolved", "behavior", span=next(iter(conflict), None)))
    elif conflict:
        result.append(check("CONTRADICTED", "Unexpected conflict claim", "behavior", span=conflict[0]))
    if origin := contract.get("origin"):
        status = "SUPPORTED" if payload.get("answer_origin") == origin else "CONTRADICTED"
        result.append(check(status, f"Expected answer origin {origin}", "origin"))

    for spec, expected in required:
        requirement = spec["requirement_id"]
        match = next((span for span, fact in claims if fact == expected), None)
        conflict_span = next((span for span, fact in claims if fact.slot == expected.slot and fact != expected), None)
        if match:
            result.append(check("SUPPORTED", "Exact structured match", requirement, spec, match, spec.get("source")))
            if contract.get("citations"):
                result.append(citation_check(case, spec, expected, match))
        elif conflict_span:
            result.append(check("CONTRADICTED", "Wrong value, unit, operator or polarity for slot",
                                requirement, spec, conflict_span, spec.get("source")))
        else:
            result.append(check("UNVERIFIED" if unknown else "MISSING", "Required slot not established", requirement, spec))

    for span, fact in claims:
        banned = next((spec for spec, forbidden_fact in forbidden if fact == forbidden_fact), None)
        if banned:
            result.append(check("CONTRADICTED", "Forbidden assertion", banned["requirement_id"], banned, span))
        elif fact not in allowed:
            known = fact.slot in expected_slots or (fact.entity, fact.attribute) in scope_candidates
            status = "CONTRADICTED" if known else "UNVERIFIED"
            result.append(check(status, f"Assertion outside verified facts: {asdict(fact)}", span=span, source=fact.source))
    if not contract.get("citations"):
        result.append(check("NOT_APPLICABLE", "No claim citation contract", "citation"))
    return result


def decide(checks):
    statuses = {item["status"] for item in checks}
    if statuses & {"CONTRADICTED", "MISSING"}:
        return "FAIL"
    if "UNVERIFIED" in statuses or "SUPPORTED" not in statuses:
        return "MANUAL_REVIEW"
    return "PASS"
