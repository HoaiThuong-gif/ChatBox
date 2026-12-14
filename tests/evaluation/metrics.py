"""Report selective decisions and calibrate a diagnostic cosine threshold."""

from collections import Counter
from statistics import mean, median


def distribution(values):
    return ({"n": len(values), "min": min(values), "max": max(values),
             "mean": mean(values), "median": median(values)} if values else {"n": 0})


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def summarize(pairs):
    counts = Counter((label, verdict) for label, verdict in pairs)
    tp, fp = (counts[label, "PASS"] for label in ("correct", "incorrect"))
    fn, tn = (counts[label, "FAIL"] for label in ("correct", "incorrect"))
    outcome = Counter(verdict for _, verdict in pairs)
    eligible = sum(label != "ambiguous" and verdict != "NOT_APPLICABLE" for label, verdict in pairs)
    automatic = tp + fp + fn + tn
    return {"total": len(pairs), "eligible": eligible, "automatic": automatic,
            "ambiguous": sum(label == "ambiguous" for label, _ in pairs),
            "outcomes": dict(outcome),
            "confusion": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
            "precision": ratio(tp, tp + fp), "recall": ratio(tp, tp + fn),
            "f1": ratio(2 * tp, 2 * tp + fp + fn), "fpr": ratio(fp, fp + tn),
            "fnr": ratio(fn, fn + tp), "automatic_accuracy": ratio(tp + tn, automatic),
            "coverage": ratio(automatic, eligible),
            "manual_review_rate": ratio(sum(label != "ambiguous" and verdict == "MANUAL_REVIEW"
                                            for label, verdict in pairs), eligible)}


def cosine_verdict(result, threshold):
    if result["status"] != "EVALUATED":
        return result["status"]
    if threshold is None:
        return "NOT_EVALUATED"
    return "PASS" if result["cosine"] >= threshold else "FAIL"


def calibrate(pairs):
    if {label for label, _ in pairs} != {"correct", "incorrect"}:
        return {"threshold": None, "reason": "Both binary classes require measured scores"}
    candidates = sorted({score for _, score in pairs})
    trials = [
        (threshold, summarize([(label, "PASS" if score >= threshold else "FAIL")
                               for label, score in pairs]))
        for threshold in candidates
    ]
    threshold, metrics = max(trials, key=lambda item: (item[1]["f1"], item[0]))
    return {"threshold": threshold, "metrics": metrics, "trial_count": len(trials),
            "criterion": "Maximum positive-class F1 on calibration; highest threshold breaks ties"}
