"""Replay unchanged Phase 01 cases with authenticated Phase 02 requests."""

import argparse
from collections import Counter
import json
from pathlib import Path
from uuid import uuid4

from run_baseline import (BASELINE_VERSION, HERE, ROOT, app, await_index, conversation, demo_cases, durations, grade, turn, upload,
                          version_fixture)
from run_recovered import RECOVERED, replay
from app.repositories.memory_repository import MemoryRepository
from app.services.document_service import search_terms

from phase02_support import account, client_for, isolated_data


def run(output, recovered_output=None):
    cases = json.loads((HERE / "cases/v2.json").read_text(encoding="utf-8"))
    demos = list(demo_cases())
    history = ROOT / "BASELINE_V2_RESULTS.json"
    previous_by_id = {}
    if history.is_file():
        previous = json.loads(history.read_text(encoding="utf-8"))
        previous_by_id = {row["case"]["id"]: row for row in previous["cases"]}
        assert all(previous_by_id[case["id"]]["case"] == case for case in [*cases, *demos])
    result = {"baseline_version": BASELINE_VERSION, "cases": [], "version_stages": {}}
    with isolated_data(), client_for(app) as client:
        user = account(client, "baseline", uuid4().hex)
        result["build"] = client.get("/api/version").json()
        docs = {file.name: upload(client, file.name) for file in sorted((HERE / "fixtures").glob("*.md"))
                if not file.name.startswith("hoc-bong")}
        result["initial_search"] = await_index(client)
        demo = ROOT / "demo/phong-may.md"
        upload(client, demo.name, demo.read_bytes())
        demo_conversation = conversation(client, "Demo")
        version_state = {}
        workspace = app.state.accounts.get(user["id"])
        for case in [*cases, *demos]:
            cid = demo_conversation if case["group"] == "demo" else conversation(client, case["id"])
            if stage := case.get("stage"):
                document_id = version_fixture(client, stage, version_state)
                result["version_stages"][stage] = {
                    "upload": version_state.get(stage), "fts": [
                        {"source": row["source"], "text": row["text"], "processing_key": row["processing_key"]}
                        for row in MemoryRepository(workspace.repository).recall(search_terms("GPA mã học bổng Sao Bắc"))[1]
                        if "Sao Bắc" in row["text"]
                    ], "search": workspace.semantic.status(),
                }
            else:
                document_id = docs.get(case["fixture"], {}).get("id") if case.get("attach", True) else None
            prior = turn(client, cid, case["prior"], document_id=document_id) if case.get("prior") else None
            actual = turn(client, cid, case["question"], case["mode"], document_id)
            status, checks = grade(case, actual)
            actual.update(case=case, status=status, checks=checks, prior=prior)
            if previous_by_id:
                actual["previous_status"] = previous_by_id[case["id"]]["status"]
            result["cases"].append(actual)
            print(case["id"], status, flush=True)
        result["final_search"] = workspace.semantic.status()
        if next(row for row in result["cases"] if row["case"]["id"] == "V2-049")["status"] == "FAIL":
            case = next(case for case in cases if case["id"] == "V2-049")
            cid = conversation(client, "V2-049 indexed diagnostic")
            result["v2_049_after_index"] = turn(client, cid, case["question"], case["mode"], version_state["replace"]["id"])
            verdict, checks = grade(case, result["v2_049_after_index"])
            result["v2_049_after_index"].update(status=verdict, checks=checks)
    result["summary"] = dict(Counter(row["status"] for row in result["cases"]))
    if previous_by_id:
        result["transitions"] = dict(Counter(f"{row['previous_status']} -> {row['status']}" for row in result["cases"]))
    result["end_to_end_seconds"] = durations([row["seconds"] for row in result["cases"]])
    output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if recovered_output:
        history = [json.loads(line) for line in (RECOVERED / "cases.jsonl").read_text(encoding="utf-8").splitlines()]
        def scoped_recall():
            # The historical adapter only used app.state.repository for its B40 inspection.
            # Supply it in the test process, with the authenticated owner's repository.
            return app.state.accounts.get(user["id"]).repository

        with isolated_data(), client_for(app) as client:
            user = account(client, "recovered", uuid4().hex)
            app.state.repository = scoped_recall()
            try:
                recovered = [replay(client, case) for case in history]
            finally:
                del app.state.repository
        recovered_output.write_text(json.dumps({"cases": recovered}, ensure_ascii=False, indent=2) + "\n",
                                    encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=ROOT / "PHASE_02_BASELINE_RESULTS.json", type=Path)
    parser.add_argument("--recovered-output", type=Path)
    args = parser.parse_args()
    run(args.output, args.recovered_output)
