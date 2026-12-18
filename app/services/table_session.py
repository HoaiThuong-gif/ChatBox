"""Per-conversation projections. State and the corresponding message commit together."""
import json
import re
from copy import deepcopy
from hashlib import sha256

from app.models.chat import DocumentChatResponse, DocumentSource
from app.repositories.semantic_cache_repository import sources_live
from app.services.conversation_context import folded
from app.services.developer_debug import event
from app.services.document_service import assess_evidence
from app.services.table_answers import candidates, markdown
from app.services.table_commentary import commentary
from app.services.table_math import calculate, cells_for, ranked
from app.services.turn_intent import missing

HISTORY = 8


def load_session(repo, conversation_id, scope, revision, rules):
    with repo.connect() as db:
        row = db.execute("""SELECT * FROM conversation_tables WHERE conversation_id=?""",
                         (conversation_id,)).fetchone()
        if not row:
            return {}, None
        data = json.loads(row["state_json"])
        version = row["message_id"]
        if data["scope"] != scope or data["revision"] != revision or data["rules"] != rules:
            return {}, version
        sources = [DocumentSource.model_validate(s) for r in data["active_table"]["rows"] for s in r["sources"]]
        if not sources_live(db, DocumentChatResponse(answer="", sources=sources)):
            return {}, version
        return data, version


