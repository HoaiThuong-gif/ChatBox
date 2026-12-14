"""Assemble final acceptance evidence without rerunning or changing a verdict."""

import argparse
from collections import Counter
import gzip
from hashlib import sha256
import json
from pathlib import Path
import re

from run_e2e import HERE, read_json, write_json


def read_log(path):
    data = path.read_bytes()
    return data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig", errors="replace")


def contract_review(capture, versioning):
    rows = {item["case_id"]: item for item in capture["official"]}
    version_hash = versioning.get("hashes", {}).get("hoc-bong-v2.md")
    output = {}
    for case_id in ("V2-048", "V2-050", "V2-058", "V2-060"):
        row = rows[case_id]
        actual = row["actual"]
        response = actual["response"]
        answer = response.get("answer", "")
        sources = response.get("sources", [])
        was_ok = actual["http"] == 200
        docs = {doc["id"]: doc for doc in row["documents"]}
        if case_id in {"V2-048", "V2-050"}:
            active = [doc for doc in docs.values() if doc["filename"].startswith("hoc-bong")]
            matched = all((doc := docs.get(src["document_id"])) and doc["content_sha256"] == version_hash
                          and doc["revision"] == src["document_revision"]
                          and doc["processing_key"] == src["processing_key"]
                          and doc["filename"] == src["filename"] and "SB-926" in (src.get("quote") or "")
                          for src in sources)
            was_ok = was_ok and bool(sources) and matched and "SB-926" in answer and "SB-142" not in answer
            if case_id == "V2-048":
                was_ok = was_ok and versioning["canonical_048"] and not response["cache_kind"] and all(
                    src["document_id"] == actual["selected_document_id"] for src in sources)
                classification = "HISTORICAL_CONTRACT_MISMATCH"
            else:
                was_ok = was_ok and len(active) == 2 and all(doc["content_sha256"] == version_hash for doc in active)
                was_ok = was_ok and not actual["selected_document_id"] and any(src["document_revision"] == 2 for src in sources)
                classification = "CURRENT_VERSION_CONSENSUS"
        elif case_id == "V2-058":
            events = actual.get("trace", {}).get("debug", {}).get("events", [])
            was_ok = was_ok and answer.strip() == "5." and not sources and row["prior"] is None and any(
                item.get("method") == "literal_decimal" and item.get("result") == "5." for item in events)
            classification = "DETERMINISTIC_ARITHMETIC"
        else:
            was_ok = was_ok and all(item in answer for item in ("[Memory]", "[Kiến thức chung Qwen]", "TM-640"))
            was_ok = was_ok and bool(re.search(r"\b(?:Tokyo|Tôkyô)\b", answer, re.I))
            was_ok = was_ok and response["answer_origin"] == "mixed" and len(sources) == 1 and all(
                src["filename"] == "y-te.md" and "TM-640" in (src.get("quote") or "") for src in sources)
            classification = "MIXED_PROVENANCE_SUPPORTED"
        output[case_id] = {"historical": row["evaluation"]["legacy"], "new": row["evaluation"]["new"],
                           "assessment": classification if was_ok else "NOT_CONFIRMED",
                           "contract": "PASS" if was_ok else "MANUAL_REVIEW",
                           "ai_assisted": "PASS" if was_ok else "MANUAL_REVIEW", "human": None,
                           "actual_answer": answer, "citations": sources}
    return output


def final_evidence(scratch, output):
    capture = read_json(scratch / "capture.json")
    exits = dict(line.split("\t", 1) for line in read_log(scratch / "exit.tsv").splitlines())
    out = {"e2e": capture, "suite_exit_codes": exits, "evidence": {}}
    for path in sorted(scratch.glob("*.json")):
        if path.stem in ("capture", "benchmark", "hashes"):
            continue
        out["evidence"][path.stem] = read_json(path)
    out["suite_logs"] = {path.stem: read_log(path) for path in sorted(scratch.glob("*.log")) if
                         exits.get(path.stem) != "0" or path.stem in ("unit", "eval-unit", "benchmark")}
    out["contract_review"] = contract_review(capture, out["evidence"].get("versioning", {}))
    priority = {"V2-028", "V2-030", "V2-036", "V2-043"}
    out["production_fix_stability"] = {
        case: dict(Counter(row["evaluation"]["legacy"] for row in capture["stability"] if row["case_id"] == case))
        for case in sorted(priority)
    }
    hashes = json.loads(read_log(scratch / "hashes.json"))
    out["input_hashes"] = hashes
    out["changed_preexisting_inputs"] = [
        row["Path"] for row in hashes if not Path(row["Path"]).is_file()
        or sha256(Path(row["Path"]).read_bytes()).hexdigest().casefold() != row["Hash"].casefold()
    ]
    if (scratch / "benchmark.json").exists():
        raw = (scratch / "benchmark.json").read_bytes()
        benchmark = json.loads(raw)
        archive = output.with_name("final-benchmark.json.gz")
        archive.write_bytes(gzip.compress(raw, compresslevel=6, mtime=0))
        out["benchmark"] = {key: value for key, value in benchmark.items()
                            if key not in {"warm", "cache_readiness", "readiness", "workloads", "isolated_latency"}}
        out["benchmark"]["archive"] = {"filename": archive.name, "sha256": sha256(archive.read_bytes()).hexdigest()}
        out["benchmark"]["cache_readiness"] = dict(Counter(row["verdict"] for row in benchmark.get("cache_readiness", [])))
        out["benchmark"]["workloads"] = {
            name: {width: {**{k: v for k, v in record.items() if k != "groups"},
                           "groups": {kind: group["stats"] for kind, group in record["groups"].items()}}
                   for width, record in levels.items()}
            for name, levels in benchmark["workloads"].items()
        }
        out["benchmark"]["isolated_latency"] = {
            key: {k: v for k, v in record.items() if k != "rows"}
            for key, record in benchmark["isolated_latency"].items()
        }
    write_json(output, out)
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scratch", type=Path)
    parser.add_argument("--output", type=Path, default=HERE / "review/final-revalidation.json")
    args = parser.parse_args()
    evidence = final_evidence(args.scratch, args.output)
    print({key: value["contract"] for key, value in evidence["contract_review"].items()})
