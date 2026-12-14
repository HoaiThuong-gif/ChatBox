"""Load and validate the frozen offline benchmark."""

from collections import Counter
from difflib import SequenceMatcher
import hashlib
import json
from pathlib import Path
import re

from jsonschema import Draft202012Validator

from fact_checks import fact_from_spec, normalize


HERE = Path(__file__).resolve().parent
SPLIT_SEED = "chatbox-10b2-20261212"
SPLITS = ("calibration", "held_out")
PROBE_FACT = re.compile(r"nv-73[123]|tôkyô|tokyo|thang máy [ab]|phòng máy|sách in|nhân viên thử việc", re.I)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def assert_unique(values, message):
    if len(set(values)) != len(values):
        raise ValueError(message)


def validate(cases):
    validator = Draft202012Validator(json.loads((HERE / "schema.json").read_text(encoding="utf-8")))
    groups = {}
    group_contracts = {}
    fact_splits = {}
    signatures = {}
    assert_unique([case["case_id"] for case in cases], "Duplicate case ID")
    assert_unique([normalize(case["candidate_answer"]) for case in cases], "Duplicate normalized candidate")
    for case in cases:
        validator.validate(case)
        group, split = case["reference_group_id"], case["split"]
        if groups.setdefault(group, split) != split:
            raise ValueError(f"Group crosses splits: {group}")
        signature = tuple(normalize(ref["text"]) for ref in case["reference_answers"])
        assert_unique([ref["id"] for ref in case["reference_answers"]], f"Duplicate reference ID: {group}")
        assert_unique([fact["requirement_id"] for fact in case["required_facts"] + case["forbidden_facts"]],
                      f"Duplicate requirement ID: {group}")
        required = {fact_from_spec(case, fact) for fact in case["required_facts"]}
        forbidden = {fact_from_spec(case, fact) for fact in case["forbidden_facts"]}
        facts = {fact_from_spec(case, fact) for fact in case.get("fixture_facts", [])}
        if (required | facts) & forbidden:
            raise ValueError(f"Conflicting required/forbidden fact: {group}")
        contract = (case["domain"], case["question"], signature, required, forbidden,
                    facts, case["expected_behavior"], case["fixture_refs"])
        if group_contracts.setdefault(group, contract) != contract:
            raise ValueError(f"Inconsistent reference group contract: {group}")
        for fact in required | facts:
            identity = (fact.slot[:-1], fact.value, fact.unit, fact.operator, fact.polarity)
            if fact_splits.setdefault(identity, split) != split:
                raise ValueError(f"Canonical fact crosses splits: {identity}")
        if split == "held_out" and (
            case["provenance"] != "new" or any(PROBE_FACT.search(text) for text in (*signature, case["candidate_answer"]))
        ):
            raise ValueError(f"Exploratory content in held-out: {group}")
        if case["expected_behavior"].get("citations") and (
            not case["fixture_refs"] or "candidate_payload" not in case
        ):
            raise ValueError(f"Missing fixture or citation payload: {group}")
        if case["expected_behavior"].get("origin") and "candidate_payload" not in case:
            raise ValueError(f"Missing answer origin payload: {group}")
        signatures.setdefault(group, signature)
    for left, left_refs in signatures.items():
        for right, right_refs in signatures.items():
            if groups[left] == "calibration" and groups[right] == "held_out" and any(
                SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.90 for a in left_refs for b in right_refs
            ):
                raise ValueError(f"Near-duplicate reference across splits: {left}, {right}")
    by_split = {split: [case for case in cases if case["split"] == split] for split in SPLITS}
    for split, items in by_split.items():
        if not {"correct", "incorrect"} <= {case["expected_correctness_label"] for case in items}:
            raise ValueError(f"Missing correctness classes: {split}")
        if not any(case["error_group"] == "hard_negative" for case in items):
            raise ValueError(f"Missing hard negatives: {split}")
    if sum(split == "held_out" for split in groups.values()) < 10:
        raise ValueError("Held-out requires at least 10 independent groups")
    for left in by_split["calibration"]:
        for right in by_split["held_out"]:
            if SequenceMatcher(None, normalize(left["candidate_answer"]),
                               normalize(right["candidate_answer"]), autojunk=False).ratio() >= 0.94:
                raise ValueError(f"Near-duplicate candidate across splits: {left['case_id']}, {right['case_id']}")
    return by_split


def load():
    hashes, cases = {}, []
    for split in SPLITS:
        data = (HERE / "datasets" / f"{split}.jsonl").read_bytes()
        hashes[split] = digest(data)
        for line in data.splitlines():
            case = json.loads(line)
            if case["split"] != split:
                raise ValueError(f"Case in wrong file: {case['case_id']}")
            cases.append(case)
    by_split = validate(cases)
    stats = {split: {
        "groups": len({case["reference_group_id"] for case in items}), "candidates": len(items),
        "domain": dict(Counter(case["domain"] for case in items)),
        "semantic": dict(Counter(case["expected_semantic_label"] for case in items)),
        "correctness": dict(Counter(case["expected_correctness_label"] for case in items)),
    } for split, items in by_split.items()}
    return by_split, hashes, stats