def signature(data):
    if not data:
        return ""
    return sha256(json.dumps(data["active_table"], sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def pack(data, table, scope, revision, rules, action, rendered=None):
    rows = table["rows"]
    entities = [r["name"] for r in rows]
    state = dict(scope=scope, revision=revision, rules=rules, active_topic=table["metric"],
                 active_entities=entities, active_years=table["years"], active_metric=table["metric"],
                 active_format=table["format"], active_operation=action, active_table=table,
                 rendered_items=rendered if rendered is not None else entities,
                 document_ids=sorted({s["document_id"] for r in rows for s in r["sources"] if s["document_id"]}),
                 removed_stack=data.get("removed_stack", [])[-HISTORY:],
                 history_snapshots=data.get("history_snapshots", [])[-HISTORY:],
                 last_table_state=table if table["format"] == "table" else data.get("last_table_state"))
    return state


def make_row(name, pairs, years):
    cells, sources = {}, []
    for cell, source in pairs:
        year = cell["year"]
        if year not in years:
            continue
        if year in cells and (cells[year]["raw"], cells[year]["header_unit"]) != (cell["raw"], cell["header_unit"]):
            raise ValueError("Có nhiều giá trị cho cùng một ô. Hãy chọn tài liệu và điều kiện cụ thể.")
        cells[year] = cell
        record = source.model_dump()
        if record not in sources:
            sources.append(record)
    computed = calculate(*(cells.get(y) for y in years)) if len(years) == 2 else {}
    return dict(name=name, cells=cells, sources=sources, computed=computed)


def seed(reply, scope, revision, rules):
    if not reply.sources or not all(s.table_number for s in reply.sources):
        return None
    pairs = [(c, s) for s in reply.sources for c in cells_for(s) if c["column_index"] in s.column_indices]
    if len(reply.sources) > 300:
        return None
    if not pairs or len({c["metric"] for c, _ in pairs}) != 1:
        if len(reply.blocks) != 1 or reply.blocks[0]["type"] != "table":
            return None
        block = reply.blocks[0]
        if len(reply.sources) != len(block["rows"]):
            return None
        rows = [dict(name=values[0], values=values, sources=[source.model_dump()], computed={})
                for values, source in zip(block["rows"], reply.sources)]
        if len({r["name"] for r in rows}) != len(rows):
            return None
        table = dict(rows=rows, columns=block["columns"], metric=block["columns"][0],
                     years=[], diff=False, percent=False, sources=False, format="table")
        return pack({}, table, scope, revision, rules, "lookup")
    years = sorted({c["year"] for c, _ in pairs})
    grouped = {}
    for cell, source in pairs:
        grouped.setdefault(cell["row_label"], []).append((cell, source))
    try:
        rows = [make_row(name, values, years) for name, values in grouped.items()]
    except ValueError:
        return None
    table = dict(rows=rows, years=years, metric=pairs[0][0]["metric"], diff=False, percent=False,
                 sources=False, format="table" if any(b["type"] == "table" for b in reply.blocks) else "text")
    return pack({}, table, scope, revision, rules, "lookup")


def collect(repo, documents, recall, question, plan, previous, identify):
    old = previous.get("active_table", {})
    years = sorted(set(plan.years + old.get("years", [])))
    if not years or len(years) > 2:
        raise ValueError("Bạn muốn đối chiếu hai năm nào?")
    # Resolve each requested period independently. Constrain follow-ups to the active sources.
    active_keys = {s["processing_key"] for r in old.get("rows", []) for s in r["sources"]}
    subject = re.split(r"[?;]|,\s*(?:so với|tính|sắp xếp|kẻ bảng|ghi nguồn)", question, maxsplit=1, flags=re.I)[0]
    subject = re.sub(r"\b(?:năm\s+)?20\d\d\b", "", subject, flags=re.I)
    if old:
        subject = " ".join([old["metric"], *previous["active_entities"], subject])
    matches = []
    for year in years:
        matches.extend(recall(f"{subject.strip()} năm {year}"))
    if active_keys and not documents:
        matches = [m for m in matches if m.get("processing_key") in active_keys]
    catalog = {}
    for row, source in candidates(repo, documents, matches):
        source.table_number, source.row_number = row["number"], row["row"]
        source.column_indices = list(range(len(row["columns"])))
        for cell in cells_for(source):
            metric, name = cell["metric"], cell["row_label"]
            if not name or not metric:
                continue
            if old and folded(metric) != folded(old["metric"]):
                continue
            if not old and not set(folded(metric).split()) <= set(plan.text.split()):
                continue
            catalog.setdefault(metric, {}).setdefault(name, []).append((cell, source))
    if len(catalog) != 1:
        raise ValueError("Hãy chọn một bảng và nêu rõ chỉ tiêu cần so sánh.")
    metric, available = next(iter(catalog.items()))
    names = previous.get("active_entities", []).copy()
    found = []
    for name in available:
        m = re.search(r"\b" + re.escape(folded(name)) + r"\b", plan.text)
        if m:
            found.append((m.start(), name))
    for _, name in sorted(found):
        if name not in names:
            names.append(name)
    if not found and (not names or plan.command == "add"):
        if not names and re.search(r"\b(?:cac|tat ca) (?:nganh|dong|muc)\b", plan.text):
            names = list(available)
        else:
            raise ValueError("Bạn muốn tra dòng nào trong bảng?")
    # Do not silently ignore explicit unknown entities in an enumerated request.
    if not old and found:
        requested = re.split(r"\bnăm\s+20\d\d\b|\b20\d\d\b|\?", question, maxsplit=1, flags=re.I)[0]
        for fragment in re.split(r",|\bvà\b", requested, flags=re.I)[1:]:
            item = folded(fragment)
            if item and not any(re.search(r"\b" + re.escape(folded(n)) + r"\b", item) for n in names):
                raise ValueError(f"Chưa xác định được dòng “{fragment.strip()}”. Bạn có thể ghi rõ tên trong bảng?")
    if len(names) > 100:
        raise ValueError("Hãy chọn tối đa 100 dòng cho lần đối chiếu này.")
    rows = []
    identify([source for name in names for _, source in available.get(name, [])])
    for name in names:
        pairs = available.get(name, [])
        for cell, source in pairs:
            cell.update(document_id=source.document_id, revision=source.document_revision)
        rows.append(make_row(name, pairs, years))
    if not any(row["sources"] for row in rows):
        raise ValueError("Chưa có dữ liệu cho các năm đã chọn.")
    return dict(rows=rows, metric=metric, years=years, diff=len(years)==2,
                percent="percent" in plan.operations or old.get("percent", False),
                sources="sources" in plan.operations or old.get("sources", False),
                format="table" if "table" in plan.operations else old.get("format", "text"))


def format_result(table, plan, question, ollama, verbatim):
    years, rows, metric = table["years"], table["rows"], table["metric"]
    columns = table.get("columns") or ["Đối tượng"] + [f"{metric} {year}" for year in years]
    if table["diff"]:
        columns.append("Chênh lệch")
    if table["percent"]:
        columns.append("Thay đổi (%)")
    if table["sources"]:
        columns.append("Nguồn")
    matrix, sources, gaps, notes = [], [], [], []
    for row in rows:
        name, calc = row["name"], row["computed"]
        values = row.get("values", [name])
        for year in years:
            cell = row["cells"].get(year)
            raw = cell and cell["raw"]
            if not raw or raw in {"—", "-","N/A"}:
                gaps.append(f"{name} thiếu dữ liệu năm {year}.")
                values.append("Chưa có dữ liệu" if table["format"] == "summary" else "—")
            else:
                unit = cell["header_unit"] if not re.search(r"[^\d.,+\-\s]", raw) else ""
                values.append(f"{raw} {unit}".strip())
        if table["diff"]:
            values.append(calc.get("change", "—"))
            if not calc and all(x not in {"—","Chưa có dữ liệu"} for x in values[1:1+len(years)]):
                gaps.append(f"{name} chưa xác minh được số liệu cùng đơn vị.")
        if table["percent"]:
            values.append(calc.get("percent", "—"))
            if calc and "percent" not in calc:
                gaps.append(f"{name} không tính được tỷ lệ do giá trị gốc bằng 0.")
        links = []
        for record in row["sources"]:
            source = DocumentSource.model_validate(record)
            sources.append(source)
            links.append(f"[{len(sources)}] {source.filename}, bảng {source.table_number}, dòng {source.row_number}")
        if table["sources"]:
            values.append(", ".join(links) or "—")
        matrix.append(values)
        if plan.command in {"explain", "point"} or "detail" in plan.operations:
            if calc:
                notes.append(f"{name} — " + " · ".join(calc[k] for k in ("formula","rate_formula") if k in calc))
    blocks = []
    intro = comment = ""
    if "comment" in plan.operations and table["diff"] and not verbatim:
        intro, comment = commentary(ollama, rows, years, "detail" in plan.operations)
    if intro:
        blocks.append(dict(type="text", content=intro))
    if table["format"] == "table":
        blocks.append(dict(type="table", columns=columns, rows=matrix))
    else:
        lines = [values[0] + " — " + ", ".join(f"{key}: {value}" for key, value in zip(columns[1:], values[1:]))
                 for values in matrix]
        blocks.append(dict(type="text", content="\n".join(lines)))
    # Keep the calculation trail with the historical answer even after the active topic changes.
    if table["diff"]:
        blocks[-1]["provenance"] = [dict(label=row["name"], cells=row["cells"], computed=row["computed"])
                                    for row in rows]
    for text in ("\n".join(notes), comment, "\n".join(gaps) if table["format"] != "summary" else ""):
        if text:
            blocks.append(dict(type="text", content=text))
    reply = DocumentChatResponse(answer=markdown(blocks), blocks=blocks, sources=sources,
                                 answer_origin="mixed" if gaps else "memory")
    event("table_projection", operation=plan.command, rows=len(rows), missing=gaps,
          formulas=[r["computed"].get("formula") for r in rows])
    return assess_evidence(reply, question, "partial" if gaps else "supported",
                           "Đối chiếu từng ô nguồn và phép tính." if not gaps else " ".join(gaps))


def execute(repo, data, scope, revision, rules, documents, recall, question, plan, identify, ollama, verbatim):
    action = plan.command if data else ""
    data = deepcopy(data)
    history = data.setdefault("history_snapshots", [])
    removed = data.setdefault("removed_stack", [])
    old = data.get("active_table")
    table = deepcopy(old)
    try:
        if not action and re.search(r"\b(?:ngoai tru|tru nganh|khong tinh|khong lay|loai tru)\b", plan.text):
            raise ValueError("Bạn muốn giữ lại những dòng nào để so sánh?")
        if action == "undo":
            if not history:
                raise ValueError("Không còn bảng trước để khôi phục.")
            snapshot = history.pop()
            table, data["removed_stack"] = snapshot["table"], snapshot["removed"]
            data["last_table_state"] = table
        elif action == "table" and old["format"] == "summary" and data.get("last_table_state"):
            table = deepcopy(data["last_table_state"])
        elif action in {"remove", "restore", "sort", "table", "point", "summary", "explain"}:
            rows = table["rows"]
            if action in {"remove","restore","sort"}:
                history.append(dict(table=old, removed=list(removed)))
            if action in {"remove","point"}:
                visible = data["rendered_items"]
                if not 1 <= plan.index <= len(visible):
                    raise ValueError("Số thứ tự nằm ngoài các dòng đang hiển thị.")
                index = data["active_entities"].index(visible[plan.index-1])
                if action == "point":
                    row = rows[index]
                    focus = dict(table, rows=[row], format="text")
                    reply = format_result(focus, plan, question, ollama, verbatim)
                    data.update(rendered_items=[row["name"]], active_format="text", active_operation="point")
                    return reply, data
                if len(rows) == 1:
                    raise ValueError("Bảng chỉ còn một dòng.")
                removed.append(dict(index=index, row=rows.pop(index)))
            elif action == "restore":
                if not removed:
                    raise ValueError("Không còn dòng đã bỏ để khôi phục.")
                item = removed.pop()
                if item["row"]["name"] not in data["active_entities"]:
                    rows.insert(item["index"], item["row"])
            elif action == "explain" and not table["diff"]:
                raise ValueError("Cần hai năm để giải thích mức chênh lệch.")
            table["format"] = "summary" if action == "summary" else "table"
        else:
            table = collect(repo, documents, recall, question, plan, data, identify)
            if old and old["format"] == "table":
                history.append(dict(table=old, removed=list(removed)))
            if old and old["years"] != table["years"]:
                removed.clear()
        if "sort" in plan.operations:
            percent = bool(re.search(r"(?:theo|xep) (?:phan tram|ty le|ti le)", plan.text))
            valid, other = ranked(table["rows"], "ascending" in plan.operations, percent)
            if not valid:
                raise ValueError("Chưa có giá trị cùng đơn vị để sắp xếp.")
            table["rows"] = valid + other
        if action == "summary" and plan.index:
            display = dict(table, rows=table["rows"][:plan.index])
        else:
            display = table
        with repo.connect() as db:
            sources = [DocumentSource.model_validate(s) for r in table["rows"] for s in r["sources"]]
            if not sources_live(db, DocumentChatResponse(answer="", sources=sources)):
                raise ValueError("Nguồn đã thay đổi. Hãy hỏi lại với tài liệu hiện tại.")
        reply = format_result(display, plan, question, ollama, verbatim)
        state = pack(data, table, scope, revision, rules, action or "compare",
                     [r["name"] for r in display["rows"]])
        return reply, state
    except ValueError as error:
        event("table_clarification", reason=str(error))
        return missing(str(error), clarify=True), None
