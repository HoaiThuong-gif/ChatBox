"""Score saved ASGI responses and export a blinded independent-review sample."""

from collections import Counter, defaultdict
from math import ceil

from fact_checks import check, clauses, decide, evaluate_facts, normalize, observed_claims
from metrics import distribution
from run_baseline import grade
from run_e2e import HERE, SIDECAR, file_hash, fixture_path, inputs, read_json, write_json
from semantic import SemanticEvaluator


def verify_citations(ref, row):
    sources = row["actual"]["response"].get("sources", [])
    documents = {item["id"]: item for item in row["documents"]}
    fixtures = {item["id"]: item for item in ref["fixture_refs"]}
    results = []
    for contract in ref["citation_contract"]:
        fixture = fixtures[contract["source_id"]]
        fields = (contract["requirement_id"], contract, None, fixture["id"])
        if not sources:
            results.append(check("MISSING", "No citations were published", *fields))
            continue
        if "revision" not in fixture:
            results.append(check("UNVERIFIED", "Active revision contract is unresolved", *fields))
            continue
        spans = []
        unresolved_identity = False
        for source in sources:
            doc = documents.get(source.get("document_id"))
            if not doc:
                unresolved_identity = True
                continue
            identity = (source.get("filename"), source.get("document_revision"), doc.get("content_sha256"),
                        source.get("processing_key"))
            if identity != (fixture["filename"], fixture["revision"], fixture["sha256"], doc["processing_key"]):
                continue
            if ref["document_contract"] and ref["document_contract"]["selected"] and doc["id"] != row["actual"]["selected_document_id"]:
                continue
            fixture_text = normalize(fixture["text"] if "text" in fixture else
                                     fixture_path(fixture["fixture_file"]).read_text(encoding="utf-8"))
            for text in (source.get("quote"), source.get("excerpt")):
                if text and normalize(text) in fixture_text:
                    spans.append((source.get("chunk_id"), text))
        if all(any(normalize(witness) in normalize(span) for _, span in spans)
               for witness in contract["witnesses"]):
            evidence = {key: text for key, text in spans}
            results.append(check("SUPPORTED", "Published fixture revision and span contain the claim witness",
                                 contract["requirement_id"], contract, evidence, fixture["id"]))
        else:
            status = "UNVERIFIED" if unresolved_identity or spans else "CONTRADICTED"
            results.append(check(status, "Claim witness or published document identity was not established", *fields))
    return results


def cache_status(actual):
    if kind := actual["response"].get("cache_kind"):
        return kind
    trace = (actual.get("trace") or {}).get("debug") or {}
    if any(event.get("stage") == "cache_lookup" for event in trace.get("events", [])):
        return "miss"
    return "no_lookup_recorded"


def scoring_case(ref, row):
    response = row["actual"]["response"]
    return {**ref, "candidate_answer": response.get("answer", ""),
            "candidate_payload": {"answer_origin": response.get("answer_origin")}}


