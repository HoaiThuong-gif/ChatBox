"""Owner-aware passage benchmark. Ground truth is authored independently of model output."""

import argparse
from dataclasses import asdict
from hashlib import sha256
import json
from math import log2
from pathlib import Path
from statistics import mean, median
from time import perf_counter
from uuid import uuid4

from phase02_support import account, client_for, isolated_data
from run_baseline import HERE, app, await_index, conversation, fixture, turn, upload
from verify_phase02 import wait_labels
from verify_inspector import latest
from app.services.conversation_context import evidence_questions
from app.services.document_comparison import comparison_for, scoped_candidates
from app.services.document_service import search_terms
from app.services.memory_service import match_sources, read_attachment
from app.services.semantic_search import fuse, prioritize_evidence

EXTRA = {
    "nhan-su.md": "# Chính sách nhân sự Hổ Phách\n- Nhân viên thử việc được nghỉ 2 ngày.\n- Nhân viên chính thức được nghỉ 12 ngày.\n- Hợp đồng lao động Hổ Phách dùng mã HD-812.\n- Xác nhận quản lý không bắt buộc khi đổi địa chỉ.",
    "quy-dinh.md": "# Quy định Cổng Cam\n- Xác nhận quản lý bắt buộc khi đổi quyền.\n- Phí xác minh Cổng Cam là 10.000 ₫.\n- Đổi địa chỉ không yêu cầu xác minh phí.",
    "huong-dan.md": "# Hướng dẫn sử dụng Trạm Sồi\n- Mã khởi động Trạm Sồi là TS-405.\n- Nhấn nút xanh trong 3 giây để bật Trạm Sồi.\n- Bộ nhớ RAM của Trạm Sồi là 8 GB.",
    "sao-nam.md": "# Chính sách giáo dục Sao Nam\n- GPA tối thiểu của học bổng Sao Nam là 3.65/4.\n- Mã học bổng Sao Nam là SN-142.",
    "may-chu-2025.md": "# Công nghệ — Máy chủ Tùng năm 2025\n- Năm 2025, bộ nhớ RAM của máy chủ Tùng là 16 GB.\n- Năm 2025, phí thuê máy chủ Tùng là 900 nghìn đồng.",
    "may-chu-2026.md": "# Công nghệ — Máy chủ Tùng năm 2026\n- Năm 2026, bộ nhớ RAM của máy chủ Tùng là 32 GB.\n- Năm 2026, phí thuê máy chủ Tùng là 800 nghìn đồng.",
    "ghi-nhan.md": "# Ghi nhận\n- Hộp Bông mang dấu ZQ-871.\n- Biên bản có 4 dòng.",
    "nhieu-tu-khoa.md": "# Sổ tra cứu máy chủ Tùng, Trúc và học bổng Sao Bắc\n- Máy chủ Tùng, máy chủ Trúc, bộ nhớ RAM: chưa ghi thông số.\n- Học bổng Sao Bắc, học bổng Sao Nam, GPA: xem hồ sơ gốc.",
}

