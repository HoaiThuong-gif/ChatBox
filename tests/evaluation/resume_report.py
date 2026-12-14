"""Combine saved results only. Original attempts and scorer verdicts stay intact."""
from collections import Counter
from hashlib import sha256
import math
from pathlib import Path
import sys
from final_evidence import final_evidence, read_log
from run_e2e import HERE, read_json, write_json


def audit_table(row):
    table = row["ranking"]
    records = table["backend"]["debug"]["evidence_trace"]["records"]
    results = []
    for item in table["rows"]:
        cells = item["cells"]
        chunk = int(cells[1][0].split(" / ")[0])
        data = {r["stage"]: c for r in records for c in r.get("candidates", [])
                if c.get("chunk_id")==chunk and r["stage"] in ("keyword","semantic","fusion")}
        fused = data["fusion"]
        score = sum(fused.get(k,0) for k in ("keyword_contribution","semantic_contribution","metadata_boost"))
        displayed = item["scores"].get("Điểm cộng metadata")
        results.append(dict(chunk=chunk, score_components=math.isclose(score,fused["rrf"]),
            bm25=float(cells[2][1])==data["keyword"]["bm25"],
            keyword_rank=int(cells[2][0].split(" → ")[1])==data["keyword"]["keyword_rank"],
            cosine=float(cells[3][1])==data["semantic"]["similarity"],
            semantic_rank=int(cells[3][0].split(" → ")[1])==data["semantic"]["semantic_result_rank"],
            rrf=float(cells[4][1])==fused["rrf"],
            fusion_rank=int(cells[4][0].split(" / ")[1].split(" → ")[0])==fused["fusion_rank"],
            metadata_backend=fused["metadata_boost"],metadata_ui=displayed,
            metadata_match=bool(displayed) and float(displayed)==fused["metadata_boost"]))
    return results


def audit_load(benchmark):
    counts = Counter()
    exceptions,cache = [],[]
    for name, levels in benchmark["workloads"].items():
        for width,level in levels.items():
            for kind,group in level["groups"].items():
                for wave in group["waves"]:
                    for row in wave:
                        owner = row["owner"]
                        docs = benchmark["isolation"][owner]["fixture"]["docs"]
                        memory = {v["memory_id"] for v in docs.values()}
                        records = row["trace"]["debug"]["evidence_trace"]["records"]
                        counts["questions"] += 1
                        counts["consistent_revision"] += row["audit"]["consistent"]
                        counts["cache_"+(row["cache_kind"] or "miss")] += 1
                        if row["verdict"] != "PASS":
                            cache.append(dict(workload=name,users=width,owner=owner,kind=kind,
                                start=row["started_at"],verdict=row["verdict"],actual=row["cache_kind"],
                                failed=[k for k,v in row["checks"].items() if not v]))
                        for rec in records:
                            if rec["stage"]=="rule_cache" and (dep:=rec.get("dependencies")):
                                counts["dependencies"]+=1
                                if dep.get("owner")!=owner+1 or dep.get("conversation_id")!=row["conversation"]:
                                    exceptions.append(row["started_at"])
                            if rec["stage"] in ("keyword","semantic","fusion"):
                                for c in rec.get("candidates",[]):
                                    counts[rec["stage"]]+=1
                                    if c.get("memory_id") is not None and c["memory_id"] not in memory:
                                        exceptions.append(row["started_at"])
                                    if c.get("chunk_id") and c["chunk_id"] >> 32 != owner+1:
                                        exceptions.append(row["started_at"])
                            if rec["stage"]=="rule_cache_write" and kind in ("partial","rule"):
                                counts[kind+"_"+rec.get("status","unknown")]+=1
    return dict(counts=counts,scope_exceptions=exceptions,non_pass=cache)


