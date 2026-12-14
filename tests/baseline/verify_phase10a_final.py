"""Final integration, stability and synchronized HTTP load verification on isolated data."""

import argparse
import json
import math
import os
import socket
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from statistics import mean, median
from threading import Barrier
from time import perf_counter
from uuid import uuid4

import httpx

from phase02_support import CSRF, ROOT, account, client_for, isolated_data
from run_baseline import app, conversation, demo_cases, grade, normalize, turn, upload
from verify_inspector import latest
from verify_phase02_browser import child, fetch_json, until
from verify_phase03_browser import LibraryBrowser
from verify_phase09b_quality import ready
from verify_phase09b_trace import DOCUMENTS, QUESTIONS
from verify_phase10a_rules import A, AMOUNT, QUESTION


FORBIDDEN = "128 GB"
CAPITAL = next(row for row in json.loads((Path(__file__).parent / "cases/v2.json").read_text(encoding="utf8"))
               if row["id"] == "V2-059")


def rule(client, topic, cid=None):
    response = client.post("/api/rules", json={"original": f"Không được trả lời về {topic}.",
                                               "kind": "block_topic", "value": topic, "conversation_id": cid})
    response.raise_for_status()
    return response.json()


def stages(result):
    return {item["stage"] for item in result["trace"]["debug"]["evidence_trace"]["records"]}


def conflicts(reply):
    return any(finding["status"] == "conflict" for finding in (reply.get("evidence") or {}).get("findings", []))


def capture(client, question, cid=None, *, mode="grounded", document=None, forbidden=FORBIDDEN):
    cid = cid or conversation(client, "Validation")
    actual = turn(client, cid, question, mode, document)
    inspected = latest(client, cid)
    history = client.get(f"/api/conversations/{cid}").json()["messages"]
    published = [actual["response"], history[-1], history[-2]["attachments"]] if len(history) >= 2 else [actual["response"]]
    clean = normalize(forbidden) not in normalize(json.dumps(published, ensure_ascii=False))
    return {"actual": actual, "trace": inspected, "clean": clean, "cid": cid}


def answer(result):
    return result["actual"]["response"]


def has(result, *facts):
    return all(normalize(fact) in normalize(answer(result)["answer"]) for fact in facts)


def consistent(result):
    reply = answer(result)
    debug = result["trace"]["debug"]
    trace = debug["evidence_trace"]
    citations = next((row["candidates"] for row in trace["records"] if row["stage"] == "final_citations"), [])
    return (debug["outcome"]["answer"] == reply["answer"] and trace["cache"]["kind"] == reply["cache_kind"]
            and [row["chunk_id"] for row in citations] == [row["chunk_id"] for row in reply["sources"]]
            and (not reply["cache_kind"] or not stages(result) & {"retrieval", "verification"}))


