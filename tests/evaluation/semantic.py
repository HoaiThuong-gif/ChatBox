"""Offline answer similarity using the existing Ollama client."""

import hashlib
import math

from app.services.semantic_search import EmbeddingError, OllamaEmbedding


DIMENSION = 1024
PREPROCESSING = "verbatim-utf8-v1"


def unit_vector(vector):
    if len(vector) != DIMENSION or not all(
        isinstance(value, (int, float)) and math.isfinite(value) for value in vector
    ):
        raise EmbeddingError("Invalid embedding dimension or component")
    norm = math.hypot(*vector)
    if not math.isfinite(norm) or norm == 0:
        raise EmbeddingError("Invalid embedding norm")
    return tuple(value / norm for value in vector)


class SemanticEvaluator:
    def __init__(self, service=None):
        self.service = service or OllamaEmbedding("bge-m3")
        self.model = None
        self.cache = {}
        self.errors = {}
        self.calls = 0

    def key(self, text):
        return self.model, PREPROCESSING, hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _embed(self, texts):
        try:
            self.calls += 1
            raw = self.service.embed(texts, timeout=30)
            if len(raw) != len(texts):
                raise EmbeddingError("Unexpected embedding count")
            for text, vector in zip(texts, raw, strict=True):
                try:
                    self.cache[self.key(text)] = unit_vector(vector)
                except (EmbeddingError, TypeError, OverflowError) as error:
                    self.errors[self.key(text)] = str(error)
        except (EmbeddingError, TimeoutError, OSError, ValueError) as error:
            if len(texts) > 1:
                for text in texts:
                    self._embed([text])
            else:
                cause = error.__cause__ or error
                self.errors[self.key(texts[0])] = f"{error} ({cause})"

    def evaluate(self, cases):
        self.errors.clear()
        try:
            self.model = self.service.version()
        except (EmbeddingError, OSError, ValueError) as error:
            self.model = None
            return [self.result(case, str(error)) for case in cases]
        texts = {}
        for case in cases:
            if case["expected_behavior"].get("semantic", True):
                for text, references in self.inputs(case).values():
                    if text.strip() and references and all(ref["text"].strip() for ref in references):
                        for item in [text, *(ref["text"] for ref in references)]:
                            if self.key(item) not in self.cache:
                                texts[item] = None
        pending = list(texts)
        for start in range(0, len(pending), 16):
            self._embed(pending[start:start + 16])
        try:
            if pending and self.service.version() != self.model:
                self.cache.clear()
                self.model = None
                return [self.result(case, "Model identity changed during embedding") for case in cases]
        except (EmbeddingError, OSError, ValueError) as error:
            self.cache.clear()
            self.model = None
            return [self.result(case, f"Cannot verify model identity: {error}") for case in cases]
        return [self.result(case) for case in cases]

    @staticmethod
    def inputs(case):
        inputs = {"answer": (case["candidate_answer"], case["reference_answers"])}
        spans = case.get("requirement_spans", {})
        candidate = case["candidate_answer"]
        for fact in case["required_facts"]:
            requirement = fact["requirement_id"]
            if requirement in case.get("requirement_references", {}):
                span = spans.get(requirement, "")
                inputs[requirement] = (
                    span if span and span in candidate else "",
                    case["requirement_references"][requirement],
                )
        return inputs

    def score(self, text, references, error):
        if error or not text.strip() or not references or any(not ref["text"].strip() for ref in references):
            return {"status": "NOT_EVALUATED", "reason": error or "Missing candidate, trusted span or reference"}
        missing = [item for item in [text, *(ref["text"] for ref in references)]
                   if self.key(item) not in self.cache]
        if missing:
            reasons = dict.fromkeys(self.errors.get(self.key(item), "Embedding unavailable") for item in missing)
            return {"status": "NOT_EVALUATED", "reason": "; ".join(reasons)}
        vector = self.cache[self.key(text)]
        scores = {}
        for ref in references:
            other = self.cache[self.key(ref["text"])]
            cosine = math.fsum(a * b for a, b in zip(vector, other, strict=True))
            if not math.isfinite(cosine) or abs(cosine) > 1 + 1e-12:
                return {"status": "NOT_EVALUATED", "reason": "Invalid cosine"}
            scores[ref["id"]] = max(-1.0, min(1.0, cosine))
        best = max(scores, key=scores.get)
        return {"status": "EVALUATED", "scores": scores, "best_reference_id": best, "cosine": scores[best]}

    def result(self, case, error=None):
        if not case["expected_behavior"].get("semantic", True):
            return {"status": "NOT_APPLICABLE", "reason": "Behavior contract opts out"}
        inputs = self.inputs(case)
        result = self.score(*inputs.pop("answer"), error)
        ids = [fact["requirement_id"] for fact in case["required_facts"]]
        if len(ids) > 1 or inputs:
            result["requirements"] = {
                key: self.score(*inputs[key], error) if key in inputs
                else {"status": "NOT_EVALUATED", "reason": "No trusted requirement mapping"}
                for key in ids
            }
        return result
