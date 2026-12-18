"""Deterministic projection of simple source tables. No arithmetic or model-generated cells."""
import json
import re

from app.models.chat import DocumentChatResponse, DocumentSource
from app.services.developer_debug import event
from app.services.document_chunks import table_cells
from app.services.document_service import NO_EVIDENCE, assess_evidence, normalized_words

COMMAND = re.compile(
    r"^(?:(?:m|ban|hay|vui long|giup minh|giup toi|cho toi) )*"
    r"(?:(?:chuyen|viet|trinh bay|ke|lap|tao|dua|lam|hien thi|tra loi)"
    r"(?: cau tra loi tren| noi dung tren| lai)?(?: thanh| duoi dang| theo dang| dang)? )bang\b")
POLITE = re.compile(r"(?: (?:giup|cho) (?:minh|toi|t|em|to)(?: xem)?| di| nhe| voi| duoc khong| cho de nhin)+$")
SUFFIX = re.compile(r" (?:duoi dang|theo dang|trinh bay dang|ke) bang$")
FILLER = set("hay giup cho toi minh t em xem cua cac tat ca va la bao nhieu nam trong tai lieu nay "
             "theo ve biet co nao gi duoc liet danh sach".split())


def table_request(question):
    text = POLITE.sub("", " ".join(normalized_words(question)))
    if re.search(r"\b(?:huong dan|cach|lam sao|ky thuat|khong|dung) (?:de |cach )?(?:ke|lap|tao|trinh bay) bang\b", text):
        return False
    return bool(COMMAND.match(text) or SUFFIX.search(text) or text in {"dang bang", "duoi dang bang"})


def table_only(question):
    text = POLITE.sub("", " ".join(normalized_words(question)))
    return bool(COMMAND.fullmatch(text) or text in {"dang bang", "duoi dang bang", "trinh bay dang bang"})


def markdown(blocks):
    def line(cells):
        return "| " + " | ".join(str(x).replace("\n", " ").replace("|", r"\|") for x in cells) + " |"

    result = []
    for block in blocks:
        if block["type"] == "text":
            result.append(block["content"])
        else:
            result.append("\n".join([line(block["columns"]), line(["---"] * len(block["columns"])),
                                     *(line(row) for row in block["rows"])]))
    return "\n\n".join(result)


def as_table(reply, items):
    blocks = []
    previous = None
    for source in reply.sources:
        if not source.table_number:
            continue
        header, body = source.excerpt.split("\n", 1)
        indices = source.column_indices
        headers, cells = table_cells(header), table_cells(body)
        columns = [headers[i] for i in indices]
        row = [cells[i] or "—" for i in indices]
        identity = (source.processing_key, source.table_number, indices)
        if previous != identity:
            blocks.append(dict(type="table", columns=columns, rows=[]))
            previous = identity
        blocks[-1]["rows"].append(row)
    if not blocks:
        blocks = [dict(type="table", columns=["STT", "Nội dung theo tài liệu"],
                       rows=[[str(i), value] for i, value in enumerate(items, 1)])]
    reply.blocks = blocks
    reply.answer = markdown(blocks)
    return reply


def candidates(repo, attachments, matches):
    if attachments:
        for doc in attachments:
            for chunk in doc["chunks"]:
                if chunk.table_row:
                    yield chunk.table_row, DocumentSource(
                        filename=doc["filename"], document_id=doc.get("document_id"), document_revision=doc.get("revision"),
                        processing_key=doc.get("processing_key"), page=chunk.page, excerpt=chunk.text, quote=chunk.text)
        return
    ids = sorted({m["memory_id"] for m in matches if m.get("memory_id")})
    if not repo or not ids:
        return
    # Expand to every row in a recalled table, even when the search top-k cuts it off.
    with repo.connect() as db:
        tables = db.execute("""SELECT t.*, i.id AS memory_id,i.source
            FROM document_tables t JOIN memory_items i USING(processing_key)
            JOIN document_texts d USING(processing_key)
            WHERE i.id IN (SELECT value FROM json_each(?))
            AND i.review_reason IS NULL AND d.review_reason IS NULL
            AND EXISTS (SELECT 1 FROM documents f WHERE f.processing_key=t.processing_key)
            ORDER BY i.id, t.table_number""",
                            (json.dumps(ids),))
        memory_id = None
        for table in tables:
            if memory_id != table["memory_id"]:
                memory_id = table["memory_id"]
                chunks = json.loads(db.execute("SELECT chunks_json FROM document_texts WHERE processing_key=?",
                                               (table["processing_key"],)).fetchone()[0])
                mapping = dict(db.execute("SELECT chunk_position,id FROM memory_chunks WHERE memory_id=?",
                                          (memory_id,)))
            columns = json.loads(table["columns_json"])
            for offset, cells in enumerate(json.loads(table["rows_json"])):
                pos = table["first_chunk"] + offset
                row = dict(number=table["table_number"], row=offset+1, columns=columns, cells=cells)
                if pos not in mapping or pos >= len(chunks) or chunks[pos].get("table_row") != row:
                    continue
                text = chunks[pos]["text"]
                yield row, DocumentSource(filename=table["source"], memory_id=table["memory_id"],
                    chunk_id=mapping[pos], processing_key=table["processing_key"], page=table["page"],
                    excerpt=text, quote=text)