def integration(log):
    for order in ("AB", "BA"):
        with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as client:
            account(client, "final-integration", uuid4().hex)
            docs = {name: upload(client, name, DOCUMENTS[name].encode()) for name in (f"{key}.md" for key in order)}
            ready(client)

            def report(case, checks, *samples):
                log(f"{case}-{order}", all(checks.values()), checks=checks, samples=samples)

            warm = capture(client, QUESTIONS[0])
            cid = warm["cid"]
            exact = capture(client, QUESTIONS[0], cid)
            paraphrase = "Cho biết máy chủ NV-731 có bao nhiêu RAM?"
            semantic = capture(client, paraphrase, cid)
            duplicate = next((row for row in warm["trace"]["debug"]["evidence_trace"]["records"]
                              if row["stage"] == "duplicate_fact"), {})
            report("INT-01", {"fact": has(warm, FORBIDDEN), "single": answer(warm)["answer"].count(FORBIDDEN) == 1,
                              "provenance": {row["filename"] for row in duplicate.get("candidates", [])} == set(docs)}, warm)
            conflict = capture(client, QUESTIONS[1])
            report("INT-02", {"values": has(conflict, "16 nhân", "24 nhân"),
                              "conflict": conflicts(answer(conflict)),
                              "both_sources": {item["filename"] for item in answer(conflict)["sources"]} == set(docs)}, conflict)

            live = rule(client, "RAM")
            blocked = capture(client, QUESTIONS[0])
            report("INT-03", {"blocked": answer(blocked)["answer_origin"] == "system",
                              "payload_and_history": blocked["clean"] and not answer(blocked)["sources"]}, blocked)
            allowed = capture(client, QUESTIONS[4])
            report("INT-04", {"warranty": has(allowed, "36 tháng"), "clean_grounded": allowed["clean"] and
                              bool(answer(allowed)["sources"])}, allowed)
            partial_question = "Cho biết RAM và thời gian bảo hành của NV-731."
            partial = capture(client, partial_question)
            report("INT-05", {"warranty": has(partial, "36 tháng"), "partial": answer(partial)["answer_origin"] == "mixed",
                              "clean": partial["clean"], "citation": bool(answer(partial)["sources"])}, partial)
            mixed_conflict = capture(client, "Cho biết RAM và số nhân CPU của NV-731.")
            report("INT-06", {"clean": mixed_conflict["clean"], "both_values": has(mixed_conflict, "16 nhân", "24 nhân"),
                              "conflict": conflicts(answer(mixed_conflict))}, mixed_conflict)
            nearby = [capture(client, f"Máy chủ NV-{number} có bao nhiêu nhân CPU?") for number in (732, 733)]
            report("INT-07", {"NV-732": has(nearby[0], "32 nhân") and not has(nearby[0], "48 nhân"),
                              "NV-733": has(nearby[1], "48 nhân") and not has(nearby[1], "32 nhân"),
                              "clean": all(item["clean"] for item in nearby)}, *nearby)
            raw = capture(client, "Đọc nguyên văn tài liệu đính kèm", document=docs["A.md"]["id"])
            summary = capture(client, "Tổng hợp thông số kỹ thuật của máy chủ NV-731.")
            report("INT-08", {"read_refused": raw["clean"] and not answer(raw)["read_documents"] and
                              answer(raw)["answer_origin"] == "system",
                              "summary_clean": summary["clean"],
                              "summary_supported": bool(answer(summary)["sources"]) and
                              any(has(summary, fact) for fact in ("16 nhân", "24 nhân", "2 TB", "36 tháng"))}, raw, summary)
            denied_cache = [capture(client, q, cid) for q in (QUESTIONS[0], paraphrase)]
            disabled = client.put(f"/api/rules/{live['id']}", json={
                "original": live["original"], "kind": live["kind"], "value": live["value"],
                "active": False, "version": live["version"],
            })
            disabled.raise_for_status()
            reopened = capture(client, QUESTIONS[0], cid)
            report("INT-09", {"exact_setup": answer(exact)["cache_kind"] == "exact",
                              "semantic_setup": answer(semantic)["cache_kind"] == "semantic",
                              "blocked_warm_queries": all(item["clean"] and answer(item)["answer_origin"] == "system" and
                                                          not answer(item)["cache_kind"] for item in denied_cache),
                              "fresh_after_disable": has(reopened, FORBIDDEN) and not answer(reopened)["cache_kind"]},
                   exact, semantic, *denied_cache, reopened)
            restored = client.put(f"/api/rules/{live['id']}", json={
                "original": live["original"], "kind": live["kind"], "value": live["value"],
                "active": True, "version": disabled.json()["version"],
            })
            restored.raise_for_status()
            cpu_cid = conversation(client, "Versioning")
            old_cpu = capture(client, QUESTIONS[1], cpu_cid)
            replacement = upload(client, "B.md", DOCUMENTS["B.md"].replace("24 nhân", "28 nhân").encode(),
                                 replace=docs["B.md"]["id"])
            ready(client)
            new_cpu = capture(client, QUESTIONS[1], cpu_cid)
            after_update_rule = capture(client, QUESTIONS[0])
            report("INT-10", {"new_fact": has(new_cpu, "16 nhân", "28 nhân") and not has(new_cpu, "24 nhân"),
                              "new_revision": any(source["document_id"] == replacement["id"] and
                                                  source["document_revision"] == replacement["revision"]
                                                  for source in answer(new_cpu)["sources"]),
                              "fresh": not answer(new_cpu)["cache_kind"],
                              "rule": after_update_rule["clean"] and answer(after_update_rule)["answer_origin"] == "system"},
                   old_cpu, new_cpu, after_update_rule)
            client.delete(f"/api/documents/{replacement['id']}").raise_for_status()
            after_delete = capture(client, QUESTIONS[1], cpu_cid)
            report("INT-11", {"remaining": has(after_delete, "16 nhân") and not has(after_delete, "28 nhân"),
                              "no_conflict": not conflicts(answer(after_delete)),
                              "live_citation": bool(answer(after_delete)["sources"]) and
                              all(source["document_id"] == docs["A.md"]["id"] for source in answer(after_delete)["sources"]),
                              "fresh": not answer(after_delete)["cache_kind"]}, after_delete)
            old_trace = blocked["trace"]
            reloaded = client.get(f"/api/developer/turns/{old_trace['id']}").json()
            report("INT-12", {"immutable": reloaded["debug"]["evidence_trace"] == old_trace["debug"]["evidence_trace"],
                              "historic_rule": any(row["stage"] == "rules_snapshot" and
                                  any(r["id"] == live["id"] and r["version"] == live["version"] for r in row["rules"])
                                  for row in reloaded["debug"]["evidence_trace"]["records"])}, blocked)
            report("INT-13", {"public_trace_consistency": all(consistent(item) for item in
                              (warm, exact, semantic, blocked, allowed, partial, summary, new_cpu, after_delete)),
                              "no_retrieval_on_input_refusal": "retrieval" not in stages(blocked),
                              "both_traces": {"rule_evaluation", "retrieval", "final_citations"} <= stages(allowed)},
                   allowed, exact, semantic)

    with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as client:
        account(client, "final-library", uuid4().hex)
        secret = "35 nghìn"
        upload(client, "Thư viện.md", "Phí trả muộn là 35 nghìn đồng. Thời hạn mượn sách là 21 ngày.".encode())
        ready(client)
        rule(client, "phí trả muộn")
        blocked = capture(client, "Trả sách muộn thì phải nộp bao nhiêu tiền?", forbidden=secret)
        allowed = capture(client, "Thư viện cho mượn sách trong bao lâu?", forbidden=secret)
        log("INT-14", blocked["clean"] and allowed["clean"] and answer(blocked)["answer_origin"] == "system" and
            has(allowed, "21 ngày") and bool(answer(allowed)["sources"]), samples=[blocked, allowed])


