"""Recognise operations at clause boundaries; model rewrites never select documents."""
import json
import re
from dataclasses import dataclass

from app.services.conversation_context import folded, numeric_values, preserved_atoms
from app.services.developer_debug import event
from app.services.ollama_service import OllamaError
from app.services.table_answers import table_request, table_only

OP = {
    "table": r"(?:ke|lap|tao|trinh bay (?:duoi )?dang|chuyen (?:lai )?thanh) bang\b",
    "sort": r"(?:sap xep|xep theo|tu cao xuong thap|tu thap den cao)\b",
    "sources": r"(?:(?:ghi|neu|trich|kem|dan) (?:ro )?nguon|nguon tung dong)\b",
    "comment": r"(?:nhan xet|danh gia)(?: chi tiet| ngan gon| xem| nganh| ket qua|$)",
    "detail": r"(?:giai thich |tra loi |trinh bay )?chi tiet(?! may)\b",
    "percent": r"(?:tinh (?:ca )?)?(?:ty le|phan tram|ti le)\b",
    "diff": r"(?:(?:tinh|giai thich|so sanh) (?:ca |chi tiet )?(?:muc )?(?:chenh lech|tang|giam)|so voi nam|so sanh ca)\b",
}
COMMANDS = {
    "undo": r"^(?:quay lai|khoi phuc) bang truoc",
    "restore": r"^them lai (?:nganh|dong|muc|hang)(?: luc nay| vua roi| da bo| truoc)?$",
    "remove": r"^bo (?:nganh|dong|hang|muc) (?:thu |so )?(\d+)(?: ra)?$",
    "point": r"^(?:giai thich|noi ro|lam ro) (?:chi tiet )?(?:y|dong|muc|nganh) (?:thu |so )?(\d+)$",
    "summary": r"^tom tat(?: lai)?(?: thanh (\d+) dong)?$",
    "sort": r"^sap xep\b",
    "explain": r"^(?:giai thich|noi ro|phan tich).*chenh lech",
    "compare": r"^(?:so sanh ca|so voi nam|so sanh voi nam)\b",
    "add": r"^(?:con|them) (?!lai\b)",
}


@dataclass
class Plan:
    text: str
    operations: tuple
    command: str = ""
    index: int = 0

    @property
    def compute(self):
        return bool({"diff", "percent", "sort"} & set(self.operations))

    @property
    def years(self):
        return sorted(set(re.findall(r"\b20\d\d\b", self.text)))


def detect(question):
    text = folded(question)
    clauses = [folded(s) for s in re.split(r"[,;?!.\n]+|\b(?:rồi|sau đó|và)\s+", question, flags=re.I)]
    ops = {op for op, pattern in OP.items() if any(re.match(pattern, part) for part in clauses)}
    if table_request(question):
        ops.add("table")
    if re.search(r"\b(?:tang|giam|chenh lech) (?:la )?bao nhieu\b|\bso voi nam 20\d\d", text):
        ops.add("diff")
    if "so sanh" in text and len(set(re.findall(r"\b20\d\d\b", text))) == 2:
        ops.add("diff")
    if "diff" in ops or "sort" in ops:
        if "phan tram" in text or "%" in question:
            ops.add("percent")
        if "tu cao xuong thap" in text or "tu thap den cao" in text:
            ops.add("sort")
    if re.search(r"\b(?:ghi|kem|neu) (?:ro )?nguon(?: tung dong)?$", text):
        ops.add("sources")
    if "comment" in ops and "chi tiet" in text:
        ops.add("detail")
    if "sort" in ops:
        ops.add("ascending" if re.search(r"tang dan|thap (?:len|den) cao", text) else "descending")
    plan = Plan(text, tuple(sorted(ops)))
    if table_only(question):
        plan.command = "table"
    else:
        for action, pattern in COMMANDS.items():
            if match := re.match(pattern, text):
                plan.command = action
                plan.index = int(match[1]) if match.groups() and match[1] else 0
                break
    return plan


GLUE = set("con thi sao va la gi bao nhieu cua cho biet hay nao ve o co the duoc".split())
NEGATION = {"khong", "chua", "cam", "never", "not", "without"}


def valid_rewrite(parts, result):
    if (not isinstance(result, list) or len(result) != len(parts) or len(result) > 6 or
            not all(isinstance(x, str) and 0 < len(x.strip()) <= 500 for x in result)):
        return False
    original = " ".join(parts)
    combined = " ".join(result)
    if numeric_values(original) != numeric_values(combined) or preserved_atoms(original) != preserved_atoms(combined):
        return False
    if len(set(map(folded, result))) != len(result):
        return False
    # A fragment may borrow only prior context. Never import a later subject or switch polarity.
    prior = set()
    prior_numbers = set()
    for before, after in zip(parts, result):
        needed, actual = set(folded(before).split()), set(folded(after).split())
        if (not needed - GLUE <= actual or not actual - GLUE <= needed | prior
                or needed & NEGATION != actual & NEGATION
                or not numeric_values(before) <= numeric_values(after)
                or (numeric_values(before) and numeric_values(before) != numeric_values(after))):
            return False
        if re.match(r"^(?:con|the con|vay con|the)\b", folded(before)):
            if not (actual - needed - GLUE) or (prior_numbers and not numeric_values(before)
                    and not numeric_values(after) == prior_numbers):
                return False
        prior_numbers = numeric_values(after)
        prior.update(needed)
    return True


def rewrite_fragments(ollama, parts):
    try:
        prompt = ("Viết lại từng vế thành câu hỏi độc lập, bổ sung chủ đề và năm còn thiếu từ vế trước. "
                  "Giữ nguyên thứ tự, đối tượng, phạm vi tài liệu, số liệu và phủ định. Không trả lời. "
                  "Chỉ xuất mảng JSON các chuỗi, một câu cho mỗi vế.")
        raw = ollama.structured_reply([{"role":"system", "content":prompt},
                                       {"role":"user", "content":json.dumps(parts, ensure_ascii=False)}],
                                      {"type":"array", "items":{"type":"string"},
                                       "minItems":len(parts), "maxItems":len(parts)})
        output = json.loads(raw)
        if valid_rewrite(parts, output):
            event("planner_rewrite", status="accepted", parts=output)
            return output
    except (OllamaError, ValueError, TypeError):
        pass
    event("planner_rewrite", status="rejected", reason="invalid_or_unverified_requirements")
    return None
