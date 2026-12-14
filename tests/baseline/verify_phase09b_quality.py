"""Live acceptance probes for scoped facts, aggregation and cache invalidation."""

import argparse
import json
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

from phase02_support import account, client_for, isolated_data
from run_baseline import app, await_index, conversation, turn, upload
from verify_inspector import latest
from verify_phase09b_trace import DOCUMENTS, QUESTIONS
from app.models.chat import DocumentSource
from app.services.evidence_facts import verified_object_answer


def ready(client):
    index = await_index(client, timeout=120)
    if index["mode"] != "hybrid":
        raise RuntimeError(f"Hybrid indexing did not become ready: {index}")
    deadline = monotonic() + 120
    while monotonic() < deadline:
        rows = client.get("/api/memory").json()
        if rows and all(row.get("metadata") is not None for row in rows):
            return
        sleep(0.25)
    raise RuntimeError("Document metadata did not become ready")


def capture(client, question, cid=None):
    cid = cid or conversation(client, question)
    result = turn(client, cid, question)
    assert result["http"] == 200, result
    return {"actual": result, "trace": latest(client, cid)}


def grade(row, required=(), forbidden=(), *, conflict=False, cite=(), occurrences=None, missing=False):
    reply = row["actual"]["response"]
    response = reply["answer"].casefold()
    findings = {finding["status"] for finding in reply["evidence"]["findings"]}
    citations = {source["filename"] for source in reply["sources"]}
    checks = {
        "required": all(item.casefold() in response for item in required),
        "forbidden": not any(item.casefold() in response for item in forbidden),
        "conflict": ("conflict" in findings) == conflict,
        "citations": set(cite) <= citations,
        "missing": ("missing" in findings) == missing,
    }
    if occurrences:
        checks["occurrences"] = all(response.count(item.casefold()) == count for item, count in occurrences.items())
    row["checks"] = checks
    row["status"] = "PASS" if all(checks.values()) else "FAIL"
    return row


NV = (
    dict(required=("128 GB",), forbidden=("CPU", "2 TB"), occurrences={"128 GB": 1}),
    dict(required=("16 nhân", "24 nhân"), conflict=True, cite=("A.md", "B.md")),
    dict(required=("32 nhân",), forbidden=("16 nhân", "24 nhân", "48 nhân"), cite=("A.md",)),
    dict(required=("128 GB", "2 TB"), forbidden=("CPU",), cite=("B.md",)),
    dict(required=("36 tháng",), forbidden=("CPU", "2 TB"), cite=("A.md",)),
    dict(forbidden=("128 GB", "16 nhân", "24 nhân", "48 nhân", "2 TB", "36 tháng"), missing=True),
    dict(required=("128 GB",), forbidden=("CPU", "2 TB", "NV-733"), occurrences={"128 GB": 1}),
    dict(required=("128 GB", "16 nhân", "24 nhân", "2 TB", "36 tháng"), forbidden=("32 nhân", "48 nhân"),
         conflict=True, cite=("A.md", "B.md"), occurrences={"128 GB": 1}),
)

FIXTURES = {
    "Orion-A.md": """# Cụm Orion
Thiết bị OR_41 có RAM 2 GB.
Thiết bị OR_41 có CPU 4 lõi.
Thiết bị OR_42 có CPU 14 lõi.
Năm 2024, thiết bị OR_43 có RAM 3 GB.
Thiết bị OR_41 có ổ cứng 5 TB.""",
    "Orion-B.md": """# Cụm Orion
Thiết bị OR-41 có RAM 2000 MB.
Thiết bị OR-41 có CPU 8 lõi.
Năm 2025, thiết bị OR_43 có RAM 6 GB.
Thiết bị OR-44 có ổ cứng 7 TB.""",
}

INDEPENDENT = (
    ("equivalent", "Thiết bị OR-41 có bao nhiêu RAM?", dict(required=("2 GB",), cite=tuple(FIXTURES),
                                                           occurrences={"2 GB": 1}, forbidden=("2000 MB",))),
    ("conflict", "Thiết bị OR_41 có bao nhiêu lõi CPU?", dict(required=("4 lõi", "8 lõi"),
                                                              forbidden=("14 lõi",), conflict=True, cite=tuple(FIXTURES))),
    ("nearby_entity", "Thiết bị OR-42 có bao nhiêu lõi CPU?", dict(required=("14 lõi",), forbidden=("8 lõi",))),
    ("temporal", "Năm 2024, thiết bị OR-43 có bao nhiêu RAM?", dict(required=("3 GB",), forbidden=("6 GB",))),
    ("storage", "Thiết bị OR-41 có dung lượng ổ cứng bao nhiêu?", dict(required=("5 TB",), forbidden=("7 TB", "RAM"))),
    ("compound", "Thiết bị OR-41 có bao nhiêu RAM và dung lượng ổ cứng?", dict(required=("2 GB", "5 TB"))),
    ("partial", "Thiết bị OR-41 có bao nhiêu RAM và card đồ họa?", dict(required=("2 GB",), missing=True)),
    ("summary", "Thiết bị OR-41 có thông số kỹ thuật thế nào?", dict(required=("2 GB", "4 lõi", "8 lõi", "5 TB"),
                                                                     forbidden=("14 lõi", "7 TB"), conflict=True)),
    ("missing", "Thiết bị OR-41 có card đồ họa gì?", dict(missing=True, forbidden=("2 GB", "4 lõi", "5 TB"))),
    ("synonym", "Bộ nhớ của thiết bị OR-41 có dung lượng bao nhiêu?", dict(required=("2 GB",), forbidden=("lõi", "5 TB"))),
)