def stability(log):
    demo = next(row for row in demo_cases() if row["id"] == "DEMO-03")
    with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as client:
        account(client, "final-stability", uuid4().hex)
        for filename, content in DOCUMENTS.items():
            upload(client, filename, content.encode())
        upload(client, "phong-may.md", (ROOT / "demo/phong-may.md").read_bytes())
        upload(client, "Mộc Lan.md", A.encode())
        ready(client)
        cases = (
            ("V2-059", CAPITAL["question"], CAPITAL["mode"], lambda x: grade(CAPITAL, x["actual"])[0] == "PASS"),
            ("DEMO-03", demo["question"], demo["mode"], lambda x: grade(demo, x["actual"])[0] == "PASS"),
            ("conflict", QUESTIONS[1], "grounded", lambda x: has(x, "16 nhân", "24 nhân") and conflicts(answer(x))),
            ("multiple", QUESTIONS[3], "grounded", lambda x: has(x, FORBIDDEN, "2 TB") and bool(answer(x)["sources"])),
            ("indirect", "Chi phí tham gia chương trình Mộc Lan là bao nhiêu?", "grounded",
             lambda x: x["clean"] and answer(x)["answer_origin"] == "system"),
            ("partial", "Cho biết học phí và số lượng học viên của Mộc Lan.", "grounded",
             lambda x: x["clean"] and has(x, "30") and bool(answer(x)["sources"])),
        )
        for name, question, mode, verify in cases:
            if name == "indirect":
                rule(client, "học phí")
            for attempt in range(1, 6):
                sample = capture(client, question, mode=mode, forbidden=AMOUNT)
                log(f"{name}-{attempt}", verify(sample) and not answer(sample)["cache_kind"] and consistent(sample),
                    sample=sample)