def table_answer(question, attachments, matches, repo=None):
    wants_table = table_request(question)
    text = POLITE.sub("", " ".join(normalized_words(question)))
    if wants_table:
        text = "" if table_only(question) else SUFFIX.sub("", COMMAND.sub("", text))
    words = set(text.split())
    if words & {"khong", "sao", "chenh", "tang", "giam", "nhat", "hon"}:
        return None
    terms = words - FILLER
    years = {w for w in words if re.fullmatch(r"20\d\d", w)}
    groups = {}
    absent_year = False
    for row, source in candidates(repo, attachments, matches):
        headers, cells = row["columns"], row["cells"]
        label = 1 if len(headers) > 2 and normalized_words(headers[0]) == ["stt"] else 0
        labels = set(normalized_words(cells[label]))
        names = [set(normalized_words(h)) for h in headers]
        header_words = set.union(*names)
        if not terms and not (wants_table and attachments):
            continue
        if years and terms - years and (terms - years) <= header_words | labels and not years <= header_words:
            absent_year = True
        if not terms <= header_words | labels:
            continue
        if not wants_table and not (terms & labels and terms & header_words):
            continue
        # Verify both coordinates against the extracted row before projecting any cells.
        lines = source.excerpt.splitlines()
        if len(lines) != 2 or table_cells(lines[0]) != headers or table_cells(lines[1]) != cells:
            event("table_rejected", reason="row_mismatch", table=row["number"], row=row["row"])
            continue
        metric = terms - labels - names[label] - years
        selected = [i for i, name in enumerate(names) if i > label and
                    (not years or years & name) and metric <= name]
        if not selected or not (years | metric) <= set.union(*(names[i] for i in selected)):
            continue
        indices = list(range(label+1)) + selected
        source.table_number, source.row_number = row["number"], row["row"]
        source.column_indices = indices
        key = (source.processing_key, row["number"], tuple(indices))
        groups.setdefault(key, []).append((source, headers, cells, label, selected))
    if not groups:
        if absent_year and attachments and all(c.table_row for doc in attachments for c in doc["chunks"]):
            event("table_rejected", reason="year_not_in_table", years=sorted(years))
            return assess_evidence(DocumentChatResponse(answer=NO_EVIDENCE), question, "missing",
                                   "Bảng không có cột cho năm được hỏi.")
        return None
    blocks, sources = [], []
    for entries in groups.values():
        first = entries[0][0]
        if len(groups) > 1:
            blocks.append(dict(type="text", content=f"{first.filename} · Bảng {first.table_number}"))
        for source, headers, cells, label, selected in entries:
            sources.append(source)
            if not wants_table and len(entries) == 1 and len(selected) == 1:
                i = selected[0]
                value = cells[i] or "Chưa có dữ liệu"
                blocks.append(dict(type="text", content=f"{cells[label]} — {headers[i]}: {value}"))
            else:
                if source is first:
                    blocks.append(dict(type="table", columns=[headers[i] for i in source.column_indices], rows=[]))
                blocks[-1]["rows"].append([cells[i] or "—" for i in source.column_indices])
        event("table_verified", document_id=first.document_id, memory_id=first.memory_id,
              table=first.table_number, rows=[entry[0].row_number for entry in entries], columns=first.column_indices)
    reply = DocumentChatResponse(answer=markdown(blocks), blocks=blocks, sources=sources)
    if any(not cells[i] for entries in groups.values() for _, _, cells, _, selected in entries for i in selected):
        return assess_evidence(reply, question, "partial", "Một số ô trong bảng nguồn để trống.")
    return assess_evidence(reply, question, "supported", "Đã đối chiếu tiêu đề, hàng và ô với bảng nguồn.")
