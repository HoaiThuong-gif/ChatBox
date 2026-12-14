"""Independently check the held-out confusion matrix from a frozen-policy replay."""

import argparse
from collections import Counter
import json
from pathlib import Path

from run_semantic import cosine_verdict, semantic_target
from dataset import load


def verify(cases, measured, threshold):
    if len(cases) != len(measured):
        raise ValueError("Missing held-out rows")
    matrix = Counter(dict(tp=0, fp=0, tn=0, fn=0))
    eligible = Counter()
    excluded = Counter()
    for case, row in zip(cases, measured, strict=True):
        if (case["case_id"], case["expected_semantic_label"], case["expected_correctness_label"]) != (
                row["case_id"], row["expected_semantic_label"], row["expected_correctness_label"]):
            raise ValueError("Score artifact does not align with the locked dataset")
        language = case["expected_semantic_label"]
        if language == "not_applicable" or row["semantic"]["status"] != "EVALUATED":
            excluded[row["semantic"]["status"] if language != "not_applicable" else "not_applicable"] += 1
            continue
        if case["expected_correctness_label"] == "ambiguous":
            excluded["ambiguous_correctness"] += 1
            continue
        positive = language == "equivalent"
        if semantic_target(case) != ("correct" if positive else "incorrect"):
            raise ValueError("Unexpected frozen label mapping")
        prediction = row["semantic"]["cosine"] >= threshold
        if cosine_verdict(row["semantic"], threshold) != ("PASS" if prediction else "FAIL"):
            raise ValueError("Unexpected frozen threshold comparison")
        eligible["positive" if positive else "negative"] += 1
        matrix["tp" if prediction and positive else "fp" if prediction else "fn" if positive else "tn"] += 1
    tp, fp, tn, fn = (matrix[key] for key in ("tp", "fp", "tn", "fn"))
    if (tp + fn != eligible["positive"] or fp + tn != eligible["negative"]
            or sum(matrix.values()) + sum(excluded.values()) != len(cases)):
        raise ValueError("Confusion matrix does not conserve the evaluation population")
    ratios = {key: a / b if b else None for key, (a, b) in
              {"precision": (tp, tp + fp), "recall": (tp, tp + fn), "f1": (2 * tp, 2 * tp + fp + fn),
               "fpr": (fp, fp + tn), "fnr": (fn, fn + tp)}.items()}
    if any(value is not None and not 0 <= value <= 1 for value in ratios.values()):
        raise ValueError("Invalid binary metric")
    return {"dataset_labels": dict(Counter(case["expected_semantic_label"] for case in cases)),
            "eligible": dict(eligible), "excluded": dict(excluded), "matrix": dict(matrix), **ratios}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("measurements", type=Path)
    args = parser.parse_args()
    splits, hashes, _ = load()
    result = json.loads(args.measurements.read_text(encoding="utf-8"))
    if result["policy"]["dataset_hashes"] != hashes or result["mode"] != "held-out":
        raise ValueError("Measurements are not from the matched held-out dataset")
    verified = verify(splits["held_out"], result["cases"], result["policy"]["semantic_equivalence"]["threshold"])
    if verified["matrix"] != result["equivalence_baseline"]["confusion"]:
        raise ValueError("Independent result differs from the original metric")
    print(json.dumps(verified, indent=2))


if __name__ == "__main__":
    main()