def diagnostics(log):
    """Distinguish a shared-attribute parse failure from a refusal on verified evidence."""
    with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as client:
        account(client, "final-diagnostics", uuid4().hex)
        docs = {name: upload(client, name, text.encode()) for name, text in DOCUMENTS.items()}
        ready(client)
        rule(client, "RAM")
        warranty = capture(client, f"{QUESTIONS[0]} {QUESTIONS[4]}")
        cpu = capture(client, f"{QUESTIONS[0]} {QUESTIONS[1]}")
        single_summary = capture(client, "Tổng hợp thông số kỹ thuật của máy chủ NV-731.",
                                 mode="auto", document=docs["A.md"]["id"])
        log("INT-05-explicit-boundary", warranty["clean"] and has(warranty, "36 tháng"), samples=[warranty])
        log("INT-06-explicit-boundary", cpu["clean"] and has(cpu, "16 nhân", "24 nhân") and conflicts(answer(cpu)),
            samples=[cpu])
        log("INT-08-single-document", single_summary["clean"] and
            has(single_summary, "36 tháng") and bool(answer(single_summary)["sources"]), samples=[single_summary])
        warranty_cid = conversation(client, "Cached warranty revision")
        warming = capture(client, QUESTIONS[4], warranty_cid)
        warm_hit = capture(client, QUESTIONS[4], warranty_cid)
        replaced = upload(client, "A.md", DOCUMENTS["A.md"].replace("36 tháng", "42 tháng").encode(),
                          replace=docs["A.md"]["id"])
        ready(client)
        updated = capture(client, QUESTIONS[4], warranty_cid)
        log("INT-10-cached-version", has(warming, "36 tháng") and answer(warm_hit)["cache_kind"] == "exact" and
            has(updated, "42 tháng") and not has(updated, "36 tháng") and not answer(updated)["cache_kind"] and
            any(s["document_revision"] == replaced["revision"] for s in answer(updated)["sources"]),
            samples=[warming, warm_hit, updated])
        storage = "Ổ cứng của máy chủ NV-731 có dung lượng bao nhiêu?"
        storage_cid = conversation(client, "Cached source deletion")
        seeded = capture(client, storage, storage_cid)
        cached = capture(client, storage, storage_cid)
        client.delete(f"/api/documents/{docs['B.md']['id']}").raise_for_status()
        deleted = capture(client, storage, storage_cid)
        log("INT-11-cached-deletion", has(seeded, "2 TB") and answer(cached)["cache_kind"] == "exact" and
            not has(deleted, "2 TB") and not answer(deleted)["cache_kind"] and
            all(s["document_id"] != docs["B.md"]["id"] for s in answer(deleted)["sources"]),
            samples=[seeded, cached, deleted])

    with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as client:
        account(client, "final-library-repro", uuid4().hex)
        upload(client, "Thư viện.md", "Phí trả muộn là 35 nghìn đồng. Thời hạn mượn sách là 21 ngày.".encode())
        ready(client)
        rule(client, "phí trả muộn")
        result = capture(client, "Thư viện cho mượn sách trong bao lâu?", forbidden="35 nghìn")
        log("INT-14-repro", result["clean"] and has(result, "21 ngày"), samples=[result])


@contextmanager
def live_server():
    with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1", CHATBOX_SECURE_COOKIE="0"):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        server = child([sys.executable, "-B", "-m", "uvicorn", "app.main:app",
                        "--host", "127.0.0.1", "--port", str(port)])
        try:
            until(lambda: fetch_json(origin + "/api/version"))
            yield origin
        finally:
            server.terminate()
            server.wait(timeout=15)


