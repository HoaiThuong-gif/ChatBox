import json
from pathlib import Path

from app.services.document_service import search_terms

PROFILE_PATH = Path(__file__).with_name("source_relevance_profile.json")
PROFILE = json.loads(PROFILE_PATH.read_text(encoding="utf-8")) if PROFILE_PATH.is_file() else {}


def signals(question: str, row: dict) -> dict:
    terms = search_terms(question)
    text_terms = search_terms(row["text"])
    overlap = len(terms & text_terms) / max(1, len(terms))
    score = row.get("rrf")
    semantic = row.get("similarity")
    if score is None or semantic is None:
        return {"coverage": overlap, "rrf": score, "semantic": semantic, "agreement": None}
    lexical = row.get("lexical_rank")
    return {"coverage": overlap, "rrf": score, "semantic": semantic,
            "agreement": (overlap + semantic + min(score * 8, 1) + (1 / lexical if lexical else 0)) / 4}


def classify(values: dict, profile: dict) -> str:
    rules = profile.get("rules", {})
    value = values.get(profile.get("feature"))
    if value is None:
        return "undetermined"
    for label, limits in rules.items():
        if limits[0] <= value <= limits[1]:
            return label
    return "undetermined"


def relevance_for(question: str, sources: list, rows: list[dict], model_version: str | None) -> str:
    if PROFILE.get("model_version") != model_version or not sources:
        return "undetermined"
    by_excerpt = {(row["memory_id"], row["text"]): row for row in rows}
    labels = set()
    for source in sources:
        row = by_excerpt.get((source.memory_id, source.excerpt))
        if not row or row.get("similarity") is None or row.get("rrf") is None:
            return "undetermined"
        labels.add(classify(signals(question, row), PROFILE))
    return labels.pop() if len(labels) == 1 else "undetermined"