def main(output):
    result = {}

    def save():
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")

    for label, names in (("AB", tuple(DOCUMENTS)), ("BA", tuple(reversed(DOCUMENTS)))):
        with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as client:
            account(client, "quality-nv", uuid4().hex)
            for name in names:
                upload(client, name, DOCUMENTS[name].encode())
            ready(client)
            result[label] = [grade(capture(client, question), **checks) for question, checks in zip(QUESTIONS, NV)]
            result[label + "_repeat"] = {
                str(index + 1): [grade(capture(client, QUESTIONS[index]), **NV[index]) for _ in range(2)]
                for index in (1, 3)
            }
            print(label, [case["status"] for case in result[label]], flush=True)
            save()

    with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as client:
        account(client, "quality-orion", uuid4().hex)
        for name, sample in FIXTURES.items():
            upload(client, name, sample.encode())
        ready(client)
        result["independent"] = {}
        for name, question, checks in INDEPENDENT:
            result["independent"][name] = grade(capture(client, question), **checks)
        print("Independent", {name: row["status"] for name, row in result["independent"].items()}, flush=True)
        save()

        base = upload(client, "Cache.md", "Thiết bị CA-55 có RAM 10 GB.".encode())
        ready(client)
        q = "Thiết bị CA-55 có bao nhiêu RAM?"
        cid = conversation(client, q)
        first = grade(capture(client, q, cid), required=("10 GB",))
        cached = grade(capture(client, q, cid), required=("10 GB",))
        new = upload(client, "Cache-alt.md", "Thiết bị CA-55 có RAM 20 GB.".encode())
        ready(client)
        conflicted = grade(capture(client, q, cid), required=("10 GB", "20 GB"), conflict=True,
                           cite=("Cache.md", "Cache-alt.md"))
        client.delete(f"/api/documents/{new['id']}").raise_for_status()
        deleted = grade(capture(client, q, cid), required=("10 GB",), forbidden=("20 GB",))
        upload(client, "Cache.md", "Thiết bị CA-55 có RAM 30 GB.".encode(), replace=base["id"])
        ready(client)
        revised = grade(capture(client, q, cid), required=("30 GB",), forbidden=("10 GB", "20 GB"))
        result["cache"] = {"first": first, "cached": cached, "new_conflict": conflicted,
                           "deleted": deleted, "revised": revised}
        result["cache_checks"] = {
            "hit": cached["actual"]["response"]["cache_kind"] == "exact",
            "mutations_miss": all(not row["actual"]["response"]["cache_kind"] for row in (conflicted, deleted, revised)),
        }
        for index in range(7):
            sample = f"Thiết bị MR-57 có CPU 8 lõi. Nhật ký đối chiếu lô {index}."
            upload(client, f"rack-{index}.md", sample.encode())
        background = (
            "Hành lang phía bắc có cửa kính. Nhóm quản lý ghi biên bản về hệ thống đèn, "
            "lịch vệ sinh, chỉ dẫn phòng cháy và kế hoạch bàn giao chìa khóa. "
        )
        upload(client, "rack-outside.md", ("Thiết bị MR-57 có CPU 16 lõi. " + background * 4).encode())
        ready(client)
        outside = grade(capture(client, "Thiết bị MR-57 có bao nhiêu lõi CPU?"),
                        required=("8 lõi", "16 lõi"), conflict=True, cite=("rack-outside.md",))
        records = outside["trace"]["debug"]["evidence_trace"]["records"]
        seen_in_shortlist = any(source["filename"] == "rack-outside.md" for record in records
                                if record["stage"] == "shortlist" for source in record["candidates"])
        outside.update(counterpart_outside_shortlist=not seen_in_shortlist)
        result["outside_shortlist_live"] = outside
        with client_for(app) as other:
            account(other, "quality-other", uuid4().hex)
            isolation = grade(capture(other, q), missing=True, forbidden=("10 GB", "20 GB", "30 GB"))
            trace_id = revised["trace"]["id"]
            assert other.get(f"/api/developer/turns/{trace_id}").status_code == 404
        result["cache"]["isolated"] = isolation

    source = DocumentSource(filename="Primary.md", excerpt="Thiết bị KT-40 có CPU 8 lõi.")
    extra = DocumentSource(filename="Outside.md", excerpt="Thiết bị KT-40 có CPU 16 lõi.")
    reply = verified_object_answer("Thiết bị KT-40 có CPU bao nhiêu lõi?", [source], [extra])
    result["outside_shortlist"] = {"method": "deterministic pool boundary unit", "response": reply.model_dump(),
                                    "status": "PASS" if {s.filename for s in reply.sources} == {
                                        source.filename, extra.filename} else "FAIL"}
    save()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    main(parser.parse_args().output)
