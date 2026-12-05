"""Replay Query Analysis cases through authenticated, isolated HTTP requests."""

import argparse
import json
from pathlib import Path
from uuid import uuid4

from phase02_support import account, client_for, isolated_data
from run_baseline import HERE, app, await_index, conversation, grade, normalize, turn, upload
from verify_inspector import CODE, COMPOUND, DOC, GPA, latest


BASELINE_IDS = {
    "V2-001", "V2-009", "V2-017", "V2-025", "V2-026", "V2-027", "V2-031",
    "V2-034", "V2-037", "V2-051", "V2-052", "V2-055", "V2-057",
}
CASES = (
    ("compound-fresh", "multipart", COMPOUND, ("3.10", "SB-142"), (), False),
    ("compound-after", "context", COMPOUND, ("3.10", "SB-142"), (), False),
    ("gpa-only", "single", GPA, ("3.10",), ("SB-142",), False),
    ("code-only", "single", CODE, ("SB-142",), ("3.10",), False),
    ("partial", "multipart", "Mã học bổng Sao Bắc và thời hạn đăng ký là gì?",
     ("SB-142",), ("3.10",), False),
    ("ambiguous", "clarification", "Thế còn cái đó?", (), (), True),
)


def run(record):
    baseline = json.loads((HERE / "cases/v2.json").read_text(encoding="utf-8"))
    with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as client:
        account(client, "query-audit", uuid4().hex)
        runtime = {"build": client.get("/api/version").json(), "qwen": "qwen2.5:3b",
                   "embedding": "bge-m3"}
        docs = {name: upload(client, name)["id"] for name in sorted({
            case["fixture"] for case in baseline if case["id"] in BASELINE_IDS and case.get("fixture")
        })}
        docs["06b"] = upload(client, "hoc-bong.md", DOC)["id"]
        runtime["index"] = await_index(client)

        def capture(case_id, group, question, expected, cid, actual, status, checks):
            trace = latest(client, cid)["debug"]
            reply = actual["response"]
            events = trace["events"]
            route = next((event for event in events if event["stage"] == "routing"), {})
            context = next((event for event in events if event["stage"] == "context_result"), {})
            record(case_id, {"category": group, "original_question": question, "expected": expected,
                             "status": status, "checks": checks, "actual": reply,
                             "requirements": route.get("parts", context.get("parts")),
                             "clarification": reply.get("clarification"), "route": route.get("routes"),
                             "evidence": reply.get("evidence"), "sources": reply.get("sources"),
                             "runtime": runtime, "execution": "real", "trace": events,
                             "failure_reason": [key for key, passed in checks.items() if key != "refused" and not passed]
                             if status == "FAIL" else None})
            print(case_id, status, flush=True)

        for case_id, group, question, facts, forbidden, clarify in CASES:
            cid = conversation(client, case_id)
            if case_id == "compound-after":
                turn(client, cid, GPA)
                turn(client, cid, CODE)
            actual = turn(client, cid, question)
            reply = actual["response"]
            answer = normalize(reply.get("answer", ""))
            findings = (reply.get("evidence") or {}).get("findings", [])
            checks = {"http": actual["http"] == 200, "clarification": bool(reply.get("clarification")) == clarify,
                      "facts": all(normalize(fact) in answer for fact in facts),
                      "no_unasked_facts": all(normalize(fact) not in answer for fact in forbidden)}
            if facts:
                checks["sources"] = bool(reply.get("sources"))
            if case_id.startswith("compound-"):
                checks["coverage"] = [row["status"] for row in findings] == ["supported", "supported"]
            elif case_id == "partial":
                checks["coverage"] = [row["status"] for row in findings] == ["supported", "missing"]
            capture(case_id, group, question, {"facts": facts, "forbidden_facts": forbidden,
                    "clarification": clarify}, cid, actual, "PASS" if all(checks.values()) else "FAIL", checks)

        for case in baseline:
            if case["id"] not in BASELINE_IDS:
                continue
            cid = conversation(client, case["id"])
            document_id = docs.get(case["fixture"]) if case.get("attach", True) else None
            if case.get("prior"):
                turn(client, cid, case["prior"], document_id=document_id)
            actual = turn(client, cid, case["question"], case["mode"], document_id)
            status, checks = grade(case, actual)
            capture(case["id"], case["group"], case["question"], case, cid, actual, status, checks)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("before", "after"))
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    data = json.loads(args.output.read_text(encoding="utf-8")) if args.output.is_file() else {}

    def save(case_id, entry):
        row = data.setdefault(case_id, {})
        row[args.phase] = entry
        row[f"{args.phase}_status"] = entry["status"]
        args.output.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    run(save)