# Filename and exact quoted span identify each required or forbidden passage.
CASES = [
    ("it-direct", "direct", "Máy chủ Trúc có bao nhiêu GB RAM?", [("cong-nghe.md", "Trúc có 64 GB RAM")], [("cong-nghe.md", "Tùng có 32 GB RAM"), ("cong-nghe.md", "Trúc lưu bản sao")]),
    ("it-synonym", "synonym", "Dung lượng bộ nhớ của máy chủ Trúc là bao nhiêu?", [("cong-nghe.md", "Trúc có 64 GB RAM")], [("cong-nghe.md", "Trúc lưu bản sao")]),
    ("multi-operand", "calculation", "Tổng dung lượng RAM của máy chủ Tùng và Trúc là bao nhiêu?", [("cong-nghe.md", "Tùng có 32 GB RAM"), ("cong-nghe.md", "Trúc có 64 GB RAM")], [("nhieu-tu-khoa.md", "chưa ghi thông số")]),
    ("educ-paraphrase", "paraphrase", "Điểm trung bình thấp nhất để đủ điều kiện nhận học bổng Sao Nam là bao nhiêu?", [("sao-nam.md", "Sao Nam là 3.65/4")], [("hoc-bong-v1.md", "3.10")]),
    ("exact-v1", "identifier", "SB-142 là mã của học bổng nào?", [("hoc-bong-v1.md", "Sao Bắc là SB-142")], [("hoc-bong-v2.md", "SB-926"), ("sao-nam.md", "SN-142")]),
    ("exact-v2", "identifier", "Hồ sơ có mã SB-926 nói đến học bổng nào?", [("hoc-bong-v2.md", "Sao Bắc là SB-926")], [("hoc-bong-v1.md", "SB-142")]),
    ("decimal", "numeric", "Học bổng Sao Nam yêu cầu GPA 3.65/4 phải không?", [("sao-nam.md", "Sao Nam là 3.65/4")], [("hoc-bong-v2.md", "3.65")]),
    ("year25", "time", "Năm 2025 máy chủ Tùng có RAM bao nhiêu?", [("may-chu-2025.md", "Tùng là 16 GB")], [("may-chu-2026.md", "Tùng là 32 GB")]),
    ("year26", "time", "Máy chủ Tùng có RAM bao nhiêu trong năm 2026?", [("may-chu-2026.md", "Tùng là 32 GB")], [("may-chu-2025.md", "Tùng là 16 GB")]),
    ("hr-formal", "condition", "Nhân viên chính thức Hổ Phách được nghỉ bao nhiêu ngày?", [("nhan-su.md", "chính thức được nghỉ 12 ngày")], [("nhan-su.md", "thử việc được nghỉ 2 ngày")]),
    ("hr-trial", "condition", "Nhân viên thử việc Hổ Phách được nghỉ mấy ngày?", [("nhan-su.md", "thử việc được nghỉ 2 ngày")], [("nhan-su.md", "chính thức được nghỉ 12 ngày")]),
    ("hr-abbrev", "abbreviation", "Mã HĐLĐ Hổ Phách là gì?", [("nhan-su.md", "Hổ Phách dùng mã HD-812")], []),
    ("negation", "negation", "Đổi địa chỉ Hổ Phách có bắt buộc xác nhận quản lý không?", [("nhan-su.md", "Xác nhận quản lý không bắt buộc")], [("quy-dinh.md", "Xác nhận quản lý bắt buộc")]),
    ("finance-folded", "accentless", "Phi chuyen khoan quoc te cua quy Hat De la bao nhieu?", [("tai-chinh.md", "quốc tế của quỹ Hạt Dẻ là 45")], [("tai-chinh.md", "nội bộ của quỹ Hạt Dẻ là 5")]),
    ("policy-currency", "numeric", "Khoản 10.000 ₫ của Cổng Cam là phí gì?", [("quy-dinh.md", "Phí xác minh Cổng Cam là 10.000 ₫")], []),
    ("manual", "manual", "Làm thế nào bật Trạm Sồi trong lúc sử dụng?", [("huong-dan.md", "Nhấn nút xanh trong 3 giây")], [("huong-dan.md", "Mã khởi động")]),
    ("multi-domain", "multipart", "Mã cổng thông tin và phí gia hạn thẻ Hội Lam là gì?", [("da-chu-de.md", "HL-835"), ("da-chu-de.md", "75 nghìn đồng")], []),
    ("cross-source", "multipart", "Mã đặt lịch Thanh Mai và mã khởi động Trạm Sồi là gì?", [("y-te.md", "TM-640"), ("huong-dan.md", "TS-405")], []),
    ("unknown-domain", "rare", "ZQ-871 đánh dấu hộp nào?", [("ghi-nhan.md", "Hộp Bông mang dấu ZQ-871")], []),
    ("negative-it", "unanswerable", "Máy chủ Trúc dùng CPU loại nào?", [], [("cong-nghe.md", "Trúc có 64 GB RAM")]),
    ("negative-hr", "unanswerable", "Mức bảo hiểm cho nhân viên thử việc Hổ Phách là bao nhiêu?", [], [("nhan-su.md", "thử việc được nghỉ 2 ngày")]),
    ("negative-edu", "unanswerable", "Học bổng Sao Nam mở đơn ngày nào?", [], [("sao-nam.md", "Sao Nam là 3.65/4")]),
]

