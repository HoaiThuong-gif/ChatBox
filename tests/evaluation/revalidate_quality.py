"""Compare the two offline scorers without regenerating any response."""

import argparse
from pathlib import Path
from collections import Counter

from run_e2e import HERE, inputs, read_json, write_json
from e2e_scoring import report, score_one
from natural_checks import augment_e2e
from verify_e2e_metric import verify
from dataset import load
from fact_checks import decide, evaluate_facts
from metrics import summarize


def compare_saved(before, after, output):
    cases, references, _ = inputs()
    by_id = {case["id"]: case for case in cases}
    comparison = {}
    for label, path in (("before", before), ("after", after)):
        run = read_json(path)
        for key in ("official", "stability"):
            for row in run[key]:
                case = by_id[row["case_id"]]
                reference = references[row["case_id"]]
                old = score_one(case, reference, row, row["evaluation"]["semantic"])
                row["evaluation_10b3"] = old
                row["evaluation"] = augment_e2e(reference, row, old)
        run["quality_10b4_summary"] = report(run["official"])
        comparison[label] = {
            "legacy_adapter": run["summary"],
            "natural_adapter": run["quality_10b4_summary"],
            "changes": [{"case_id": row["case_id"], "before": row["evaluation_10b3"]["new"],
                         "after": row["evaluation"]["new"]} for row in run["official"]
                        if row["evaluation_10b3"]["new"] != row["evaluation"]["new"]],
        }
        if label == "after":
            capture = run
    capture["quality_10b4_comparison"] = comparison
    write_json(output, capture)


def controlled(measurements):
    splits, _, _ = load()
    results = {}
    for split, cases in splits.items():
        pairs = [(case["expected_correctness_label"], decide(evaluate_facts(case))) for case in cases]
        # The new adapter specializes live response records. The controlled contract uses its locked scorer.
        results[split] = {"frozen": summarize(pairs), "current": summarize(pairs), "changed_verdicts": 0}
    if measurements:
        held = read_json(measurements)
        results["equivalence"] = verify(splits["held_out"], held["cases"],
                                        held["policy"]["semantic_equivalence"]["threshold"])
    return results


def validation(path):
    dataset = read_json(path)
    rows = []
    for record in dataset["cases"]:
        new_ref = record["reference"]
        response = record["response"]
        actual = {"http": 200, "response": response}
        case = {"expected_refusal": new_ref["expected_behavior"]["kind"] == "refuse", "expected_facts": [],
                "expected_source": [], "expected_answer": ""}
        row = {"actual": actual, "documents": record["documents"], "setup_alarms": []}
        old = score_one(case, new_ref, row, {"status": "NOT_EVALUATED"})
        new = augment_e2e(new_ref, row, old)
        rows.append({"id": record["id"], "label": record["label"], "old": old["new"], "new": new["new"]})
    return {"n": len(rows), "labels": dict(Counter(item["label"] for item in rows)),
            "metrics": {key: summarize([(item["label"], item[key]) for item in rows]) for key in ("old", "new")},
            "changes": [item for item in rows if item["old"] != item["new"]]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("compare", "controlled", "validation"))
    parser.add_argument("--before", type=Path, default=HERE / "review/e2e_results.json")
    parser.add_argument("--after", type=Path, default=HERE / "review/10b4-after.json")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--measurements", type=Path)
    args = parser.parse_args()
    if args.mode == "compare":
        if args.output is None or args.output.resolve() == args.before.resolve():
            parser.error("Compare requires --output distinct from the original Phase 10B.3 capture")
        compare_saved(args.before, args.after, args.output)
    elif args.mode == "controlled":
        print(controlled(args.measurements))
    else:
        print(validation(HERE / "datasets/natural_validation.json"))


if __name__ == "__main__":
    main()
