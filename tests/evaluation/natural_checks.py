"""Conservative live-response adapter for the frozen structured evaluator."""

from decimal import Decimal
import re

from app.services.conversation_context import evidence_questions
from fact_checks import check, clauses, decide, normalize


HEADINGS = re.compile(r"\[Memory\]|\[Kiến thức chung Qwen\]|Nguồn cho vế \d+", re.I)
RESULT = re.compile(r"(tổng|chênh lệch):\s*(\d+(?:[.,]\d+)?)\s*(.+)", re.I)


def text_key(text):
    return normalize(text).strip(" -•.!?")


def question_headings(question):
    return {text_key(part) for part in [*question.splitlines(), *evidence_questions(question)]
            if part.strip().endswith("?")}


def answer_clauses(answer, question):
    question_parts = question_headings(question)
    return [item for line in answer.splitlines() if not HEADINGS.fullmatch(line.strip())
            and not (line.strip().endswith("?") and text_key(line) in question_parts)
            for item in clauses(line)]


def checked_calculation(ref, statements, source_checks):
    calculation = ref.get("calculation")
    if not calculation or not any(item["status"] == "SUPPORTED" for item in source_checks):
        return None
    expected = calculation["result"]
    expected_label = "tổng" if calculation["operator"] == "+" else "chênh lệch"
    expected_unit = text_key(expected.get("unit", ""))
    for statement in statements:
        match = RESULT.fullmatch(text_key(statement))
        if not match or match[1] != expected_label or text_key(match[3]) != expected_unit:
            continue
        correct = Decimal(match[2].replace(",", ".")) == Decimal(expected["value"].replace(",", "."))
        return statement, correct
    return None


def augment_e2e(ref, row, original):
    """Recognize verbatim fixture assertions and bounded calculation outputs."""
    if row["actual"]["http"] != 200:
        return original
    evaluation = dict(original)
    answer = row["actual"]["response"]["answer"]
    statements = answer_clauses(answer, ref["question"])
    keys = {text_key(item): item for item in statements}
    consumed, replacements = set(), {}
    source_checks = original["source_witness_checks"]
    witnesses = {item["requirement_id"]: item for item in ref["citation_contract"]}
    for fact in ref["required_facts"]:
        rid = fact["requirement_id"]
        witness = witnesses.get(rid)
        if not witness or ref["calculation"]:
            continue
        matched = [keys[text_key(text)] for text in witness["witnesses"] if text_key(text) in keys]
        if len(matched) == len(witness["witnesses"]):
            consumed.update(text_key(item) for item in matched)
            replacements[rid] = check("SUPPORTED", "Candidate states the fixture assertion verbatim",
                                      rid, fact, matched[0], witness["source_id"])
    if calc := checked_calculation(ref, statements, source_checks):
        statement, correct = calc
        expected = ref["calculation"]["result"]
        rid = expected["requirement_id"]
        consumed.add(text_key(statement))
        consumed.update(text_key(text) for item in witnesses.values() for text in item["witnesses"])
        replacements[rid] = check("SUPPORTED" if correct else "CONTRADICTED",
                                  "Displayed result compared with the frozen arithmetic and verified operands",
                                  rid, expected, statement)
    elif not ref.get("calculation") and len(ref["required_facts"]) > 1 and any(
        text_key(item) == "không đủ thông tin trong tài liệu để trả lời câu hỏi này" for item in statements
    ):
        # An explicit per-part abstention is a missing requirement, even when another part succeeded.
        for fact in ref["required_facts"]:
            rid = fact["requirement_id"]
            if rid not in replacements and rid in witnesses:
                replacements[rid] = check("MISSING", "Candidate explicitly abstains on a required part", rid, fact)
        if replacements:
            consumed.add("không đủ thông tin trong tài liệu để trả lời câu hỏi này")
    headings = {text_key(item) for item in answer.splitlines() if HEADINGS.fullmatch(item.strip())}
    echoed = question_headings(ref["question"])
    checks = []
    for item in original["fact_checks"]:
        if item["requirement_id"] in replacements and item["expected_fact"]:
            # Preserve independently verified contradictions from the original evaluator.
            if item["status"] == "CONTRADICTED":
                replacements[item["requirement_id"]] = item
            continue
        if item["reason"] == "Unsupported candidate clause" and text_key(item["candidate_span"]) in (
            consumed | headings | echoed
        ):
            continue
        checks.append(item)
    checks.extend(replacements.values())
    supported = {item["requirement_id"] for item in checks
                 if item["expected_fact"] and item["status"] == "SUPPORTED"}
    citations = [item if item["status"] != "SUPPORTED" or item["requirement_id"] in supported else
                 {**item, "status": "UNVERIFIED", "reason": "Candidate claim mapping unavailable"}
                 for item in source_checks]
    outcome = decide(checks + source_checks)
    if ref["review_status"] == "NEEDS_REVIEW" or row["setup_alarms"] and outcome == "PASS":
        outcome = "MANUAL_REVIEW"
    required = {fact["requirement_id"] for fact in ref["required_facts"]}
    counts = {}
    for item in checks:
        if item["requirement_id"] in required and item["expected_fact"]:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
    evaluation.update(new=outcome, fact_checks=checks, citation_checks=citations, required_fact_status=counts)
    if outcome != original["new"]:
        evaluation["disagreement"] = (
            "Bounded natural-response adapter changed the verdict" if outcome != original["legacy"] else None
        )
    return evaluation