DOMAINS = {
    "cong-nghe.md": {"it"}, "da-chu-de.md": {"it", "finance"}, "giao-duc.md": {"education"},
    "hanh-chinh.md": {"policy"}, "hoc-bong-v1.md": {"education"}, "hoc-bong-v2.md": {"education"},
    "tai-chinh.md": {"finance"}, "y-te.md": {"health"}, "nhan-su.md": {"hr"}, "quy-dinh.md": {"policy"},
    "huong-dan.md": {"manual"}, "sao-nam.md": {"education"}, "may-chu-2025.md": {"it", "finance"},
    "may-chu-2026.md": {"it", "finance"}, "ghi-nhan.md": {"unknown"}, "nhieu-tu-khoa.md": {"education", "it"},
}
ALIASES = {
    "it": {"cong nghe", "it", "cntt", "may chu"}, "finance": {"tai chinh", "bieu phi", "phi thue"},
    "education": {"giao duc", "hoc bong"}, "policy": {"quy dinh", "hanh chinh"},
    "health": {"y te", "phong kham"}, "hr": {"nhan su"}, "manual": {"huong dan"},
}

# Rubric for the evaluator only. A source may use several topics but one domain field.
LABEL_RUBRIC = {
    "cong-nghe.md": ("may chu", "huong dan"), "da-chu-de.md": ("hoi lam", "so tay"),
    "giao-duc.md": ("chuong trinh", "thong bao"), "hanh-chinh.md": ("cu tru", "quy dinh"),
    "hoc-bong-v1.md": ("hoc bong", "quy dinh"), "hoc-bong-v2.md": ("hoc bong", "quy dinh"),
    "tai-chinh.md": ("chuyen khoan", "bieu phi"), "y-te.md": ("phong kham", "thong bao"),
    "nhan-su.md": ("nhan su", "chinh sach"), "quy-dinh.md": ("cong cam", "quy dinh"),
    "huong-dan.md": ("tram soi", "huong dan"), "sao-nam.md": ("hoc bong", "chinh sach"),
    "may-chu-2025.md": ("may chu", None), "may-chu-2026.md": ("may chu", None),
    "ghi-nhan.md": ("hop bong", "ghi nhan"), "nhieu-tu-khoa.md": ("may chu", "so tra cuu"),
}
QUERY_DOMAINS = dict(zip((case[0] for case in CASES), (
    "it", "it", "it", "education", "education", "education", "education", "it", "it",
    "hr", "hr", "hr", "hr", "finance", "policy", "manual", "it finance", "health manual", "unknown",
    "it", "hr", "education"), strict=True))
MISMATCH_CASES = {
    "entity": {"it-direct": [0], "educ-paraphrase": [0], "exact-v1": [1], "decimal": [0], "negation": [0]},
    "attribute": {"it-direct": [1], "it-synonym": [0], "manual": [0], "negative-it": [0], "negative-hr": [0]},
}


def fold(text):
    from app.services.document_service import normalized_words
    return " ".join(normalized_words(text))


def classify_label(label):
    words = f" {fold(label or '')} "
    return sorted(domain for domain, aliases in ALIASES.items() if any(f" {alias} " in words for alias in aliases))


def matches(row, anchor):
    return row["source"] == anchor[0] and anchor[1] in row["text"]


def label_scores(expected, predicted):
    classes = sorted(set().union(*expected, *predicted))
    scores = {}
    for label in classes:
        tp = sum(label in a and label in b for a, b in zip(expected, predicted, strict=True))
        fp = sum(label not in a and label in b for a, b in zip(expected, predicted, strict=True))
        fn = sum(label in a and label not in b for a, b in zip(expected, predicted, strict=True))
        scores[label] = {"support": tp + fn, "precision": tp / (tp + fp) if tp + fp else 0,
                         "recall": tp / (tp + fn) if tp + fn else 0,
                         "f1": 2 * tp / (2 * tp + fp + fn) if tp + fp + fn else 0}
    matrix = {}
    for a, b in zip(expected, predicted, strict=True):
        row = matrix.setdefault(" ".join(sorted(a)), {})
        column = " ".join(sorted(b))
        row[column] = row.get(column, 0) + 1
    return {"exact": mean(a == b for a, b in zip(expected, predicted, strict=True)),
            "macro": {key: mean(row[key] for row in scores.values()) for key in ("precision", "recall", "f1")},
            "by_label": scores, "confusion_matrix_label_sets": matrix}