def score_one(case, ref, row, similarity):
    actual = row["actual"]
    legacy, legacy_checks = grade(case, actual)
    body = actual["response"]
    candidate = scoring_case(ref, row)
    checks, citations = [], []
    parsed = [fact for _, fact in observed_claims(candidate, candidate["candidate_answer"]) if fact]
    clauses_count = len(clauses(candidate["candidate_answer"]))
    parser = "full" if parsed and len(parsed) == clauses_count else "partial" if parsed else "none"
    refusal = None
    if actual["http"] != 200:
        checks.append(check("CONTRADICTED", "HTTP request failed", "runtime"))
        citations = [check("UNVERIFIED", "Runtime error produced no scorable payload", item["requirement_id"], item)
                     for item in ref["citation_contract"]]
        checks.extend(check("UNVERIFIED", "Runtime error produced no scorable assertion", fact["requirement_id"], fact)
                      for fact in ref["required_facts"])
    else:
        checks = evaluate_facts(candidate)
        answer = normalize(candidate["candidate_answer"]).rstrip(".!?")
        refusal_text = answer == "không đủ thông tin trong tài liệu để trả lời câu hỏi này"
        is_refusal = body.get("answer_origin") == "insufficient"
        if case["expected_refusal"]:
            if refusal_text and is_refusal and not body.get("sources"):
                # Verify the deterministic abstention contract against raw text, origin and sources.
                checks = [item for item in checks if item["reason"] not in
                          {"Unsupported candidate clause", "Required limitation not established"}]
                checks.append(check("SUPPORTED", "Explicit no-evidence statement with matching origin and no sources",
                                    "behavior", span=candidate["candidate_answer"]))
                refusal = "correct_refusal"
                parser = "full"
            elif not is_refusal or body.get("sources"):
                refusal = "refusal_contract_violation"
                checks.append(check("CONTRADICTED", "Refusal origin or citation contract violated", "behavior"))
            else:
                refusal = "refusal_text_unverified"
        elif refusal_text and is_refusal:
            refusal = "false_refusal"
            checks.append(check("CONTRADICTED", "Explicit abstention although fixture supplies required facts", "behavior"))
            # The complete deterministic response has no claims to inspect.
            requirements = {fact["requirement_id"] for fact in ref["required_facts"]}
            checks = [item for item in checks if item["requirement_id"] not in requirements
                      and item["reason"] != "Unsupported candidate clause"]
            checks.extend(check("MISSING", "Required fact is absent from the explicit abstention",
                                fact["requirement_id"], fact) for fact in ref["required_facts"])
            parser = "full"
        citations = verify_citations(ref, row)
    all_checks = checks + citations
    verdict = decide(all_checks)
    if ref["review_status"] == "NEEDS_REVIEW" and actual["http"] == 200:
        verdict = "MANUAL_REVIEW"
    if row["setup_alarms"] and verdict == "PASS":
        verdict = "MANUAL_REVIEW"
    fact_ids = {fact["requirement_id"] for fact in ref["required_facts"]}
    required = [item for item in checks if item["requirement_id"] in fact_ids and item["expected_fact"]]
    supported_ids = {item["requirement_id"] for item in required if item["status"] == "SUPPORTED"}
    claim_citations = [
        {**item, "status": "UNVERIFIED", "reason": "Source witness verified; candidate claim mapping unavailable"}
        if item["status"] == "SUPPORTED" and item["requirement_id"] not in supported_ids else item
        for item in citations
    ]
    if legacy != verdict:
        if ref["review_status"] == "NEEDS_REVIEW":
            reason = "Open contract requires independent review"
        elif actual["http"] != 200:
            reason = "Runtime error"
        elif verdict == "MANUAL_REVIEW":
            reason = "Structured evaluator could not verify all natural-language assertions or evidence"
        elif refusal:
            reason = refusal
        elif any(cite["status"] in {"MISSING", "CONTRADICTED"} for cite in citations):
            reason = "Claim citation contract failed"
        else:
            reason = "Inspect differing fact rules and recorded check spans"
    else:
        reason = None
    return {"legacy": legacy, "legacy_checks": legacy_checks, "new": verdict, "fact_checks": checks,
            "citation_checks": claim_citations, "source_witness_checks": citations,
            "required_fact_status": dict(Counter(item["status"] for item in required)),
            "semantic": similarity, "parser": parser, "cache": cache_status(actual), "refusal": refusal,
            "disagreement": reason, "human_verdict": None}


def latency(rows):
    values = sorted(row["actual"]["seconds"] for row in rows)
    return {**distribution(values), "p95": values[ceil(len(values) * .95) - 1]} if values else {"n": 0}


def grouped(rows, key, aggregate):
    groups = defaultdict(list)
    for row in rows:
        groups[key(row)].append(row)
    return {key: aggregate(items) for key, items in sorted(groups.items())}


def semantic_stats(rows):
    values = [row["evaluation"]["semantic"]["cosine"] for row in rows
              if row["evaluation"]["semantic"]["status"] == "EVALUATED"]
    return {**distribution(values),
            "statuses": dict(Counter(row["evaluation"]["semantic"]["status"] for row in rows))}


def rates(counts, total):
    automatic = counts["PASS"] + counts["FAIL"]
    return {"counts": dict(counts), "automatic_coverage": automatic / total,
            "pass_rate_all": counts["PASS"] / total,
            "pass_rate_automatic": counts["PASS"] / automatic if automatic else None,
            "manual_review_rate": counts["MANUAL_REVIEW"] / total}


def fact_stats(rows):
    facts, citations, witnesses, additions = Counter(), Counter(), Counter(), Counter()
    for row in rows:
        evaluation = row["evaluation"]
        facts.update(evaluation["required_fact_status"])
        citations.update(item["status"] for item in evaluation["citation_checks"])
        witnesses.update(item["status"] for item in evaluation["source_witness_checks"])
        additions.update(item["status"] for item in evaluation["fact_checks"]
                         if item["requirement_id"] is None and item["status"] in {"UNVERIFIED", "CONTRADICTED"})
    def coverage(items):
        total = sum(items.values())
        determined = items["SUPPORTED"] + items["CONTRADICTED"] + items["MISSING"]
        return {"n": total, "counts": dict(items), "coverage": determined / total if total else None,
                "supported_rate": items["SUPPORTED"] / total if total else None}
    return {"fact": coverage(facts), "citation": coverage(citations), "source_witness": coverage(witnesses),
            "additional_assertions": dict(additions)}


