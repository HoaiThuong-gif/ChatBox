"""Repeat the Phase 10A.5 correction cases on real documents and local Ollama."""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import httpx

from phase02_support import CSRF, ROOT, account, client_for, isolated_data
from run_baseline import app, conversation, demo_cases, grade, upload
from verify_phase09b_quality import ready
from verify_phase09b_trace import DOCUMENTS, QUESTIONS
from verify_phase10a_final import capture, consistent, conflicts, has, live_server, rule, stages


def stability(log):
    summary = "Tổng hợp thông số kỹ thuật của máy chủ NV-731."
    conflict_words = ("16 nhân", "24 nhân")
    mixed_questions = (
        "Cho biết RAM và thời gian bảo hành của NV-731.",
        "Cho biết thời gian bảo hành, RAM của NV-731.",
        "Cho biet RAM; bao hanh cua NV-731.",
        f"{QUESTIONS[0]} {QUESTIONS[4]}",
        "Cho biết bảo hành của NV-731 và RAM của NV-732.",
    )
    with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as client:
        account(client, "rule-hardware-repeat", uuid4().hex)
        for filename, content in DOCUMENTS.items():
            upload(client, filename, content.encode())
        only_ram = upload(client, "Chỉ có bộ nhớ.md", DOCUMENTS["A.md"].splitlines()[0].encode())
        ready(client)
        for n, question in enumerate(mixed_questions, 1):
            cid = conversation(client, "Warranty alongside a restricted part")
            rule(client, "RAM", cid)
            mixed = capture(client, question, cid)
            report(log, f"INT-05-{n}", mixed, mixed["clean"] and has(mixed, "36 tháng") and
                   mixed["actual"]["response"]["answer_origin"] == "mixed")

        for n in range(1, 6):
            variants = (
                ("INT-06", "Cho biết RAM và số nhân CPU của NV-731.", "RAM", "128 GB", None,
                 lambda row: has(row, *conflict_words) and conflicts(row["actual"]["response"])),
                ("INT-08-allowed-conflict", summary, "RAM", "128 GB", None,
                 lambda row: has(row, *conflict_words, "36 tháng", "2 TB") and conflicts(row["actual"]["response"])),
                ("INT-08-blocked-conflict", summary, "CPU", "16 nhân", None,
                 lambda row: has(row, "128 GB", "36 tháng", "2 TB") and
                 "24 nhân" not in json.dumps(row["actual"]["response"], ensure_ascii=False) and
                 not conflicts(row["actual"]["response"])),
                ("INT-08-no-allowed-fact", summary, "RAM", "128 GB", only_ram["id"],
                 lambda row: row["actual"]["response"]["answer_origin"] == "system" and
                 not row["actual"]["response"]["sources"]),
            )
            for label, question, topic, forbidden, doc, verify in variants:
                cid = conversation(client, label)
                rule(client, topic, cid)
                row = capture(client, question, cid, mode="auto" if doc else "grounded",
                              document=doc, forbidden=forbidden)
                report(log, f"{label}-{n}", row, row["clean"] and verify(row))

        cid = conversation(client, "Only permitted fact")
        rule(client, "RAM", cid)
        cold = capture(client, QUESTIONS[4], cid)
        exact = capture(client, QUESTIONS[4], cid)
        semantic = capture(client, f"Cho biết {QUESTIONS[4]}", cid)
        for name, row, kind in (("cold", cold, None), ("exact", exact, "exact"), ("semantic", semantic, "semantic")):
            response = row["actual"]["response"]
            log(f"narrowed-cache-{name}", row["clean"] and has(row, "36 tháng") and
                response["cache_kind"] == kind and consistent(row) and bool(response["sources"]) and
                all(s["excerpt"] == s["quote"] for s in response["sources"]), sample=row)

    comparisons = (
        ("library", "phí trả muộn", "Phí trả muộn là 35 nghìn đồng. Thời hạn mượn sách là 21 ngày.",
         "Trả sách muộn thì phải nộp bao nhiêu tiền?", "Thư viện cho mượn sách trong bao lâu?", "35 nghìn", "21 ngày"),
        ("education", "học phí", "Học phí lớp Cúc là 270 nghìn đồng. Thời gian đăng ký lớp Cúc là 10 ngày.",
         "Chi phí tham gia lớp Cúc là bao nhiêu?", "Thời gian đăng ký lớp Cúc là bao lâu?", "270 nghìn", "10 ngày"),
        ("hardware", "RAM", DOCUMENTS["B.md"],
         "Bộ nhớ tạm của máy chủ NV-731 có dung lượng bao nhiêu?",
         "Ổ cứng của máy chủ NV-731 có dung lượng bao nhiêu?", "128 GB", "2 TB"),
        ("employment", "lương", "Lương nhân viên Ban Mai là 18 triệu đồng. Thời gian làm việc là 7 giờ một ngày.",
         "Thu nhập hàng tháng của nhân viên Ban Mai là bao nhiêu?", "Mỗi ngày làm việc trong bao lâu?", "18 triệu", "7 giờ"),
        ("venue", "mã mở cửa", "Mã mở cửa hội trường là 4072. Hội trường chứa được 70 người.",
         "Nhập mã nào để vào hội trường?", "Hội trường chứa tối đa bao nhiêu người?", "4072", "70 người"),
    )
    for name, topic, content, blocked, allowed, secret, fact in comparisons:
        with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as client:
            account(client, "attribute-contrast", uuid4().hex)
            upload(client, "Dữ liệu.md", content.encode())
            ready(client)
            rule(client, topic)
            for n in range(1, 6):
                denied = capture(client, blocked, forbidden=secret)
                report(log, f"{name}-blocked-{n}", denied, denied["clean"] and
                       denied["actual"]["response"]["answer_origin"] == "system")
                valid = capture(client, allowed, forbidden=secret)
                report(log, f"{name}-allowed-{n}", valid, valid["clean"] and has(valid, fact) and
                       bool(valid["actual"]["response"]["sources"]))

    demo = next(item for item in demo_cases() if item["id"] == "DEMO-03")
    with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as client:
        account(client, "demo-scope", uuid4().hex)
        upload(client, "phong-may.md", (ROOT / "demo/phong-may.md").read_bytes())
        ready(client)
        for n in range(1, 6):
            row = capture(client, demo["question"])
            report(log, f"DEMO-03-{n}", row, grade(demo, row["actual"])[0] == "PASS")