def annotate(result):
    for filename, document in result["documents"].items():
        labels = document["labels"] or {}
        topic, document_type = LABEL_RUBRIC[filename]
        document["rubric"] = {"topic_cue": topic, "type_cue": document_type}
        document["rubric_checks"] = {
            "topic_match": any(topic in fold(text) for text in labels.get("topics", [])),
            "type_match": document_type in fold(labels.get("document_type") or "") if document_type else None,
            "keyword_count": len(labels.get("keywords", [])),
        }
    docs = list(result["documents"].values())
    result["classification"] = {"documents": label_scores([set(v["expected_domains"]) for v in docs],
                                                            [set(v["predicted_domain"]) for v in docs])}
    for identity, case in result["cases"].items():
        case["expected_query_domains"] = QUERY_DOMAINS[identity].split()
        for kind, groups in MISMATCH_CASES.items():
            if identity not in groups:
                continue
            anchors = [case["forbidden"][index] for index in groups[identity]]
            for mode, rows in case["rankings"].items():
                case["metrics"][mode][f"{kind}_mismatch@5"] = sum(
                    any(matches(row, anchor) for anchor in anchors) for row in rows[:5]) / 5
    query_rows = list(result["cases"].values())
    result["classification"]["test_only_query_proxy"] = label_scores(
        [set(v["expected_query_domains"]) for v in query_rows], [set(v["query_domain"]) for v in query_rows])

def measure(rows, required, forbidden):
    coverage = []
    relevant = []
    for row in rows:
        ids = {index for index, anchor in enumerate(required) if matches(row, anchor)}
        relevant.append(int(bool(ids - set(coverage))))
        coverage.extend(sorted(ids - set(coverage)))
    metrics = {}
    for k in (1, 3, 5, 10):
        prefix = rows[:k]
        seen = {i for i, anchor in enumerate(required) if any(matches(row, anchor) for row in prefix)}
        metrics[f"forbidden@{k}"] = sum(any(matches(row, anchor) for anchor in forbidden) for row in prefix) / k
        if required:
            metrics.update({f"recall@{k}": len(seen) / len(required), f"precision@{k}": sum(relevant[:k]) / k,
                            f"hit@{k}": int(bool(seen)), f"full_coverage@{k}": int(len(seen) == len(required))})
    if required:
        ideal = sum(1 / log2(i + 2) for i in range(min(len(required), 10)))
        metrics["mrr@10"] = next((1 / (i + 1) for i, hit in enumerate(relevant[:10]) if hit), 0)
        metrics["ndcg@10"] = sum(hit / log2(i + 2) for i, hit in enumerate(relevant[:10])) / ideal
    else:
        metrics["noise@5"] = min(len(rows), 5) / 5
    return metrics


