"""Validate, calibrate and run the offline ChatBox evaluation."""

import argparse
from collections import Counter
import json
from pathlib import Path
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.services.semantic_search import EmbeddingError
from dataset import SPLIT_SEED, digest, load
from fact_checks import decide, evaluate_facts
from metrics import calibrate, cosine_verdict, distribution, summarize
from semantic import DIMENSION, PREPROCESSING, SemanticEvaluator

VERSION = "10B.2-v1"
METHODS = ("legacy", "cosine_only", "structured", "combined")


def policy_identity():
    return {name: digest(Path(__file__).with_name(name).read_bytes())
            for name in ("schema.json", "dataset.py", "semantic.py", "fact_checks.py", "metrics.py", "run_semantic.py")}


def write_json(path, result):
    path.write_bytes((json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def legacy(case):
    if "legacy" not in case:
        return "NOT_APPLICABLE"
    sys.path.insert(0, str(ROOT / "tests" / "baseline"))
    try:
        from run_baseline import grade
    finally:
        sys.path.pop(0)
    payload = case.get("candidate_payload", {})
    sources = [{"filename": item["source_id"], "excerpt": item["excerpt"]}
               for item in payload.get("citations", [])]
    return grade(case["legacy"], {"http": 200, "response": {"answer": case["candidate_answer"],
                 "sources": sources, "answer_origin": payload.get("answer_origin")}})[0]


def smoke():
    evaluator = SemanticEvaluator()
    reference = {"id": "r", "text": "Kho Bạch có 23 kệ."}
    cases = [{"candidate_answer": candidate, "reference_answers": [reference],
              "required_facts": [], "expected_behavior": {}}
             for candidate in (reference["text"], "Có 23 kệ trong kho Bạch.", "Đường băng vừa được sơn lại.")]
    results = evaluator.evaluate(cases)
    if any(item["status"] != "EVALUATED" for item in results):
        raise RuntimeError(f"Live embedding smoke failed: {results}")
    exact, paraphrase, unrelated = (item["cosine"] for item in results)
    if not (abs(exact - 1) <= 1e-12 and paraphrase > unrelated):
        raise RuntimeError(f"Live score sanity checks failed: {results}")
    return {"model": evaluator.model, "dimension": DIMENSION, "results": results}


def semantic_target(case):
    label = case["expected_semantic_label"]
    if label == "not_applicable" or case["expected_correctness_label"] == "ambiguous":
        return "ambiguous"
    return "correct" if label == "equivalent" else "incorrect"


def diagnostics(rows, target):
    measured = [row for row in rows if row["semantic"]["status"] == "EVALUATED"]
    return {
        "by_label": {label: distribution([row["semantic"]["cosine"] for row in measured
                     if row[target] == label]) for label in sorted({row[target] for row in rows})},
        "incorrect_high": [compact(row) for row in sorted(
            (row for row in measured if row[target] in {"incorrect", "partial", "different"}),
            key=lambda row: -row["semantic"]["cosine"])[:5]],
        "correct_low": [compact(row) for row in sorted(
            (row for row in measured if row[target] in {"correct", "equivalent"}),
            key=lambda row: row["semantic"]["cosine"])[:5]],
    }


def compact(row):
    return {key: row[key] for key in ("case_id", "candidate_answer", "variant_type",
                                     "expected_correctness_label", "expected_semantic_label", "semantic")}


def compare(rows):
    def metrics(items):
        return {method: summarize([(row["expected_correctness_label"], row["verdicts"][method])
                                  for row in items]) for method in METHODS}
    common = [row for row in rows if row["expected_correctness_label"] != "ambiguous" and all(
        row["verdicts"][method] not in {"NOT_APPLICABLE", "NOT_EVALUATED"} for method in METHODS
    )]
    return {"all": metrics(rows), "common_eligible": len(common), "common": metrics(common)}


def evaluate(command, cases, hashes, policy):
    started = perf_counter()
    evaluator = SemanticEvaluator()
    model = evaluator.service
    try:
        ollama = model.request("/version", timeout=3).get("version")
    except EmbeddingError:
        ollama = None
    identity = policy_identity()
    if policy and (policy["dataset_hashes"] != hashes or policy["implementation"] != identity
                   or policy["preprocessing"] != PREPROCESSING or policy["evaluator"] != VERSION):
        raise ValueError("Policy does not match the frozen datasets or implementation")
    if policy and model.version() != policy["model"]:
        raise ValueError("Model digest differs from calibration policy")
    semantic = evaluator.evaluate(cases)
    if policy and evaluator.model != policy["model"]:
        raise ValueError("Model identity could not be verified during held-out embedding")
    rows = []
    for case, score in zip(cases, semantic, strict=True):
        checks = evaluate_facts(case)
        verdict = decide(checks)
        rows.append({**compact({**case, "semantic": score}), "checks": checks,
                     "verdicts": {"legacy": legacy(case), "structured": verdict, "combined": verdict}})
    if command == "calibrate":
        applicable = [(case, result["cosine"]) for case, result in zip(cases, semantic, strict=True)
                      if result["status"] == "EVALUATED" and case["expected_correctness_label"] != "ambiguous"]
        policy = {
            "dataset_hashes": hashes, "implementation": identity, "evaluator": VERSION,
            "preprocessing": PREPROCESSING, "model": evaluator.model, "dimension": DIMENSION,
            "split_seed": SPLIT_SEED,
            "decision": "Structured checks only; semantic scores are diagnostic",
            "correctness": calibrate([(case["expected_correctness_label"], score) for case, score in applicable]),
            "semantic_equivalence": calibrate([(semantic_target(case), score) for case, score in applicable
                                                if semantic_target(case) != "ambiguous"]),
            "semantic_binary_mapping": "equivalent positive; partial and different negative; not_applicable and ambiguous excluded",
        }
    for row in rows:
        row["verdicts"]["cosine_only"] = cosine_verdict(row["semantic"], policy["correctness"]["threshold"])
    equivalence = summarize([(semantic_target(case), cosine_verdict(row["semantic"],
                             policy["semantic_equivalence"]["threshold"]))
                             for case, row in zip(cases, rows, strict=True)])
    report = {
        "mode": command, "runtime_seconds": round(perf_counter() - started, 3),
        "environment": {"ollama": ollama, "python": sys.version.split()[0], "embedding_calls": evaluator.calls},
        "policy": policy, "semantic_status": dict(Counter(row["semantic"]["status"] for row in rows)),
        "semantic_diagnostics": {key: diagnostics(rows, key) for key in
                                 ("expected_correctness_label", "expected_semantic_label")},
        "equivalence_baseline": equivalence, "comparison": compare(rows),
        "exceptions": [
            {"case_id": row["case_id"], "variant_type": row["variant_type"],
             "label": row["expected_correctness_label"], "method": method, "verdict": verdict}
            for row in rows for method, verdict in row["verdicts"].items()
            if verdict == "MANUAL_REVIEW" or (
                row["expected_correctness_label"], verdict) in {("correct", "FAIL"), ("incorrect", "PASS")}
        ],
    }
    return report, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "smoke", "calibrate", "held-out"))
    parser.add_argument("--policy", type=Path, help="Calibration output or held-out policy input")
    parser.add_argument("--output", type=Path, help="Optional detailed JSON, or JSONL for per-case records")
    args = parser.parse_args()
    if args.command in {"calibrate", "held-out"} and not args.policy:
        parser.error("--policy is required for calibration and held-out evaluation")
    if args.command == "calibrate" and args.policy.exists():
        parser.error("Use a new policy path; an existing frozen policy will not be overwritten")
    rows = []
    if args.command == "smoke":
        report = smoke()
    else:
        splits, hashes, stats = load()
        if args.command == "validate":
            report = {"hashes": hashes, "split_seed": SPLIT_SEED, "dataset": stats}
        else:
            policy = json.loads(args.policy.read_text(encoding="utf-8")) if args.command == "held-out" else None
            split = "held_out" if policy else "calibration"
            report, rows = evaluate(args.command, splits[split], hashes, policy)
            if args.command == "calibrate":
                if report["semantic_status"].get("NOT_EVALUATED"):
                    raise RuntimeError("Calibration incomplete due to unavailable semantic scores")
                write_json(args.policy, report["policy"])
    if args.output:
        if args.output.suffix.lower() == ".jsonl":
            args.output.write_bytes("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode("utf-8"))
        else:
            write_json(args.output, {**report, "cases": rows})
    print(json.dumps(report, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
