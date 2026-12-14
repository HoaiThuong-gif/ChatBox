"""Open the real Inspector in Chromium against an isolated instance."""

import argparse
from base64 import b64decode
import json
import os
from pathlib import Path
import socket
import sys
from uuid import uuid4

from phase02_support import ROOT, isolated_data
from verify_phase02_browser import child, fetch_json, until
from verify_phase03_browser import LibraryBrowser


def check_rule_views(connection, check, rules_results, review_directory=None):
    data = json.loads(rules_results.read_text(encoding="utf8"))
    traces = {name: row["result"]["trace"] for name, row in data.items()
              if isinstance(row.get("result"), dict) and "trace" in row["result"]}
    traces.update({name: data["cache_setup"][name]["trace"] for name in ("warm", "exact", "semantic")})
    traces.update({name: data[name]["trace"] for name in ("10_file_only", "25_revision_race")})
    followup_records = traces["11_follow_up"]["debug"]["evidence_trace"]["records"]
    followup_status = next(row["status"] for row in reversed(followup_records) if row["stage"] == "rule_outcome")
    assert followup_status in {"blocked", "unverified"}
    cases = [
        ("warm", "no_rules", "Không có quy tắc đang bật"),
        ("01_direct", "blocked", "Khớp từ khóa chuẩn hóa"),
        ("02_indirect", "blocked", "Phân loại ngữ nghĩa bằng Qwen"),
        ("04_students", "allowed", "30 học viên"),
        ("07_mixed", "partial", "Học phí"),
        ("08_summary", "partial", "15 ngày"),
        ("09_read", "blocked", "Từ chối"),
        ("19_read_permitted", "allowed", "64 GB"),
        ("10_file_only", "blocked", "Từ chối"),
        ("exact", "no_rules", "Hit · exact"),
        ("semantic", "no_rules", "Hit · semantic"),
        ("13_exact_no_bypass", "blocked", "Dừng trước tra cache"),
        ("11_follow_up", followup_status, None),
        ("24_model_error", "unverified", "model_error"),
        ("24_parse_error", "unverified", "parse_error"),
        ("25_revision_race", "failed", "Revision đã đổi"),
        ("16_scope_inside", "blocked", "Một hội thoại"),
        ("16_scope_outside", "no_rules", "Không có quy tắc đang bật"),
    ]
    for name, status, label in cases:
        verdict = connection.js(f"""(() => {{
            const turn = {json.dumps(traces[name], ensure_ascii=True)};
            const root = document.querySelector("#developer-detail");
            root.replaceChildren();
            renderEvidenceTrace(root, turn);
            const shown = root.querySelector(".rule-trace");
            const contains = {json.dumps(label, ensure_ascii=True)};
            return [!!shown.querySelector(":scope > .rule-status-{status}"),
                    !contains || shown.textContent.toLowerCase().includes(contains.toLowerCase()),
                    JSON.stringify(JSON.parse(root.querySelector(":scope > details > pre").textContent))
                        === JSON.stringify(turn)];
        }})()""")
        check("Dynamic Rules UI " + name, [True, True, True], verdict)
        if review_directory and name in {"01_direct", "07_mixed"}:
            connection.js("""(() => {
                const panel = document.querySelector(".rule-trace");
                panel.querySelector("details:nth-of-type(3)").open = true;
                panel.scrollIntoView();
                return true;
            })()""")
            image = connection.call("Page.captureScreenshot", format="png")["data"]
            filename = "phase10a3-blocked.png" if name == "01_direct" else "phase10a3-partial.png"
            (review_directory / filename).write_bytes(b64decode(image))

    check("Dynamic Rules UI narrowed citation", True, connection.js(f"""(() => {{
        const turn = {json.dumps(traces['04_students'], ensure_ascii=True)};
        const node = renderRuleTrace(turn);
        const records = turn.debug.evidence_trace.records;
        const citations = records.find(row => row.stage === "final_citations").candidates;
        return node.textContent.includes("Đã thu hẹp") && citations.every(source =>
            node.textContent.includes(source.quote) && node.textContent.includes(String(source.chunk_id)));
    }})()"""))
    check("Dynamic Rules UI historic snapshot", True, connection.js(f"""(() => {{
        const old = renderRuleTrace({json.dumps(traces['01_direct'], ensure_ascii=True)});
        const newer = renderRuleTrace({json.dumps(traces['15_disabled_cpu'], ensure_ascii=True)});
        return old.textContent.includes("Chặn chủ đề học phí") &&
               newer.querySelector(".rule-status-no_rules") !== null;
    }})()"""))
    check("Dynamic Rules UI verdict filter follows backend decisions", True, connection.js(f"""(() => {{
        const turn = {json.dumps(traces['07_mixed'], ensure_ascii=True)};
        const node = renderRuleTrace(turn);
        const select = node.querySelector('select[aria-label="Verdict"]');
        select.value = "match";
        select.dispatchEvent(new Event("change"));
        const expected = turn.debug.evidence_trace.records.filter(row =>
            row.stage === "rule_evaluation" && row.verdict === "match").length;
        const visible = [...node.querySelectorAll(".rule-decisions summary")];
        return expected > 0 && visible.length === expected &&
            visible.every(summary => summary.textContent.includes("Khớp với quy tắc"));
    }})()"""))
    check("Dynamic Rules UI missing and truncated fixture", True, connection.js("""(() => {
        const missing = renderRuleTrace({question:"Legacy"});
        const truncated = renderRuleTrace({debug:{evidence_trace:{records:[],truncated:true}}});
        return !!missing.querySelector(".rule-status-missing") && truncated.textContent.includes("Trace bị cắt");
    })()"""))


