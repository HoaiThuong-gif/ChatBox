"""Source coordinates and exact arithmetic for year columns in verified tables."""
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext

from app.services.conversation_context import folded
from app.services.document_chunks import table_cells

SCALES = {"ty": 10**9, "trieu": 10**6, "nghin": 1000, "ngan": 1000}
MONEY = {"dong", "vnd", "d"}
YEAR = re.compile(r"\b20\d\d\b")


def unit_of(header):
    match = re.search(r"[\[(]([^][()]+)[])]\s*$", header)
    if match:
        return match[1].strip()
    match = re.search(r"\b(?:(?:triệu|nghìn|ngàn|tỷ)(?: đồng)?|đồng|VND|USD|kg|km|giờ)$|%$", header, re.I)
    return match[0] if match else ""


def quantity(value, header_unit):
    m = re.fullmatch(r"([+-]?\d+(?:[.,]\d+)*)(?:\s*([^\d]*))?", value.strip())
    if not m:
        return None
    raw, suffix = m.groups()
    if len(raw) > 25:
        return None
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", raw):
        raw = raw.replace(".", "")
    elif "," in raw:
        if "." in raw and not re.fullmatch(r"\d{1,3}(?:\.\d{3})+,\d+", raw):
            return None
        raw = raw.replace(".", "").replace(",", ".")
    try:
        number = Decimal(raw)
    except InvalidOperation:
        return None
    unit = (suffix or header_unit).strip()
    words = folded(unit).split()
    scale = SCALES.get(words[0], 1) if words else 1
    rest = words[1:] if scale != 1 else words
    if (rest and rest[0] in MONEY) or (scale != 1 and not rest):
        base = "đồng" + (" " + " ".join(rest[1:]) if len(rest) > 1 else "")
    else:
        base = " ".join(rest) or unit
    return dict(value=str(number * scale), scale=scale, unit=unit, base=base)


def cells_for(source):
    lines = source.excerpt.splitlines()
    if not source.table_number or len(lines) != 2:
        return []
    headers, row = map(table_cells, lines)
    if len(row) != len(headers):
        return []
    label = 1 if folded(headers[0]) == "stt" else 0
    result = []
    for i, header in enumerate(headers):
        years = YEAR.findall(header)
        if i <= label or len(years) != 1:
            continue
        unit = unit_of(header)
        metric = YEAR.sub("", header)
        if unit:
            metric = metric.replace(unit, "")
        metric = re.sub(r"\bnăm\b", "", metric, flags=re.I).strip(" ()[]-:")
        result.append(dict(document_id=source.document_id, revision=source.document_revision,
                           processing_key=source.processing_key, table_id=source.table_number,
                           row_index=source.row_number-1, column_index=i, row_label=row[label],
                           column_label=header, year=years[0], metric=metric, header_unit=unit,
                           raw=row[i], quantity=quantity(row[i], unit)))
    return result


def display(number):
    return format(number.normalize(), "f").replace(".", ",")


def calculate(left, right):
    if not left or not right:
        return {}
    a, b = left["quantity"], right["quantity"]
    if not a or not b or a["base"] != b["base"]:
        return {}
    with localcontext() as context:
        context.prec = 50
        old, new = Decimal(a["value"]), Decimal(b["value"])
        delta = new - old
        unit = b["unit"]
        result = dict(delta=str(delta), base=b["base"], inputs=[left, right],
                      formula=f"{new} − {old} = {delta} {b['base']}".strip(),
                      change=f"{display(delta / b['scale'])} {unit}".strip())
        if old != 0:
            pct = delta * 100 / old
            rounded = pct.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            result.update(rate=str(pct), percent=display(rounded)+"%",
                          rate_formula=f"({new} − {old}) / {old} × 100 ≈ {display(rounded)}%")
        return result


def ranked(rows, ascending=False, percent=False):
    key = "rate" if percent else "delta"
    valid = [r for r in rows if key in r["computed"]]
    if not percent and len({r["computed"]["base"] for r in valid}) > 1:
        return [], rows
    ordered = sorted(valid, key=lambda r: Decimal(r["computed"][key]), reverse=not ascending)
    return ordered, [r for r in rows if key not in r["computed"]]
