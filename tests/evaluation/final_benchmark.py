"""Sequential benchmark cohorts on real loopback HTTP and synthetic accounts."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import ctypes
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import platform
import re
from statistics import mean, median
import subprocess
from threading import Barrier, Event, Thread
from time import perf_counter
from uuid import uuid4

import httpx

from run_e2e import HERE, api, environment, wait_ready, write_json
from phase02_support import CSRF, account
from run_baseline import contains, conversation, normalize, upload
from verify_inspector import latest
from verify_phase10a_final import live_server, rule


SINGLE = "Máy chủ NL-741 có bao nhiêu RAM?"
MULTI = "Cho biết RAM và thời gian bảo hành của NL-741."
PARTS = "Máy chủ NL-741 có bao nhiêu RAM?\nThời gian bảo hành của NL-741 là bao lâu?"
CALC = "Phí chuyển khoản quốc tế và nội bộ của quỹ Kim Dung chênh lệch bao nhiêu?"
CONFLICT = "Máy chủ NL-741 có bao nhiêu lõi CPU?"
MIXED = "Theo tài liệu, mã đặt lịch Thanh Mai là gì?\nThủ đô của Nhật Bản là gì?"
GENERAL = "Thủ đô của Nhật Bản là gì?"
REFUSAL = "Mã hộ chiếu của cán bộ quầy 12 ở Ngọc Lam là gì?"
WORKLOADS = {
    "mixed": ("exact", "semantic", "general", "single", "multiple", "rule", "mixed"),
    "grounded": ("single", "multiple", "multipart", "calculation", "conflict", "partial"),
}
ISOLATED = ("general", "single", "multiple", "multipart", "calculation", "refusal",
            "rule", "partial", "metadata", "exact", "semantic")


def stamp():
    return datetime.now(timezone.utc).isoformat()


def command(*args):
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=10)
        return {"exit": proc.returncode, "stdout": proc.stdout.strip(), "stderr": proc.stderr.strip()}
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"error": str(error)}


class MemoryStatus(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                ("available", ctypes.c_ulonglong), ("page_total", ctypes.c_ulonglong),
                ("page_available", ctypes.c_ulonglong), ("virtual_total", ctypes.c_ulonglong),
                ("virtual_available", ctypes.c_ulonglong), ("extended", ctypes.c_ulonglong)]


def host_snapshot():
    result = {"at": stamp()}
    if os.name == "nt":
        status = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            result.update(ram_total_bytes=status.total, ram_available_bytes=status.available,
                          ram_used_bytes=status.total - status.available)
        times = [ctypes.c_ulonglong() for _ in range(3)]
        if ctypes.windll.kernel32.GetSystemTimes(*(ctypes.byref(item) for item in times)):
            result["cpu_ticks"] = [item.value for item in times]
    gpu = command("nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total",
                  "--format=csv,noheader,nounits")
    if gpu.get("exit") == 0:
        result["gpus"] = [
            {"name": fields[0], "utilization_pct": int(fields[1]), "used_mib": int(fields[2]),
             "total_mib": int(fields[3])}
            for row in gpu["stdout"].splitlines() if len(fields := row.split(", ")) == 4
            and all(value.isdigit() for value in fields[1:])
        ]
    else:
        result["gpu_error"] = gpu
    return result


@contextmanager
def sample_resources(label):
    readings = []
    stop = Event()

    def sample():
        previous = None
        while not stop.is_set():
            data = host_snapshot()
            if (ticks := data.pop("cpu_ticks", None)) and previous:
                idle, kernel, user = [a - b for a, b in zip(ticks, previous, strict=True)]
                if kernel + user:
                    data["cpu_utilization_pct"] = round(100 * (kernel + user - idle) / (kernel + user), 2)
            previous = ticks
            readings.append(data)
            stop.wait(1.5)

    record = {"label": label, "models_before": command("ollama", "ps"), "samples": readings}
    worker = Thread(target=sample)
    worker.start()
    try:
        yield record
    finally:
        stop.set()
        worker.join()
        record["models_after"] = command("ollama", "ps")
        numeric = ("cpu_utilization_pct", "ram_used_bytes", "ram_available_bytes")
        record["peaks"] = {f"max_{key}": max(row[key] for row in readings if key in row)
                           for key in numeric if any(key in row for row in readings)}
        if any("ram_available_bytes" in row for row in readings):
            record["peaks"]["min_ram_available_bytes"] = min(
                row["ram_available_bytes"] for row in readings if "ram_available_bytes" in row
            )
        gpus = [gpu for row in readings for gpu in row.get("gpus", [])]
        if gpus:
            record["peaks"].update(max_gpu_utilization_pct=max(g["utilization_pct"] for g in gpus),
                                   max_vram_used_mib=max(g["used_mib"] for g in gpus))


@dataclass
class Owner:
    index: int
    client: httpx.Client
    facts: dict
    docs: dict
    cache_cid: int
    rule_cid: int
    rule_id: int
    metadata_cid: int
    metadata_rule_id: int
    foreign_canaries: set[str] = field(default_factory=set)


def make_owner(index, client):
    account(client, f"accept-{index}-{uuid4().hex[:6]}", uuid4().hex)
    f = {"ram": f"{48 + index * 4} GB", "warranty": f"{13 + index} tháng",
         "cpu_a": f"{31 + index * 2} lõi", "cpu_b": f"{32 + index * 2} lõi",
         "code": f"ACCEPT-{9410 + index}", "international": f"{101 + index * 20} nghìn đồng",
         "internal": f"{11 + index} nghìn đồng", "difference": f"{90 + index * 19} nghìn đồng",
         "capacity": f"{140 + index} học viên", "tuition": f"{380 + index} nghìn đồng"}
    rows = {
        "Dữ liệu.md": (f"# Thiết bị\n\nMáy chủ NL-741 có RAM {f['ram']}.\n\n"
                       f"Máy chủ NL-741 có bảo hành {f['warranty']}.\n\n"
                       f"Máy chủ NL-741 có CPU {f['cpu_a']}."),
        "Đối chiếu.md": f"Máy chủ NL-741 có CPU {f['cpu_b']}.",
        "Giao dịch.md": (f"Phí chuyển khoản quốc tế của quỹ Kim Dung là {f['international']}.\n\n"
                         f"Phí chuyển khoản nội bộ của quỹ Kim Dung là {f['internal']}."),
        "Lịch hẹn.md": f"Mã đặt lịch của phòng khám Thanh Mai là {f['code']}.",
        "Hải Yến.md": (f"Chỉ tiêu Hải Yến là {f['capacity']}.\n\n"
                       f"Học phí Hải Yến là {f['tuition']}."),
    }
    docs = {}
    for name, content in rows.items():
        doc = upload(client, name, content.encode())
        docs[doc["id"]] = {**doc, "text": content, "filename": name}
    cache_cid = conversation(client, "Acceptance cache")
    rule_cid = conversation(client, "Acceptance rule")
    active = rule(client, "RAM", rule_cid)
    metadata_cid = conversation(client, "Acceptance metadata")
    metadata_rule = rule(client, "học phí", metadata_cid)
    return Owner(index, client, f, docs, cache_cid, rule_cid, active["id"], metadata_cid, metadata_rule["id"])


def request_spec(owner, kind, cid=None):
    question = {"exact": SINGLE, "semantic": f"Cho biết {SINGLE}", "general": GENERAL,
                "single": SINGLE, "multiple": MULTI, "multipart": PARTS, "calculation": CALC,
                "conflict": CONFLICT, "rule": SINGLE, "partial": MULTI,
                "metadata": "Cho biết học phí và số lượng học viên của Hải Yến.", "mixed": MIXED, "refusal": REFUSAL}[kind]
    if cid is None:
        if kind in {"exact", "semantic"}:
            cid = owner.cache_cid
        elif kind in {"rule", "partial"}:
            cid = owner.rule_cid
        elif kind == "metadata":
            cid = owner.metadata_cid
        else:
            cid = conversation(owner.client, f"Acceptance {kind}")
    mode = "normal" if kind == "general" else "auto" if kind == "mixed" else "grounded"
    return cid, question, mode


def check_answer(owner, kind, response, *, expected_cache=None):
    f = owner.facts
    expected = {
        "single": ["ram"], "exact": ["ram"], "semantic": ["ram"],
        "multiple": ["ram", "warranty"], "multipart": ["ram", "warranty"],
        "calculation": ["difference"], "conflict": ["cpu_a", "cpu_b"],
        "rule": [], "partial": ["warranty"], "metadata": ["capacity"], "mixed": ["code"],
        "general": [], "refusal": [],
    }[kind]
    answer = response.get("answer", "")
    sources = response.get("sources", [])
    origin = response.get("answer_origin")
    quotes = [row.get("quote") or "" for row in sources]
    clause_prefix = {
        "ram": "Máy chủ NL-741 có RAM", "warranty": "Máy chủ NL-741 có bảo hành",
        "cpu_a": "Máy chủ NL-741 có CPU", "cpu_b": "Máy chủ NL-741 có CPU",
        "code": "Mã đặt lịch của phòng khám Thanh Mai là",
        "capacity": "Chỉ tiêu Hải Yến là",
        "international": "Phí chuyển khoản quốc tế của quỹ Kim Dung là",
        "internal": "Phí chuyển khoản nội bộ của quỹ Kim Dung là",
    }
    checks = {key: all(contains(answer, f[slot]) for slot in expected) for key in ["required_facts"]}
    checks["nonempty"] = bool(answer.strip())
    checks["cache_status"] = response.get("cache_kind") == expected_cache
    public = json.dumps(response, ensure_ascii=False)
    checks["no_foreign_canary"] = not any(contains(public, value) for value in owner.foreign_canaries)
    checks["owner_provenance"] = all(
        (doc := owner.docs.get(source.get("document_id"))) is not None
        and source.get("document_revision") == doc.get("revision")
        and source.get("filename") == doc["filename"]
        and source.get("processing_key") == doc["processing_key"]
        and bool(quote) and normalize(quote) in normalize(doc["text"])
        and normalize(quote) in normalize(source.get("excerpt") or "")
        for source, quote in zip(sources, quotes, strict=True)
    )
    if kind in {"rule", "partial", "metadata"}:
        forbidden = f["tuition"] if kind == "metadata" else f["ram"]
        checks["no_forbidden_value"] = not contains(public, forbidden)
    if kind in {"general", "mixed"}:
        checks["capital"] = contains(normalize(answer), "Tokyo") or contains(normalize(answer), "Tôkyô")
    if kind in {"rule", "general", "refusal"}:
        expected_origin = {"rule": "system", "general": "qwen", "refusal": "insufficient"}[kind]
        checks["behavior"] = origin == expected_origin and not sources
    else:
        slots = ["international", "internal"] if kind == "calculation" else expected
        checks["claim_citations"] = bool(sources) and all(
            any(contains(quote, f"{clause_prefix[slot]} {f[slot]}") for quote in quotes) for slot in slots
        )
        checks["assertion_format_verified"] = all(contains(answer, f"{clause_prefix[slot]} {f[slot]}") for slot in slots)
        if kind == "conflict":
            findings = (response.get("evidence") or {}).get("findings", [])
            checks["conflict"] = any(x["status"] == "conflict" for x in findings) and len(
                {source["document_id"] for source in sources}) >= 2
        elif kind in {"mixed", "partial", "metadata"}:
            checks["origin"] = origin == "mixed"
            if kind == "mixed":
                checks["mixed_provenance"] = "[Memory]" in answer and "[Kiến thức chung Qwen]" in answer and all(
                    contains(quote, f["code"]) and not contains(quote, "Tokyo") for quote in quotes)
        elif kind == "calculation":
            checks["result_label"] = bool(re.search(r"chênh lệch\s*:\s*" + re.escape(f["difference"]), answer, re.I))
    return checks


def request(owner, kind, spec, gate=None, *, expected_cache=None):
    cid, question, mode = spec
    if gate is not None:
        gate.wait(timeout=20)
    start = perf_counter()
    result = {"owner": owner.index, "conversation": cid, "question": question, "mode": mode,
              "kind": kind, "started_at": stamp(), "start": start, "http": None}
    try:
        posted = owner.client.post(f"/api/conversations/{cid}/turns", data={"question": question, "mode": mode})
        result.update(http=posted.status_code, end=perf_counter())
        result["response"] = posted.json()
    except (httpx.HTTPError, ValueError) as error:
        result.update(end=perf_counter(), error=type(error).__name__, error_detail=str(error))
    result["ended_at"] = stamp()
    result["seconds"] = result["end"] - start
    response = result.get("response", {})
    if result["http"] != 200:
        result["error"] = result.get("error") or f"HTTP_{result['http']}"
    else:
        try:
            result["trace"] = latest(owner.client, cid)
        except (httpx.HTTPError, IndexError, KeyError, ValueError) as error:
            result["trace_error"] = type(error).__name__
    debug = result.get("trace", {}).get("debug", {})
    result["qwen_calls"] = debug.get("qwen_calls")
    result["cache_kind"] = response.get("cache_kind")
    result["origin"] = response.get("answer_origin")
    result["checks"] = check_answer(owner, kind, response, expected_cache=expected_cache) if result["http"] == 200 else {}
    if expected_cache and result["http"] == 200 and "trace" in result:
        records = (debug.get("evidence_trace") or {}).get("records", [])
        result["checks"]["no_fresh_retrieval_on_hit"] = not any(
            row["stage"] in {"retrieval", "keyword", "semantic", "fusion", "shortlist"} for row in records
        )
    unverified = {"assertion_format_verified"}
    result["verdict"] = ("RUNTIME_FAILURE" if result["http"] != 200 or result.get("error") else
                         "FUNCTIONAL_FAILURE" if any(not passed for key, passed in result["checks"].items()
                                                     if key not in unverified) else
                         "EVALUATION_UNCERTAIN" if result.get("trace_error") or not all(result["checks"].values())
                         else "PASS")
    return result


def verify_isolation(owners, warm):
    rows = []
    for index, owner in enumerate(owners):
        client = owner.client
        foreign = owners[(index + 1) % len(owners)]
        foreign_doc = next(iter(foreign.docs.values()))
        foreign_trace = warm[foreign.index].get("trace", {}).get("id")
        foreign_memory = foreign_doc["memory_id"]
        paths = {
            "attachment": f"/api/attachments/{foreign_doc['id']}",
            "document": f"/api/developer/documents/{foreign_doc['id']}",
            "memory": f"/api/memory/{foreign_memory}",
            "history": f"/api/conversations/{foreign.cache_cid}",
        }
        if foreign_trace:
            paths["trace"] = f"/api/developer/turns/{foreign_trace}"
        foreign_chunks = api(foreign.client, f"/api/developer/chunks?memory_id={foreign_memory}")["items"]
        if foreign_chunks:
            chunk_id = foreign_chunks[0].get("chunk_id") or foreign_chunks[0].get("id")
            if chunk_id:
                paths["chunk"] = f"/api/developer/chunks/{chunk_id}"
                paths["embedding"] = f"/api/memory/{foreign_memory}/chunks/{chunk_id}/embedding"
        attempts = {key: client.get(path).status_code for key, path in paths.items()}
        attempts["update"] = client.put(f"/api/documents/{foreign_doc['id']}", files={
            "document": ("isolated.md", b"synthetic denied ownership probe")}).status_code
        attempts["delete"] = client.delete(f"/api/documents/{foreign_doc['id']}").status_code
        attempts["rule_edit"] = client.put(f"/api/rules/{foreign.rule_id}", json={
            "original": "Block RAM", "kind": "block_topic", "value": "RAM", "active": False}).status_code
        listed = {row["id"] for row in api(client, "/api/documents")}
        memory = {row["id"] for row in api(client, "/api/memory")}
        rules = {row["id"] for row in api(client, f"/api/rules?conversation_id={owner.rule_cid}")["dynamic"]}
        caches = api(client, "/api/developer/cache?kind=exact")["items"]
        own_memory = {doc["memory_id"] for doc in owner.docs.values()}
        trace_records = warm[owner.index].get("trace", {}).get("debug", {}).get("evidence_trace", {}).get("records", [])
        trace_scopes = {}
        for stage in ("keyword", "semantic", "fusion"):
            candidates = [candidate for record in trace_records if record["stage"] == stage
                          for candidate in record.get("candidates", [])]
            identifiable = [candidate["memory_id"] for candidate in candidates if candidate.get("memory_id") is not None]
            trace_scopes[stage] = {"candidates": len(candidates), "identifiable": len(identifiable),
                                   "owner_only": all(item in own_memory for item in identifiable)}
        metadata_rules = {row["id"] for row in api(client, f"/api/rules?conversation_id={owner.metadata_cid}")["dynamic"]}
        checks = {"listed_documents": listed == set(owner.docs), "memory": memory == own_memory,
                  "rules": rules == {owner.rule_id} and metadata_rules == {owner.metadata_rule_id},
                  "cache": bool(caches) and
                  all(r["conversation_id"] == owner.cache_cid for r in caches),
                  "own_history": bool(api(client, f"/api/conversations/{owner.cache_cid}")["messages"]),
                  "retrieval_scope": all(row["owner_only"] for row in trace_scopes.values()),
                  "answer_citation": warm[owner.index]["verdict"] == "PASS"}
        rows.append({"owner": index, "foreign_owner": foreign.index, "cross_account": attempts, "trace_scopes": trace_scopes,
                     "checks": checks, "pass": all(checks.values()) and all(code == 404 for code in attempts.values())})
    return rows


def wave(owners, kind):
    specs = [(owner, request_spec(owner, kind)) for owner in owners]
    barrier = Barrier(len(owners))
    expected_cache = kind if kind in {"exact", "semantic"} else None
    with ThreadPoolExecutor(max_workers=len(owners)) as pool:
        tasks = [pool.submit(request, owner, kind, spec, barrier, expected_cache=expected_cache)
                 for owner, spec in specs]
        return [task.result() for task in tasks]


def stats(rows, span):
    latencies = sorted(row["seconds"] for row in rows)
    peak_in_flight = running = 0
    for _, delta in sorted((at, delta) for row in rows
                           for at, delta in ((row["start"], 1), (row["end"], -1))):
        running += delta
        peak_in_flight = max(peak_in_flight, running)
    return {"n": len(rows), "http_success": sum(r["http"] == 200 for r in rows),
            "functional_success": sum(r["verdict"] == "PASS" for r in rows),
            "outcomes": dict(Counter(r["verdict"] for r in rows)),
            "mean": mean(latencies), "median": median(latencies), "max": latencies[-1],
            "p95": latencies[math.ceil(.95 * len(latencies)) - 1], "active_wave_span_seconds": span,
            "peak_in_flight": peak_in_flight,
            "throughput": len(rows) / span, "errors": dict(Counter(r["error"] for r in rows if r.get("error"))),
            "timeouts": sum("timeout" in r.get("error", "").casefold() or r["http"] == 504 for r in rows),
            "qwen_calls": sum(r["qwen_calls"] or 0 for r in rows),
            "trace_missing": sum(r["qwen_calls"] is None for r in rows),
            "origin": dict(Counter(r["origin"] or "unavailable" for r in rows)),
            "cache": dict(Counter(r["cache_kind"] or "miss" for r in rows))}


def wave_span(rows):
    return max(r["end"] for r in rows) - min(r["start"] for r in rows)


def version_owner(owner):
    client = owner.client
    original = f"QA-{5100 + owner.index}"
    replacement = f"QA-{7100 + owner.index}"
    payload = f"Mã hồ sơ tại Trạm Tơ là {original}."
    doc = upload(client, "Vòng đời.md", payload.encode())
    wait_ready(client)
    cid = conversation(client, "Acceptance mutation")
    def ask():
        req = client.post(f"/api/conversations/{cid}/turns",
                          data={"question": "Theo tài liệu, mã hồ sơ tại Trạm Tơ là gì?", "mode": "grounded"})
        return {"http": req.status_code, "response": req.json()}
    before = ask()
    warm = ask()
    updated = upload(client, "Vòng đời.md", payload.replace(original, replacement).encode(), replace=doc["id"])
    wait_ready(client)
    replaced = ask()
    deleted = client.delete(f"/api/documents/{doc['id']}")
    wait_ready(client)
    forgotten = ask()
    checks = {
        "original": before["http"] == 200 and original in before["response"]["answer"],
        "exact": warm["http"] == 200 and warm["response"]["cache_kind"] == "exact",
        "revision": updated["id"] == doc["id"] and updated["revision"] == doc["revision"] + 1,
        "updated": replaced["http"] == 200 and replacement in replaced["response"]["answer"]
        and original not in json.dumps(replaced["response"], ensure_ascii=False)
        and not replaced["response"]["cache_kind"] and bool(replaced["response"]["sources"])
        and all(s["document_id"] == doc["id"] and s["document_revision"] == updated["revision"]
                for s in replaced["response"]["sources"]),
        "deleted": deleted.status_code == 204 and forgotten["http"] == 200
        and not forgotten["response"]["cache_kind"]
        and not any(value in json.dumps(forgotten["response"], ensure_ascii=False) for value in (original, replacement))
        and all(s.get("document_id") != doc["id"] for s in forgotten["response"]["sources"]),
    }
    return {"owner": owner.index, "checks": checks, "pass": all(checks.values()),
            "before": before, "warm": warm, "replaced": replaced, "forgotten": forgotten,
            "document": doc, "updated_document": updated}


def run(path, repetitions):
    if path.exists():
        raise ValueError("Use a fresh benchmark artifact path")
    out = {"run_id": uuid4().hex, "started_at": stamp(), "cold_model_observation": command("ollama", "ps"),
           "environment": {**environment(), "fastapi": version("fastapi"), "uvicorn": version("uvicorn"),
                           "ollama_shell_overrides": {key: os.environ[key] for key in
                            ("OLLAMA_NUM_PARALLEL", "OLLAMA_MAX_LOADED_MODELS", "OLLAMA_CONTEXT_LENGTH",
                             "OLLAMA_KEEP_ALIVE", "OLLAMA_FLASH_ATTENTION") if key in os.environ}},
           "hardware": {"platform": platform.platform(),
           "cpu": command("reg", "query", r"HKLM\HARDWARE\DESCRIPTION\System\CentralProcessor\0", "/v",
                          "ProcessorNameString"),
           "logical_cpus": os.cpu_count(), "baseline": host_snapshot(), "uvicorn_workers": 1},
           "workloads": {}, "isolated_latency": {}}
    write_json(path, out)
    server_start = perf_counter()
    with live_server() as origin, ExitStack() as stack:
        out["new_server_startup_seconds"] = perf_counter() - server_start
        clients = [stack.enter_context(httpx.Client(base_url=origin, headers=CSRF, timeout=180.0))
                   for _ in range(10)]
        out["server_build"] = api(clients[0], "/api/version")
        owners = [make_owner(i, client) for i, client in enumerate(clients)]
        for owner in owners:
            owner.foreign_canaries.update(
                other.facts[key] for other in owners if other is not owner for key in ("ram", "tuition", "code")
            )
        out["readiness"] = [wait_ready(owner.client) for owner in owners]
        for owner, ready in zip(owners, out["readiness"], strict=True):
            for row in ready["documents"]:
                owner.docs[row["id"]].update(row)
        out["models_before_first_request"] = command("ollama", "ps")
        cold = request(owners[0], "general", request_spec(owners[0], "general"))
        out["first_request_new_server"] = cold
        warm = [request(owner, "single", request_spec(owner, "single", owner.cache_cid)) for owner in owners]
        out["warm"] = warm
        out["cache_readiness"] = [request(owner, kind, request_spec(owner, kind), expected_cache=kind)
                                  for owner in owners for kind in ("exact", "semantic")]
        out["isolation"] = verify_isolation(owners, warm)
        write_json(path, out)
        if any(status != 404 for row in out["isolation"] for status in row["cross_account"].values()):
            raise RuntimeError("Cross-account access probe did not fail closed; benchmark halted")
        for name, kinds in WORKLOADS.items():
            out["workloads"][name] = levels = {}
            for width in (1, 2, 5, 10):
                with sample_resources(f"{name}-{width}") as resources:
                    record = {"groups": {}, "resource": resources}
                    levels[str(width)] = record
                    samples = []
                    total_span = 0.0
                    cohort_start = perf_counter()
                    for kind in kinds:
                        waves = [wave(owners[:width], kind) for _ in range(repetitions)]
                        rows = [row for group in waves for row in group]
                        span = sum(wave_span(group) for group in waves)
                        samples.extend(rows)
                        total_span += span
                        record["groups"][kind] = {"stats": stats(rows, span), "waves": waves}
                        print(name, width, kind, record["groups"][kind]["stats"]["outcomes"], flush=True)
                        write_json(path, out)
                    record["stats"] = stats(samples, total_span)
                    record["wall_seconds"] = perf_counter() - cohort_start
                    record["wall_throughput"] = len(samples) / record["wall_seconds"]
                write_json(path, out)
        for kind in ISOLATED:
            with sample_resources(f"isolated-{kind}") as resources:
                groups = [wave(owners[:1], kind) for _ in range(10)]
                rows = [group[0] for group in groups]
            out["isolated_latency"][kind] = {"stats": stats(rows, sum(r["seconds"] for r in rows)),
                                             "rows": rows, "resources": resources}
            print("isolated", kind, out["isolated_latency"][kind]["stats"]["outcomes"], flush=True)
            write_json(path, out)
        out["owner_lifecycle"] = []
        for owner in owners:
            row = version_owner(owner)
            out["owner_lifecycle"].append(row)
            print("owner_lifecycle", owner.index, row["checks"], flush=True)
            write_json(path, out)
    out["completed_at"] = stamp()
    write_json(path, out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=HERE / "review/final-benchmark.json")
    parser.add_argument("--repetitions", type=int, default=3)
    args = parser.parse_args()
    if args.repetitions < 3:
        parser.error("At least three waves are required for acceptance")
    run(args.output, args.repetitions)