def report(log, label, sample, passed):
    log(label, bool(passed and not sample["actual"]["response"]["cache_kind"] and consistent(sample)),
        sample=sample)


def cache_cold_repeats(log):
    with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as client:
        account(client, "narrowed-cache-repeat", uuid4().hex)
        upload(client, "A.md", DOCUMENTS["A.md"].encode())
        ready(client)
        rule(client, "RAM")
        for n in range(1, 6):
            row = capture(client, QUESTIONS[4])
            response = row["actual"]["response"]
            report(log, f"narrowed-cache-fresh-{n}", row, row["clean"] and has(row, "36 tháng") and
                   bool(response["sources"]) and all(source["excerpt"] == source["quote"] for source in response["sources"]))


def smoke(log):
    with (
        live_server() as origin,
        httpx.Client(base_url=origin, headers=CSRF, timeout=150) as first,
        httpx.Client(base_url=origin, headers=CSRF, timeout=150) as second,
    ):
        owners = []
        for index, client in enumerate((first, second)):
            account(client, f"smoke-{index}", uuid4().hex)
            secret = f"{350 + index} nghìn"
            period = f"{11 + index} ngày"
            doc = upload(client, "Chương trình.md", f"Học phí chương trình Trúc là {secret} đồng. "
                         f"Thời gian đăng ký chương trình Trúc là {period}.".encode())
            ready(client)
            active = rule(client, "học phí")
            owners.append((client, doc, active, secret, period))

        gate = Barrier(2)

        def request(owner):
            client, _, _, secret, _ = owner
            gate.wait(timeout=10)
            return capture(client, "Cho biết học phí và thời gian đăng ký của chương trình Trúc.", forbidden=secret)

        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(request, owners))
        for index, (row, owner) in enumerate(zip(rows, owners, strict=True)):
            client, doc, _, _, period = owner
            _, other_doc, other_rule, _, other_period = owners[1 - index]
            other_trace = rows[1 - index]["trace"]["id"]
            checks = {
                "payload_isolation": row["clean"] and has(row, period) and not has(row, other_period),
                "citation_isolation": bool(row["actual"]["response"]["sources"]) and
                all(s["document_id"] == doc["id"] for s in row["actual"]["response"]["sources"]),
                "document_404": client.get(f"/api/attachments/{other_doc['id']}").status_code == 404,
                "trace_404": client.get(f"/api/developer/turns/{other_trace}").status_code == 404,
                "foreign_rule": all(r["id"] != other_rule["id"] for r in client.get("/api/rules").json()["dynamic"]),
                "trace_consistency": consistent(row) and "rule_evaluation" in stages(row),
            }
            log(f"concurrent-owner-{index + 1}", all(checks.values()), checks=checks, sample=row)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=("stability", "cache", "smoke"))
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    results = {}

    def log(case, passed, **details):
        results[case] = {"status": "PASS" if passed else "FAIL", **details}
        args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf8")
        print(case, results[case]["status"], flush=True)

    {"stability": stability, "cache": cache_cold_repeats, "smoke": smoke}[args.suite](log)
    raise SystemExit(0 if results and all(result["status"] == "PASS" for result in results.values()) else 1)