if __name__ == "__main__":
    scratch = Path(sys.argv[1])
    output = HERE/"review/final-revalidation-resume.json"
    initial = HERE/"review/final-revalidation.json"
    if output.exists() or output.with_name("final-benchmark.json.gz").exists():
        raise ValueError("Use a fresh artifact path")
    write_json(scratch/"hashes.json",read_json(initial)["historical_manifest_20261212"])
    out = final_evidence(scratch,output)
    out["evidence"].pop("audit",None)
    screenshot = (scratch/"chrome.png").read_bytes()
    picture = output.with_name("final-inspector.png")
    if picture.exists():
        raise ValueError("Use a fresh screenshot path")
    picture.write_bytes(screenshot)
    out["screenshot"]={"filename":picture.name,"sha256":sha256(screenshot).hexdigest()}
    out["initial_artifact_sha256"]=sha256(initial.read_bytes()).hexdigest()
    out["changed_since_first_run"]=[r["Path"] for r in out["input_hashes"]
        if sha256(Path(r["Path"]).read_bytes()).hexdigest().upper()!=r["current"]]
    out["saved_runner_hashes"]={p.name:sha256(p.read_bytes()).hexdigest() for p in HERE.glob("resume_*.py")}
    out["load_audit"]=audit_load(read_json(scratch/"benchmark.json"))
    out["ui_audit"]={k:[audit_table(row) for row in rows if "ranking" in row]
                     for k,rows in out["evidence"].items() if k.startswith("chrome-ui")}
    out["diagnostics"]={}
    for key in ("fr","diagnostic-live","pdf-control"):
        records=out["evidence"][key]["rows"]
        out["diagnostics"][key]={group:dict(Counter(x["status"] for x in records if x["group"]==group))
                                 for group in dict.fromkeys(r["group"] for r in records)}
    out["suite_logs"].update({p.stem:read_log(p) for p in scratch.glob("*.log") if p.stem in ("validation","chrome-ui")})
    out["diagnostics"]["attributes"] = {
        k:dict(Counter("PASS" if r["passed"] else "FAIL" for r in v["rows"]))
        for k,v in out["evidence"]["attributes"].items()
    }
    direct=out["evidence"]["diagnostic-live"]
    valid_matrix=[r for r in direct["rows"] if r["group"].startswith("matrix-") and r["checks"]["extraction"]]
    valid_matrix+=out["evidence"]["pdf-control"]["rows"]
    out["diagnostics"]["round_trip_matrix"] = {group:dict(Counter(r["status"] for r in valid_matrix
        if r["group"]==group)) for group in sorted({r["group"] for r in valid_matrix})}
    out["diagnostics"]["injection_proposals"] = dict(Counter(
        "PASS" if x["accepted"]==x["expected_accept"] else "FAIL" for x in direct["fault_injection"].values()))
    out["diagnostics"]["classifier"] = dict(Counter(x["status"] for x in direct["classifier"]))
    out["diagnostics"]["metadata_extra"] = dict(Counter(
        "PASS" if x["passed"] else "ORIGIN_MISMATCH" if x["clean"] else "DISCLOSURE"
        for x in direct["additional_metadata"]))
    out["replay"] = {"official":["run_e2e.py capture","run_e2e.py stability --repetitions 5",
        "run_e2e.py score","revalidate_quality.py compare --before review/closure-after.json"],
        "sequential_suites":((scratch/"queue.py").read_text(encoding="utf-8-sig")
            .split('for line in """')[1].split('"""')[0].splitlines()
            if (scratch/"queue.py").is_file() else list(out["suite_exit_codes"])),
        "legend":"b = tests/baseline, e = tests/evaluation, % = suite JSON file, @ = fresh scratch directory",
        "additional":["resume_load.py benchmark.json","resume_browser.py chrome-ui-ready.json",
            "resume_diagnostic.py diagnostic-live.json","resume_diagnostic.py pdf-control.json --pdf-control",
            "resume_attributes.py attributes.json","resume_cold.py cold.json"],
        "notes":"Use the repository root and fresh absolute paths for all outputs, including --result for run_e2e. Run only one suite at a time. Chrome and LibreOffice require process permissions."}
    out["acceptance"] = {
        "verdict":"FAIL","human_validation":False,
        "primary_metrics":"e2e.quality_10b4_summary",
        "attempts":{"fr":"Initial observer captured outer return only. Registration 429 for remaining fixtures.",
                    "diagnostic-live":"Full HTTP observation. Independent workspaces and new conversations.",
                    "pdf-control":"Accented PDF created with validated text round trip.",
                    "browser":"Sandbox startup blocked before DevTools became available.",
                    "chrome-ui":"Timeout before library update for both users. Process exit 0 is not a pass.",
                    "chrome-ui-ready":"Synchronized on library readiness before submission."},
        "issues":[
            {"id":"FR-001","severity":"Medium","evidence":"diagnostic-live.rows[0:5]","cause":"Qwen changed co to có"},
            {"id":"FR-002","severity":"High","evidence":"attributes","cause":"Receipt code accepted for a device-code question"},
            {"id":"FR-003","severity":"Medium","evidence":"attributes.both / reverse","cause":"Inadequate conflict coverage for receipt codes"},
            {"id":"CACHE-001","severity":"Medium","evidence":"load_audit.non_pass","cause":"Two unexplained misses followed by seven exact hits"},
            {"id":"UI-001","severity":"Low","evidence":"ui_audit","cause":"Numeric zero omitted from metadata boost detail"},
            {"id":"ENV-001","status":"Resolved for one binary DOC","evidence":"diagnostic-live.rows[41]"},
            {"id":"PDF-FIXTURE","status":"U+00AD in generated Arial PDF","evidence":"pdf-control"},
            {"id":"V2-048","severity":"Low","evidence":"contract_review","cause":"Historical filename mismatch"},
            {"id":"META-EXTRA","severity":"Medium","evidence":"diagnostic-live.additional_metadata","cause":"2/4 origin mismatches, all 4 clean. Two paths lacked verified quotes before citation policy."},
            {"id":"PERF-001","severity":"Medium","evidence":"benchmark.workloads.grounded.10.groups.multiple","cause":"Long multi-attribute latency under load. No formal SLA."},
            {"id":"REVIEW-059","severity":"Low","evidence":"e2e.stability","cause":"Extra wording requires review on one additional Tokyo response."}
        ]}
    write_json(output,out)
