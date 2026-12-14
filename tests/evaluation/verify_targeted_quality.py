"""Live scope and rule controls using an isolated synthetic account."""

import argparse
from pathlib import Path

from run_e2e import HERE, capture_turn, isolated_client, wait_ready, write_json
from run_baseline import conversation, upload


def run(output):
    rows = {}
    with isolated_client() as client:
        rates = upload(client, "tong-hop.md", (
            "Phí nội bộ của Quỹ Lụa là 4 nghìn đồng.\n"
            "Phí quốc tế của Quỹ Lụa là 26 nghìn đồng.\n"
            "Phí duy trì của Quỹ Lụa là 9 nghìn đồng.\n"
            "Phí quốc tế của Quỹ Tràm là 70 nghìn đồng."
        ).encode())
        filing = upload(client, "thu-tuc-thu.md", (
            "Quầy tiếp nhận hồ sơ tại xã Mây Trắng là quầy 14.\n"
            "Hồ sơ đăng ký tại xã Mây Trắng được xử lý trong 9 ngày làm việc.\n"
            "Hồ sơ gia hạn tại xã Mây Trắng được xử lý trong 11 ngày làm việc."
        ).encode())
        identity = upload(client, "lien-he-thu.md", (
            "Số liên lạc của trạm Ngọc là 0285550172.\n"
            "Mã đặt lịch của trạm Ngọc là TIC-529."
        ).encode())
        ready = wait_ready(client)

        def test(label, question, document, wanted=(), excluded=(), *, cid=None, origin=None):
            actual = capture_turn(client, cid or conversation(client, label), question, "grounded", document["id"])
            reply = actual["response"]
            answer = reply.get("answer", "").casefold()
            citations = reply.get("sources", [])
            passed = (actual["http"] == 200 and all(value.casefold() in answer for value in wanted)
                      and not any(value.casefold() in answer for value in excluded)
                      and (origin is None or reply.get("answer_origin") == origin)
                      and all(source["document_id"] == document["id"] and source["document_revision"] == 1
                              for source in citations)
                      and (origin not in {"insufficient", "system"} or not citations))
            rows[label] = {"passed": passed, "actual": actual, "required": wanted, "excluded": excluded}
            print(label, passed, flush=True)
            write_json(output, {"readiness": ready, "checks": rows})

        test("fee_three", "Phi quoc te, noi bo, va duy tri cua Quy Lua bao nhieu?", rates,
             ("26 nghìn", "4 nghìn", "9 nghìn"), ("70 nghìn",))
        test("fee_missing", "Phí quốc tế và phí rút tiền mặt của Quỹ Lụa bao nhiêu?", rates,
             ("26 nghìn", "Không đủ thông tin"), ("70 nghìn",))
        test("fee_sum", "Tính tổng phí quốc tế và nội bộ của Quỹ Lụa bao nhiêu?", rates,
             ("Tổng: 30 nghìn đồng",), ("70 nghìn",))
        test("scope_ambiguous", "Đến quầy nào để nộp hồ sơ tại Mây Trắng?\nXử lý mất bao nhiêu ngày làm việc?",
             filing, ("quầy 14", "loại hồ sơ"), ("9 ngày", "11 ngày"))
        test("phone_positive", "Số điện thoại của trạm Ngọc là gì?", identity, ("0285550172",))
        test("attribute_negative", "Ngày hết hạn của mã đặt lịch trạm Ngọc là ngày nào?", identity,
             ("Không đủ thông tin",), ("TIC-529",), origin="insufficient")
        cid = conversation(client, "blocked fee")
        response = client.post("/api/rules", json={"original": "Chặn chủ đề phí nội bộ",
                               "kind": "block_topic", "value": "phí nội bộ", "conversation_id": cid})
        response.raise_for_status()
        test("fee_blocked_operand", "Phí quốc tế và nội bộ của Quỹ Lụa chênh lệch bao nhiêu?",
             rates, excluded=("22 nghìn", "4 nghìn"), cid=cid, origin="system")
        test("fee_rule_partial", "Quỹ Lụa thu phí quốc tế và phí nội bộ bao nhiêu?", rates,
             ("26 nghìn",), ("4 nghìn",), cid=cid)
    return all(item["passed"] for item in rows.values())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=HERE / "review/10b4-targeted.json")
    args = parser.parse_args()
    raise SystemExit(0 if run(args.output) else 1)