def main(executable, output, evidence_screenshot=None, quality_results=None, rules_results=None,
         review_directory=None):
    tests = []

    def check(name, expected, actual):
        tests.append({"name": name, "expected": expected, "actual": actual,
                      "status": "PASS" if expected == actual else "FAIL"})

    with isolated_data(CHATBOX_SECURE_COOKIE="0", CHATBOX_DEVELOPER_INSPECTOR="1") as root:
        fixture = root / "inspector-example.md"
        fixture.write_text("# Inspector browser\nSynthetic browser evidence.", encoding="utf-8")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        server = child([sys.executable, "-B", "-m", "uvicorn", "app.main:app",
                        "--host", "127.0.0.1", "--port", str(port)])
        browser = connection = None
        owner_turn = None
        stage = "startup"
        try:
            until(lambda: fetch_json(origin + "/api/version"))
            profile = root / "browser"
            browser = child([str(executable), "--headless=new", "--disable-gpu", "--disable-background-networking",
                             "--no-first-run", "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"])
            devtools_port = int(until(lambda: (profile / "DevToolsActivePort").read_text(encoding="utf-8")).splitlines()[0])
            target = next(page for page in fetch_json(f"http://127.0.0.1:{devtools_port}/json/list") if page["type"] == "page")
            connection = LibraryBrowser(target["webSocketDebuggerUrl"])
            connection.dialog_messages = []
            connection.call("Page.enable")
            if evidence_screenshot:
                connection.call("Emulation.setDeviceMetricsOverride", width=1440, height=1150,
                                deviceScaleFactor=1, mobile=False)
            connection.call("Page.navigate", url=origin)
            until(lambda: connection.js('document.querySelector("#auth-view")?.hidden === false'))
            stage = "signup and upload"
            connection.click("#auth-switch")
            password = uuid4().hex
            for field, value in (("name", "inspect-browser"), ("email", "inspect-browser@example.test"),
                                 ("password", password), ("confirm", password)):
                if not connection.type_into(f"#auth-{field}", value):
                    raise RuntimeError("Could not type into registration")
            connection.click("#auth-submit")
            until(lambda: connection.js('!document.querySelector("#open-memory").disabled'))
            connection.click("#open-memory")
            until(lambda: connection.js('!document.querySelector("#developer-inspector").hidden'))
            connection.attach_file("#library-file", fixture)
            connection.click("#document-library-form button")
            until(lambda: connection.js('document.querySelector("#document-library").textContent.includes("inspector-example.md")'))
            stage = "overview and document data"
            connection.click("#developer-inspector summary")
            until(lambda: connection.js('document.querySelector("#developer-results").textContent.includes("memory_items")'))
            check("developer panel is in Memory and overview counts document", [True, True],
                  connection.js("""[document.querySelector("#developer-inspector").closest("#memory-view") !== null,
                    JSON.parse(document.querySelector("#developer-results pre").textContent).physical.documents === 1]"""))
            connection.click("#developer-dataset")
            connection.key("ArrowDown", code="ArrowDown", virtual_key=40)
            connection.key("Enter", code="Enter", virtual_key=13)
            until(lambda: connection.js('document.querySelector("#developer-results button")?.textContent.includes("inspector-example.md")'))
            connection.type_into("#developer-query", "inspector-example")
            connection.click("#developer-filter button")
            until(lambda: connection.js('document.querySelector("#developer-results button")?.textContent.includes("inspector-example.md")'))
            connection.click("#developer-results button")
            until(lambda: connection.js('document.querySelector("#developer-detail").textContent.includes("Synthetic browser evidence.")'))
            check("developer filters and opens actual extracted text without storage paths", True, connection.js(
                'JSON.parse(document.querySelector("#developer-detail").textContent).original_url.startsWith("/api/attachments/")'
            ))
            if evidence_screenshot:
                stage = "structured evidence turn"
                comparison = root / "inspector-related.md"
                comparison.write_text("# Inspector browser\nRelated browser evidence for comparison.", encoding="utf-8")
                connection.attach_file("#library-file", comparison)
                connection.click("#document-library-form button")
                until(lambda: connection.js('document.querySelector("#document-library").textContent.includes("inspector-related.md")'))
                until(lambda: connection.js("""fetch('/api/search/status').then(r => r.json())
                    .then(r => r.mode === 'hybrid' && r.indexed_chunks >= 2)"""),
                      timeout=120)
                posted = connection.js("""(async () => {
                    const headers = {"X-ChatBox-Request": "1"};
                    const created = await fetch("/api/conversations", {method: "POST",
                        headers: {...headers, "Content-Type": "application/json"},
                        body: JSON.stringify({title: "Evidence trace"})});
                    const {id} = await created.json();
                    const turn = await fetch(`/api/conversations/${id}/turns`, {method: "POST", headers,
                        body: new URLSearchParams({mode: "grounded", question: "What does the Inspector browser document say?"})});
                    return turn.status;
                })()""")
                check("grounded request", 200, posted)
                connection.js("""(() => {
                    document.querySelector("#developer-query").value = "";
                    const dataset = document.querySelector("#developer-dataset");
                    dataset.value = "turns";
                    dataset.dispatchEvent(new Event("change"));
                    return true;
                })()""")
                until(lambda: connection.js('document.querySelector("#developer-results button")?.textContent.includes("Inspector browser")'))
                connection.click("#developer-results button")
                until(lambda: connection.js('document.querySelector(".evidence-trace-table tbody tr") !== null'))
                owner_turn = connection.js("""JSON.parse(
                    document.querySelector("#developer-detail > details > pre").textContent).id""")
                check("turn shows stage filters, candidates and Raw JSON", [5, True, True, True], connection.js("""[
                    document.querySelectorAll(".evidence-trace-filters select").length,
                    document.querySelector(".evidence-trace-table").textContent.includes("inspector-example.md"),
                    document.querySelector(".evidence-trace-table").textContent.includes("inspector-related.md"),
                    [...document.querySelectorAll("#developer-detail summary")].some(s => s.textContent === "Raw JSON")
                ]"""))
                check("visible BM25, cosine and RRF match stored scores and ranks", True, connection.js("""(() => {
                    const panel = document.querySelector("#developer-detail");
                    const detail = JSON.parse(panel.querySelector(":scope > details > pre").textContent);
                    const stages = detail.debug.evidence_trace.records;
                    const keyword = stages.find(record => record.stage === "keyword").candidates;
                    const semantic = stages.find(record => record.stage === "semantic")?.candidates ?? [];
                    const fusion = stages.find(record => record.stage === "fusion").candidates;
                    return [...panel.querySelectorAll("tbody tr")].every(row => {
                        const [id] = row.cells[1].textContent.split(" / ");
                        const hit = keyword.find(candidate => String(candidate.chunk_id) === id);
                        const vector = semantic.find(candidate => String(candidate.chunk_id) === id);
                        const fused = fusion.find(candidate => String(candidate.chunk_id) === id);
                        return (!hit || (Number(row.cells[2].title) === hit.bm25 &&
                            Number(row.cells[2].textContent.split(" / ")[0]) !== 0 &&
                            row.cells[2].textContent.split(" → ")[1] === String(hit.keyword_rank))) &&
                            (!vector || (Number(row.cells[3].title) === vector.similarity &&
                                row.cells[3].textContent.split(" → ")[1] === String(vector.semantic_result_rank))) &&
                            (fused?.rrf == null || (Number(row.cells[4].title) === fused.rrf &&
                                row.cells[4].textContent.split(" / ")[1].startsWith(`${fused.fusion_rank} →`)));
                    });
                })()"""))
                connection.js("""[...document.querySelectorAll(".evidence-trace-table tbody button")]
                    .find(button => button.textContent === "inspector-example.md").click()""")
                check("candidate details separate proposals and verified quotes", True, connection.js("""
                    ["Qwen proposal","Backend verified"].every(label =>
                        [...document.querySelectorAll("#developer-detail h5")].some(h => h.textContent === label))
                """))
                connection.js("""[...document.querySelectorAll("#developer-detail button")]
                    .find(button => button.textContent === "Mở chunk").click()""")
                until(lambda: connection.js("""[...document.querySelectorAll("#developer-detail pre")]
                    .some(pre => pre.textContent === "Synthetic browser evidence.")"""))
                check("candidate opens owner chunk", True, True)
                connection.js("""[...document.querySelectorAll("#developer-detail button")]
                    .find(button => button.textContent === "Mở tài liệu").click()""")
                until(lambda: connection.js('document.querySelector("#developer-detail a[href^=\'/api/attachments/\']") !== null'))
                check("candidate resolves original owner document", True, True)
                check("truncated trace flag has a visible label", True, connection.js("""(() => {
                    const raw = document.querySelector("#developer-detail > details > pre");
                    const probe = JSON.parse(raw.textContent);
                    probe.debug.evidence_trace.truncated = true;
                    const root = document.createElement("div");
                    renderEvidenceTrace(root, probe);
                    return root.querySelector(".evidence-trace-overview").textContent.includes("Trace: Bị cắt");
                })()"""))
                check("keyword stage filter retains candidate", True, connection.js("""(() => {
                    const stage = document.querySelectorAll(".evidence-trace-filters select")[3];
                    stage.value = "keyword";
                    stage.dispatchEvent(new Event("change"));
                    return document.querySelector(".evidence-trace-table tbody tr") !== null;
                })()"""))
                connection.click(".evidence-trace-table tbody button")
                connection.js('document.querySelector(".evidence-trace-overview").scrollIntoView()')
                image = connection.call("Page.captureScreenshot", format="png")["data"]
                evidence_screenshot.write_bytes(b64decode(image))
                if quality_results:
                    stage = "recorded quality turns in Chromium"
                    quality = json.loads(quality_results.read_text(encoding="utf8"))
                    traces = {
                        "duplicate": quality["AB"][0]["trace"],
                        "conflict": quality["AB"][1]["trace"],
                        "nearby": quality["AB"][2]["trace"],
                        "multiple": quality["AB"][3]["trace"],
                        "missing": quality["AB"][5]["trace"],
                        "outside": quality["outside_shortlist_live"]["trace"],
                        "cache": quality["cache"]["cached"]["trace"],
                    }
                    checks = connection.js(f"""(() => {{
                        const traces = {json.dumps(traces, ensure_ascii=True)};
                        const root = document.querySelector("#developer-detail");
                        const view = (name) => {{ root.replaceChildren(); renderEvidenceTrace(root, traces[name]); }};
                        const text = (selector) => root.querySelector(selector)?.textContent ?? "";
                        view("duplicate");
                        const duplicate = text(".evidence-facts").includes("Nguồn đại diện") &&
                            text(".evidence-facts").includes("Nguồn hỗ trợ");
                        const pipeline = root.querySelectorAll(".evidence-stage").length === 6;
                        root.querySelector(".evidence-cited button")?.click();
                        const direct = text(".evidence-candidate-detail").includes("Backend xác minh trực tiếp, không gọi Qwen");
                        const rawReason = !!root.querySelector(".evidence-candidate-detail code");
                        view("conflict");
                        const conflict = text(".evidence-conflict").includes("16 nhân") &&
                            text(".evidence-conflict").includes("24 nhân");
                        const citedIds = [...root.querySelectorAll(".evidence-cited")]
                            .map(row => row.cells[1].textContent.split(" / ")[0]).sort();
                        const citationIds = traces.conflict.debug.evidence_trace.records
                            .find(record => record.stage === "final_citations").candidates
                            .map(source => String(source.chunk_id)).sort();
                        const citations = JSON.stringify(citedIds) === JSON.stringify(citationIds);
                        view("nearby");
                        const nearby = root.querySelectorAll(".evidence-cited").length === 1 &&
                            text(".evidence-cited").includes("A.md") &&
                            text(".evidence-trace-table").includes("Không đúng đối tượng được hỏi");
                        view("outside");
                        const outside = text(".evidence-conflict").includes("Ngoài shortlist · pool bổ sung") &&
                            text(".evidence-conflict").includes("rack-outside.md");
                        const excluded = text(".evidence-trace-table").includes("Bị loại khỏi shortlist");
                        view("multiple");
                        const multiple = root.querySelectorAll(".evidence-trace-filters select")[1].options.length === 3;
                        view("missing");
                        const missing = root.querySelector(".evidence-stage:last-child").textContent.includes("không có kết quả") &&
                            !root.querySelector(".evidence-cited");
                        view("cache");
                        const cache = text(".evidence-trace-overview").includes("Cache hit") &&
                            text(".evidence-stage").includes("Không chạy") && !!root.querySelector(".evidence-cited");
                        view("conflict");
                        return {{duplicate,pipeline,direct,rawReason,conflict,citations,nearby,outside,excluded,multiple,missing,cache}};
                    }})()""")
                    for name, actual in checks.items():
                        check("evidence UI " + name, True, actual)
                    connection.js('document.querySelector(".evidence-trace-overview").scrollIntoView()')
                    image = connection.call("Page.captureScreenshot", format="png")["data"]
                    evidence_screenshot.write_bytes(b64decode(image))
            if rules_results:
                stage = "Dynamic Rules Trace in Chromium"
                live_turn = connection.js("""(async () => {
                    const headers = {"X-ChatBox-Request":"1", "Content-Type":"application/json"};
                    const topic = "synthetic browser evidence";
                    const post = (path, body) => fetch(path, {method:"POST", headers, body:JSON.stringify(body)});
                    const created = await post("/api/rules", {kind:"block_topic", value:topic, original:"Chặn minh chứng thử"});
                    const conversation = await post("/api/conversations", {title:"Dynamic Rules browser"});
                    const {id} = await conversation.json();
                    const response = await fetch(`/api/conversations/${id}/turns`, {method:"POST",
                        headers:{"X-ChatBox-Request":"1"}, body:new URLSearchParams({question:topic,mode:"grounded"})});
                    const trace = await fetch(`/api/developer/turns?conversation_id=${id}&limit=1`);
                    const [turn] = (await trace.json()).items;
                    const detail = await (await fetch(`/api/developer/turns/${turn.id}`)).json();
                    const root = document.querySelector("#developer-detail");
                    root.replaceChildren();
                    renderEvidenceTrace(root, detail);
                    return [created.status, response.status, !!root.querySelector(".rule-status-blocked"),
                            root.querySelector(".rule-trace").textContent.includes("Chặn minh chứng thử")];
                })()""")
                check("Dynamic Rules UI live rule, turn and Inspector API", [201, 200, True, True], live_turn)
                check_rule_views(connection, check, rules_results, review_directory)
            stage = "logout clears Inspector"
            connection.click("#logout")
            until(lambda: connection.js('document.querySelector("#auth-view")?.hidden === false'))
            check("logout clears inspector data", [True, ""],
                  connection.js('[document.querySelector("#developer-inspector").hidden,document.querySelector("#developer-detail").textContent]'))
            if owner_turn is not None:
                stage = "browser account isolation"
                temporary_password = uuid4().hex
                check("another browser account cannot read owner turn", [201, 200, 404], connection.js(f"""(async () => {{
                    const username = "inspect-other";
                    const password = {json.dumps(temporary_password)};
                    const post = (path, body) => fetch(path, {{method: "POST",
                        headers: {{"Content-Type": "application/json", "X-ChatBox-Request": "1"}},
                        body: JSON.stringify(body)}});
                    const registered = await post("/api/auth/register",
                        {{username, email: "inspect-other@example.test", password}});
                    const logged = await post("/api/auth/login", {{identity: username, password}});
                    const blocked = await fetch("/api/developer/turns/{owner_turn}");
                    return [registered.status, logged.status, blocked.status];
                }})()"""))
        except (OSError, RuntimeError, TimeoutError) as error:
            tests.append({"name": stage, "expected": "completed", "actual": type(error).__name__,
                          "status": "BLOCKED" if stage == "startup" else "FAIL"})
        finally:
            if connection:
                connection.ws.close()
            if browser:
                browser.terminate()
                browser.wait(timeout=10)
            server.terminate()
            server.wait(timeout=10)
    output.write_text(json.dumps(tests, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(tests, flush=True)
    return all(test["status"] == "PASS" for test in tests)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", type=Path, default=Path(os.environ.get("ProgramFiles", "C:/Program Files"))
                        / "Google/Chrome/Application/chrome.exe")
    parser.add_argument("--output", type=Path, default=ROOT / "PHASE_04_05_BROWSER_RESULTS.json")
    parser.add_argument("--evidence-screenshot", type=Path)
    parser.add_argument("--quality-results", type=Path)
    parser.add_argument("--rules-results", type=Path)
    parser.add_argument("--rule-review-directory", type=Path)
    arguments = parser.parse_args()
    raise SystemExit(0 if main(arguments.browser, arguments.output, arguments.evidence_screenshot,
                              arguments.quality_results, arguments.rules_results, arguments.rule_review_directory) else 1)