def report(rows):
    transitions = Counter(f"{row['evaluation']['legacy']} → {row['evaluation']['new']}" for row in rows)
    return {
        "n": len(rows), "runtime_errors": sum(row["actual"]["http"] != 200 for row in rows),
        "legacy": rates(Counter(row["evaluation"]["legacy"] for row in rows), len(rows)),
        "new": rates(Counter(row["evaluation"]["new"] for row in rows), len(rows)),
        "agreement": sum(row["evaluation"]["legacy"] == row["evaluation"]["new"] for row in rows),
        "transitions": dict(transitions),
        "disagreements": [{"case_id": row["case_id"], "reason": row["evaluation"]["disagreement"]}
                          for row in rows if row["evaluation"]["disagreement"]],
        "parser": dict(Counter(row["evaluation"]["parser"] for row in rows)),
        "refusal": dict(Counter(row["evaluation"]["refusal"] for row in rows if row["evaluation"]["refusal"])),
        "cache": dict(Counter(row["evaluation"]["cache"] for row in rows)),
        "origin": dict(Counter(row["actual"]["response"].get("answer_origin") for row in rows)),
        "semantic": semantic_stats(rows), **fact_stats(rows),
        "semantic_domain": grouped(rows, lambda row: row["domain"], semantic_stats),
        "semantic_group": grouped(rows, lambda row: row["group"], semantic_stats),
        "semantic_verdict": grouped(rows, lambda row: row["evaluation"]["new"], semantic_stats),
        "latency": latency(rows), "latency_cache": grouped(rows, lambda row: row["evaluation"]["cache"], latency),
        "latency_origin": grouped(rows, lambda row: row["actual"]["response"].get("answer_origin") or "unknown", latency),
        "latency_group": grouped(rows, lambda row: row["group"], latency),
    }


def score_file(path):
    cases, references, _ = inputs()
    by_id = {case["id"]: case for case in cases}
    run = read_json(path)
    if run["environment"]["sidecar_sha256"] != file_hash(SIDECAR):
        raise ValueError("Reference sidecar differs from the locked capture")
    rows = run["official"] + run["stability"]
    evaluator = SemanticEvaluator()
    if evaluator.service.version() != run["environment"]["embedding_version"]:
        raise ValueError("Embedding model differs from the captured runtime")
    scores = evaluator.evaluate([scoring_case(references[row["case_id"]], row) for row in rows])
    for row, similarity in zip(rows, scores, strict=True):
        ref = references[row["case_id"]]
        row["domain"] = ref["domain"]
        row["evaluation"] = score_one(by_id[row["case_id"]], ref, row, similarity)
    run["summary"] = report(run["official"])
    run["stability_summary"] = grouped(run["stability"], lambda row: row["case_id"], report)
    run["scoring_sha256"] = file_hash(HERE / "e2e_scoring.py")
    write_json(path, run)
    print({key: run["summary"][key] for key in ("n", "legacy", "new", "agreement", "parser", "runtime_errors")})


def review_file(path, output):
    _, refs, priority = inputs()
    run = read_json(path)
    rows = {row["case_id"]: row for row in run["official"]}
    selected = dict.fromkeys(priority)
    for group in ("refusal", "demo", "numeric_scope", "multipart", "calculation", "versioning"):
        for row in [item for item in rows.values() if item["group"] == group][:2]:
            selected.setdefault(row["case_id"], None)
    # Give the earliest example in every observed transition a slot, then fill in case order.
    groups = defaultdict(list)
    for row in rows.values():
        evaluation = row["evaluation"]
        groups[evaluation["legacy"], evaluation["new"]].append(row["case_id"])
    for group in groups.values():
        selected.setdefault(group[0], None)
    for group in groups.values():
        for case_id in group:
            if len(selected) < 24:
                selected.setdefault(case_id, None)
    sample = []
    for case_id in list(selected)[:25]:
        row, ref = rows[case_id], refs[case_id]
        response = row["actual"]["response"]
        sample.append({"case_id": case_id, "question": ref["question"], "prior_context": ref["prior_context"],
                       "reference": ref["reference_answers"], "expected_behavior": ref["expected_behavior"],
                       "fixture_excerpts": [{"file": item["fixture_file"], "text":
                                              fixture_path(item["fixture_file"]).read_text(encoding="utf-8")}
                                             for item in ref["fixture_refs"]],
                       "actual_answer": response.get("answer"), "answer_origin": response.get("answer_origin"),
                       "selected_document_id": row["actual"]["selected_document_id"],
                       "citation": response.get("sources", []), "document_contract": ref["document_contract"],
                       "http": row["actual"]["http"], "human_verdict": None, "human_reason": None})
    write_json(output, {"run_id": run["run_id"], "sidecar_sha256": file_hash(SIDECAR),
                        "method": "Priority eight, first two per selected case group, then transition coverage and case order",
                        "human_review_status": "pending", "cases": sample})
