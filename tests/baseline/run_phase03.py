"""Replay unchanged baseline cases through the Phase 03 publication API."""

import argparse
from collections import Counter
import json
from pathlib import Path
from unittest.mock import patch

import run_phase02
from phase02_support import isolated_data
from run_baseline import ROOT, fixture, version_fixture


def phase03_version_fixture(client, stage, state):
    if stage == "same_name":
        name = "hoc-bong-v1.md"
        response = client.post("/api/documents", data={"independent": "true"},
                               files={"document": (name, fixture("hoc-bong-v2.md"))})
        response.raise_for_status()
        state[stage] = response.json()
        return state[stage]["id"]
    return version_fixture(client, stage, state)


def run(output):
    # Reuse the Phase 02 runner and unchanged grading. Only the same-name
    # fixture setup needs the explicit independent-document choice.
    with isolated_data() as directory:
        recovered = Path(directory) / "recovered.json"
        with patch.object(run_phase02, "version_fixture", phase03_version_fixture):
            run_phase02.run(output, recovered)
        result = json.loads(output.read_text(encoding="utf-8"))
        history = ROOT / "PHASE_02_BASELINE_RESULTS.json"
        if history.is_file():
            previous = json.loads(history.read_text(encoding="utf-8"))
            assert [row["case"] for row in previous["cases"]] == [row["case"] for row in result["cases"]]
            for row, earlier in zip(result["cases"], previous["cases"]):
                row["phase02_status"] = earlier["status"]
            result["transitions_from_phase02"] = dict(Counter(
                f"{row['phase02_status']} -> {row['status']}" for row in result["cases"]
            ))
        result["recovered_cases"] = json.loads(recovered.read_text(encoding="utf-8"))["cases"]
        result["recovered_summary"] = dict(Counter(row["status"] for row in result["recovered_cases"]))
        output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "PHASE_03_BASELINE_RESULTS.json")
    run(parser.parse_args().output)