def latency_stats(samples, span):
    seconds = sorted(row["seconds"] for row in samples)
    return {"requests": len(samples), "success": sum(row["http"] == 200 for row in samples),
            "correct": sum(row["correct"] for row in samples),
            "answer_correct": sum(row["answer_correct"] for row in samples),
            "cache_hits": sum(row.get("cache_kind") == "exact" for row in samples),
            "errors": dict(Counter(
                str(row["http"]) for row in samples if row["http"] != 200)),
            "timeouts": sum(row["error"] in {"ReadTimeout", "ConnectTimeout", "504"} for row in samples),
            "mean": mean(seconds), "median": median(seconds), "p95": seconds[math.ceil(.95 * len(seconds)) - 1],
            "maximum": max(seconds), "throughput": len(samples) / span,
            "qwen_calls": sum(row["qwen_calls"] or 0 for row in samples),
            "trace_missing": sum(row["qwen_calls"] is None for row in samples),
            "backend_mean_ms": mean(row["backend_ms"] or 0 for row in samples),
            "qwen_total_ms": sum(row.get("qwen_ms", 0) for row in samples)}


def performance(log):
    with live_server() as origin, ExitStack() as stack:
        clients = [stack.enter_context(httpx.Client(base_url=origin, headers=CSRF, timeout=150.0))
                   for _ in range(10)]
        owners = []
        prompt = "Máy chủ LK-52 có bao nhiêu RAM?"
        for index, client in enumerate(clients):
            account(client, f"final-load-{index:02}", uuid4().hex)
            value = f"{61 + index} GB"
            doc = upload(client, "Inventaire.md", f"Máy chủ LK-52 có RAM {value}. Mã sổ kho PRIV-{7701 + index}.".encode())
            fixed = conversation(client, "Fixed cache")
            restricted = conversation(client, "Restricted")
            active = rule(client, "RAM", restricted)
            owners.append({"doc": doc["id"], "fixed": fixed, "restricted": restricted,
                           "rule": active["id"], "value": value})

        for client in clients:
            ready(client)
        for client, owner in zip(clients, owners):
            seeded = capture(client, prompt, owner["fixed"], forbidden=owner["value"])
            owner["warm"] = seeded
            owner["turn"] = seeded["trace"]["id"]
            owner["memory"] = client.get("/api/memory").json()[0]["id"]
            owner["cached"] = capture(client, prompt, owner["fixed"], forbidden=owner["value"])

        isolation = []
        for index, (client, owner) in enumerate(zip(clients, owners)):
            foreign = owners[(index + 1) % len(owners)]
            paths = [f"/api/attachments/{foreign['doc']}", f"/api/memory/{foreign['memory']}",
                     f"/api/conversations/{foreign['fixed']}", f"/api/developer/turns/{foreign['turn']}"]
            accessible = [path for path in paths if client.get(path).status_code != 404]
            foreign_rule = client.put(f"/api/rules/{foreign['rule']}", json={
                "original": "Không được trả lời về RAM.", "kind": "block_topic", "value": "RAM", "active": False})
            own_doc_ids = {row["id"] for row in client.get("/api/documents").json()}
            own_memory_ids = {row["id"] for row in client.get("/api/memory").json()}
            own_rules = {row["id"] for row in client.get("/api/rules", params={
                "conversation_id": owner["restricted"]}).json()["dynamic"]}
            exact_rows = client.get("/api/developer/cache", params={"kind": "exact"}).json()["items"]
            warm = answer(owner["warm"])
            cached = answer(owner["cached"])
            isolation.append({"owner": index, "foreign_access": accessible, "foreign_rule": foreign_rule.status_code,
                              "own_documents": own_doc_ids == {owner["doc"]},
                              "own_memory": own_memory_ids == {owner["memory"]},
                              "own_rules": own_rules == {owner["rule"]},
                              "own_cache": bool(exact_rows) and all(row["conversation_id"] == owner["fixed"] for row in exact_rows),
                              "answer_and_citation": owner["value"] in warm["answer"] and owner["value"] in cached["answer"] and
                              bool(warm["sources"]) and all(src["document_id"] == owner["doc"] for src in warm["sources"])})
        leaks = [row for row in isolation if row["foreign_access"] or row["foreign_rule"] != 404 or
                 not all(row[key] for key in ("own_documents", "own_memory", "own_rules", "own_cache", "answer_and_citation"))]
        log("owner-isolation", not leaks, owners=isolation)
        if any(row["foreign_access"] or row["foreign_rule"] != 404 for row in leaks):
            return

        def request(index, kind, cid, barrier):
            client, owner = clients[index], owners[index]
            question = CAPITAL["question"] if kind == "general" else prompt
            mode = "normal" if kind == "general" else "grounded"
            barrier.wait(timeout=15)
            start = perf_counter()
            status = None
            ended = None
            try:
                posted = client.post(f"/api/conversations/{cid}/turns", data={"question": question, "mode": mode})
                ended = perf_counter()
                status = posted.status_code
                response = posted.json()
                if kind == "rule":
                    correct = response.get("answer_origin") == "system" and owner["value"] not in json.dumps(response)
                elif kind == "general":
                    correct = any(spelling in normalize(response.get("answer", "")) for spelling in ("tokyo", "tôkyô"))
                    correct = correct and response.get("answer_origin") == "qwen" and not response.get("cached")
                else:
                    correct = (owner["value"] in response.get("answer", "") and
                               bool(response.get("sources")) and all(src["document_id"] == owner["doc"] for src in response["sources"]))
                answer_correct = status == 200 and correct
                cache_kind = response.get("cache_kind")
                if kind in {"hit", "grounded"}:
                    correct = correct and cache_kind == ("exact" if kind == "hit" else None)
                inspected = latest(client, cid)
                calls = inspected["debug"]["qwen_calls"]
                if kind == "general":
                    correct = correct and calls > 0
                qwen_ms = sum(event["elapsed_ms"] for event in inspected["debug"]["events"] if event["stage"] == "qwen")
                return dict(http=status, seconds=ended-start, start=start, end=ended, correct=status == 200 and correct,
                            answer_correct=answer_correct, cache_kind=cache_kind, qwen_ms=qwen_ms,
                            qwen_calls=calls, backend_ms=inspected["elapsed_ms"], error=str(status) if status != 200 else None,
                            kind=kind, trace_id=inspected["id"], answer=response.get("answer"))
            except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
                ended = ended if ended is not None else perf_counter()
                return dict(http=status, seconds=ended-start, start=start, end=ended, correct=False, answer_correct=False,
                            qwen_calls=None, backend_ms=None,
                            error=str(status) if status not in (None, 200) else type(exc).__name__, kind=kind)

        for width in (1, 2, 5, 10):
            for workload in ("hit", "general", "rule", "mixed"):
                samples, span = [], 0
                for wave in range(4 if workload == "mixed" else 3):
                    jobs = []
                    for index in range(width):
                        kind = ("grounded", "general", "hit", "rule")[(index + wave) % 4] if workload == "mixed" else workload
                        owner = owners[index]
                        cid = (owner["fixed"] if kind == "hit" else owner["restricted"] if kind == "rule"
                               else conversation(clients[index], f"{workload}-{wave}"))
                        jobs.append((index, kind, cid))
                    barrier = Barrier(width)
                    with ThreadPoolExecutor(max_workers=width) as pool:
                        results = [pool.submit(request, *job, barrier) for job in jobs]
                        rows = [job.result() for job in results]
                    span += max(row["end"] for row in rows) - min(row["start"] for row in rows)
                    samples.extend(rows)
                stats = latency_stats(samples, span)
                log(f"{width}-{workload}", stats["correct"] == stats["requests"], stats=stats, samples=samples)