def run(output):
    content = {name: (EXTRA[name].encode() if name in EXTRA else fixture(name)) for name in DOMAINS}
    for _, _, _, required, forbidden in CASES:
        assert all(span in content[name].decode() for name, span in required + forbidden)
    result = {"manifest": {name: {"sha256": sha256(data).hexdigest(), "domains": sorted(DOMAINS[name])}
                           for name, data in content.items()}, "cases": {}, "documents": {}}

    def save():
        output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf8")

    with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as client:
        owner = account(client, "phase08-benchmark", uuid4().hex)
        work = app.state.accounts.get(owner["id"])
        documents = {name: upload(client, name, data) for name, data in content.items()}
        result["index"] = await_index(client, timeout=90)
        assert result["index"]["mode"] == "hybrid", result["index"]
        version = result["index"]["model_version"]
        for name, doc in documents.items():
            settled = wait_labels(work, doc["memory_id"])
            labels = work.semantic.memory.get_item(doc["memory_id"])["metadata"]
            result["documents"][name] = {"labels": labels, "ready": settled, "expected_domains": sorted(DOMAINS[name]),
                "predicted_domain": classify_label((labels or {}).get("domain")) or ["unknown"]}

        def retrieve(question, keys=None):
            terms = search_terms(question)
            start = perf_counter()
            _, keyword = work.semantic.memory.recall(terms, keys)
            elapsed_keyword = perf_counter() - start
            start = perf_counter()
            vector = work.semantic.embedding.embed([question])[0]
            semantic = work.semantic.repository.neighbors(version, vector, 24, keys)
            elapsed_semantic = perf_counter() - start
            start = perf_counter()
            ranked = prioritize_evidence(question, fuse(keyword, semantic, terms), keyword)
            elapsed_rank = perf_counter() - start
            bare = lambda rows: [dict(row, metadata_json=None) for row in rows]
            without = prioritize_evidence(question, fuse(bare(keyword), bare(semantic), terms), keyword)
            return {"keyword": keyword, "semantic": semantic, "hybrid": ranked, "hybrid_no_labels": without}, {
                "keyword": elapsed_keyword, "semantic": elapsed_semantic,
                "hybrid": elapsed_keyword + elapsed_semantic + elapsed_rank}

        for identity, group, question, required, forbidden in CASES:
            rankings, elapsed = retrieve(question)
            result["cases"][identity] = {"group": group, "question": question, "answerable": bool(required),
                "required": required, "forbidden": forbidden, "structured_parts": evidence_questions(question),
                "query_domain": classify_label(question) or ["unknown"], "latency": elapsed, "rankings": rankings,
                "metrics": {mode: measure(rows, required, forbidden) for mode, rows in rankings.items()},
                "candidate_counts": {mode: len(rows) for mode, rows in rankings.items()},
                "keyword_semantic_overlap": len({row["chunk_id"] for row in rankings["keyword"]}
                                                & {row["chunk_id"] for row in rankings["semantic"]})}
            if not required:
                reply = turn(client, conversation(client, identity), question)
                result["cases"][identity]["grounded"] = reply
            save()
        v2 = next(case for case in json.loads((HERE / "cases/v2.json").read_text(encoding="utf8")) if case["id"] == "V2-034")
        doc = documents[v2["fixture"]]
        attachment = read_attachment(work.repository, doc["id"])
        plan = comparison_for(v2["question"])
        scoped = []
        for side, entity in enumerate(plan.entities):
            query = f"{plan.metric} cua {entity} la gi?"
            rankings, _ = retrieve(query, {attachment["processing_key"]})
            shortlist = match_sources(query, [attachment], rankings["hybrid"], hybrid=True)
            scoped.append({"query": query, "rankings": rankings, "shortlist": [s.model_dump() for s in shortlist],
                           "eligible": [s.model_dump() for s in scoped_candidates(plan, side, shortlist)]})
        cid = conversation(client, "V2-034")
        result["v2_034"] = {"ground_truth": v2, "plan": asdict(plan), "operands": scoped,
                            "grounded": turn(client, cid, v2["question"], document_id=doc["id"]),
                            "trace": latest(client, cid)["debug"]["events"]}
        selected = conversation(client, "V2-034 selected")
        client.put(f"/api/conversations/{selected}/document", json={"document_id": doc["id"]}).raise_for_status()
        response = client.post(f"/api/conversations/{selected}/messages", json={"question": v2["question"]})
        response.raise_for_status()
        result["v2_034"]["selected"] = {"http": response.status_code, "response": response.json()}
        result["v2_034"]["selected_trace"] = latest(client, selected)["debug"]["events"]
        annotate(result)
        result["aggregate"] = {}
        for mode in ("keyword", "semantic", "hybrid", "hybrid_no_labels"):
            metrics = [case["metrics"][mode] for case in result["cases"].values()]
            result["aggregate"][mode] = {key: mean(row[key] for row in metrics if key in row)
                                         for key in sorted({key for row in metrics for key in row})}
            if mode != "hybrid_no_labels":
                times = sorted(case["latency"][mode] for case in result["cases"].values())
                result["aggregate"][mode].update(p50_seconds=median(times), p95_seconds=times[(95 * len(times) + 99) // 100 - 1])
        save()
        print("Completed", len(result["cases"]), "fixed queries", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    run(parser.parse_args().output)