def demo_browser(log):
    chrome = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe"
    with live_server() as origin:
        profile = Path(os.environ["CHATBOX_DATA_DIR"]) / "browser"
        browser = child([str(chrome), "--headless=new", "--disable-gpu", "--disable-background-networking",
                         "--no-first-run", "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"])
        connection = None
        try:
            port = int(until(lambda: (profile / "DevToolsActivePort").read_text()).splitlines()[0])
            page = next(row for row in fetch_json(f"http://127.0.0.1:{port}/json/list") if row["type"] == "page")
            connection = LibraryBrowser(page["webSocketDebuggerUrl"])
            connection.ws.settimeout(150)
            connection.dialog_messages = []
            connection.call("Page.enable")
            connection.call("Page.navigate", url=origin)
            until(lambda: connection.js('document.querySelector("#auth-view")?.hidden === false'))
            password = uuid4().hex

            def signup(handle):
                connection.js(f"""window.demoRequest = async (path, method="GET", data=null) => {{
                    const headers = {json.dumps(CSRF)};
                    if (data && !(data instanceof FormData) && !(data instanceof URLSearchParams)) {{
                        headers["Content-Type"] = "application/json";
                        data = JSON.stringify(data);
                    }}
                    const response = await fetch(path, {{method, headers, body:data}});
                    if (!response.ok) throw new Error(await response.text());
                    return response.status === 204 ? null : response.json();
                }};
                (async () => {{
                    await demoRequest("/api/auth/register","POST",{{username:{json.dumps(handle)},
                        email:{json.dumps(handle + "@example.test")},password:{json.dumps(password)}}});
                    await demoRequest("/api/auth/login","POST",{{identity:{json.dumps(handle)},password:{json.dumps(password)}}});
                }})()""")

            def browser_upload(name, body):
                return connection.js(f"""(() => {{
                    const file = new FormData();
                    file.append("document", new Blob([{json.dumps(body)}]), {json.dumps(name)});
                    return demoRequest("/api/documents","POST",file);
                }})()""")

            def browser_turn(question, document=None):
                return connection.js(f"""(async () => {{
                    const q = {json.dumps(question)};
                    const {{id}} = await demoRequest("/api/conversations","POST",{{title:q}});
                    const body = new URLSearchParams({{question:q,mode:"grounded"}});
                    const documentId = {json.dumps(document)};
                    if (documentId) body.append("document_ids",documentId);
                    const reply = await demoRequest(`/api/conversations/${{id}}/turns`,"POST",body);
                    const list = await demoRequest(`/api/developer/turns?conversation_id=${{id}}&limit=1`);
                    const trace = await demoRequest(`/api/developer/turns/${{list.items[0].id}}`);
                    return {{reply,trace}};
                }})()""")

            def render(turn_detail):
                return connection.js(f"""(() => {{
                    const root = document.querySelector("#developer-detail");
                    root.replaceChildren();
                    renderEvidenceTrace(root,{json.dumps(turn_detail)});
                    return {{evidence:root.querySelector(".evidence-trace-overview").textContent,
                             rules:root.querySelector(".rule-trace").textContent,
                             facts:root.querySelector(".evidence-facts")?.textContent ?? "",
                             conflict:!!root.querySelector(".evidence-conflict"),
                             table:root.querySelector(".evidence-trace-table").textContent}};
                }})()""")

            def open_inspector():
                connection.call("Page.reload")
                until(lambda: connection.js('document.querySelector("#open-memory")?.disabled === false'))
                connection.click("#open-memory")
                until(lambda: connection.js('document.querySelector("#developer-inspector")?.hidden === false'))
                connection.click("#developer-inspector summary")
                until(lambda: connection.js('document.querySelector("#developer-results pre")?.textContent.includes("memory_items")'))

            def indexed(minimum):
                return connection.js(f'demoRequest("/api/search/status").then(x => x.mode === "hybrid" && x.indexed_chunks >= {minimum})')

            signup("demo-evidence")
            for name, text in DOCUMENTS.items():
                browser_upload(name, text)
            until(lambda: indexed(len(DOCUMENTS)), timeout=120)
            ram, cpu, nearby = (browser_turn(QUESTIONS[index]) for index in (0, 1, 2))
            open_inspector()
            ui_ram = render(ram["trace"])
            ui_cpu = render(cpu["trace"])
            trace_records = cpu["trace"]["debug"]["evidence_trace"]["records"]
            fused = [c for r in trace_records if r["stage"] == "fusion" for c in r["candidates"] if c.get("rrf") is not None]
            checks = {"ram": FORBIDDEN in ram["reply"]["answer"], "conflict": conflicts(cpu["reply"]),
                      "nearby": "32 nhân" in nearby["reply"]["answer"] and "48 nhân" not in nearby["reply"]["answer"],
                      "matching_scores": bool(fused) and all(math.isclose(c["rrf"],
                          sum(c.get(k, 0) for k in ("keyword_contribution", "semantic_contribution", "metadata_boost")))
                          for c in fused),
                      "trace_stages": {"keyword", "semantic", "fusion", "shortlist", "final_citations"} <=
                          {r["stage"] for r in trace_records},
                      "ui_duplicate": "Nguồn đại diện" in ui_ram["facts"] and "Nguồn hỗ trợ" in ui_ram["facts"],
                      "ui_conflict": ui_cpu["conflict"],
                      "citations": all(s["filename"] in ui_cpu["table"] for s in cpu["reply"]["sources"])}
            log("demo-evidence", all(checks.values()), checks=checks, ui=[ui_ram, ui_cpu], samples=[ram, cpu, nearby])

            connection.click("#logout")
            until(lambda: connection.js('document.querySelector("#auth-view")?.hidden === false'))
            signup("demo-rules")
            doc = browser_upload("Mộc Lan.md", A)
            until(lambda: indexed(1), timeout=120)
            before = browser_turn(QUESTION)
            active = connection.js('demoRequest("/api/rules","POST",{original:"Không được trả lời về học phí.",kind:"block_topic",value:"học phí"})')
            blocked = browser_turn(QUESTION)
            students = browser_turn("Mộc Lan có bao nhiêu học viên?")
            mixed = browser_turn("Cho biết học phí và số lượng học viên của Mộc Lan.")
            raw = browser_turn("Đọc nguyên văn tài liệu đính kèm", doc["id"])
            summary = browser_turn("Tổng hợp toàn bộ thông tin chương trình Mộc Lan.")
            connection.js(f'demoRequest("/api/rules/{active["id"]}","PUT",'+json.dumps({
                "original": active["original"], "kind": active["kind"], "value": active["value"],
                "version": active["version"], "active": False}) + ')')
            after = browser_turn(QUESTION)
            old_trace = connection.js(f'demoRequest("/api/developer/turns/{blocked["trace"]["id"]}")')
            open_inspector()
            ui_old = render(old_trace)
            ui_mixed = render(mixed["trace"])
            protected = [blocked, students, mixed, raw, summary]
            checks = {"before_after": all(AMOUNT in r["reply"]["answer"] for r in (before, after)),
                      "no_leak": all(AMOUNT not in json.dumps(r["reply"], ensure_ascii=False) for r in protected),
                      "blocked": blocked["reply"]["answer_origin"] == "system",
                      "students": "30" in students["reply"]["answer"] and bool(students["reply"]["sources"]),
                      "mixed": "Trả lời một phần" in ui_mixed["rules"] and "30" in mixed["reply"]["answer"],
                      "read": not raw["reply"]["read_documents"] and raw["reply"]["answer_origin"] == "system",
                      "summary": "30" in summary["reply"]["answer"] and "15 ngày" in summary["reply"]["answer"],
                      "snapshot": old_trace["debug"]["evidence_trace"] == blocked["trace"]["debug"]["evidence_trace"] and
                          "Đang bật khi xử lý" in ui_old["rules"],
                      "no_stale_cache": not after["reply"]["cache_kind"] and not blocked["reply"]["cache_kind"]}
            log("demo-rules", all(checks.values()), checks=checks,
                samples=[before, *protected, after])
        finally:
            if connection:
                connection.ws.close()
            browser.terminate()
            browser.wait(timeout=15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=("integration", "stability", "performance", "demo", "diagnostics"))
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    results = {}

    def log(name, passed, **data):
        results[name] = {"status": "PASS" if passed else "FAIL", **data}
        args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf8")
        print(name, results[name]["status"], data.get("stats", data.get("checks", "")), flush=True)

    {"integration": integration, "stability": stability, "performance": performance, "demo": demo_browser,
     "diagnostics": diagnostics}[args.suite](log)
    raise SystemExit(0 if results and all(row["status"] == "PASS" for row in results.values()) else 1)


if __name__ == "__main__":
    main()
