import re
from dataclasses import dataclass, field

CHUNK_CHARS = 650
# Chỉ lặp lại một câu ngắn khi một đoạn dài phải chia ở ranh giới câu.
OVERLAP_CHARS = CHUNK_CHARS // 6
ATX = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
LEGAL = re.compile(r"^(phần|chương|mục|điều|tiểu mục)\s+(?:\d+|[ivxlcdm]+)\b", re.IGNORECASE)
NUMBERED_HEADING = re.compile(r"^([IVXLCDM]+\.|\d+(?:\.\d+)+\.?)\s+[^\W\d_]")
NUMBERED_LABEL = re.compile(r"^\d+\.\s+[^\W\d_].*:$")
BULLET = re.compile(r"^(?:[-+*•–—]|\(?[a-zđ]\)|\(?\d+[.)])\s+", re.IGNORECASE)
SUBITEM = re.compile(r"^(?:[+*]|\(?[a-zđ]\))\s+", re.IGNORECASE)
SENTENCE_BREAK = re.compile(r"(?<=[.!?;])\s+(?=[^\W\d_]|[-+*•–—])")
NUMERIC_CONTINUATION = re.compile(r"^(?:[-–—•]\s+)?\d+(?:[.,/]\d+)+(?=\s|[;,:).]|$)")
INCOMPLETE = re.compile(r"(?:\b(?:từ|đến|là|gồm|theo|và|hoặc)\s*[:;]?|:)\s*$", re.IGNORECASE)
MARKDOWN_RULE = re.compile(r"^\|?\s*:?-{3,}:?(?:\s*\|\s*:?-{3,}:?)+\s*\|?$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


@dataclass(frozen=True)
class DocumentChunk:
    text: str
    page: int | None = None
    context: str = ""
    page_end: int | None = None
    table_row: dict | None = field(default=None, compare=False, kw_only=True)
    origins: tuple[tuple[int, str, str], ...] = field(default=(), compare=False)


def pipe_row(cells):
    # Delimit empty edge cells explicitly so whitespace normalization cannot drop them.
    values = [(cell or "").replace("\n", " ").replace("|", r"\|").strip() for cell in cells]
    text = " | ".join(values)
    return f"| {text} |" if values and (not values[0] or not values[-1]) else text


def table_cells(line):
    line = line.strip().removeprefix("|")
    if line.endswith("|") and not line.endswith(r"\|"):
        line = line[:-1]
    return [part.strip().replace(r"\|", "|") for part in re.split(r"(?<!\\)\|", line)]


def table_rows(lines, markdown):
    if len(lines) < 2:
        return
    rule = MARKDOWN_RULE.fullmatch(lines[1][0])
    if markdown and not rule:
        return
    headers = table_cells(lines[0][0])
    rows = [table_cells(line) for line, _ in lines[2 if rule else 1:]]
    if (len(headers) < 2 or not all(headers) or len(set(headers)) != len(headers)
            or not rows or any(len(row) != len(headers) for row in rows)
            or (rule and len(table_cells(lines[1][0])) != len(headers))):
        return
    # Bound expansion when a long header would be repeated thousands of times.
    if len(lines[0][0]) * len(rows) > 2_000_000:
        return
    return headers, rows


def heading_level(line: str) -> tuple[int, str] | None:
    if match := ATX.fullmatch(line):
        return len(match[1]), match[2]
    if len(line) > 110 or line.endswith((";", ",", "?")):
        return None
    if match := LEGAL.match(line):
        levels = {"phần": 1, "chương": 2, "mục": 3, "tiểu mục": 4, "điều": 5}
        return levels[match[1].casefold()], line
    if match := NUMBERED_HEADING.match(line):
        prefix = match[1].rstrip(".")
        return (3 if prefix.isalpha() else min(9, 3 + len(prefix.split(".")))), line
    if NUMBERED_LABEL.fullmatch(line):
        return 4, line
    if line.isupper() and any(c.isalpha() for c in line) and len(line.split()) <= 14 and "|" not in line:
        return 1, line
    return None


def prose_ranges(text: str):
    start = end = tail = cursor = 0
    sentences = [(match.start(), match.end()) for match in SENTENCE_BREAK.finditer(text)]
    for stop, following in [*sentences, (len(text), len(text))]:
        if end > start and stop - start > CHUNK_CHARS:
            yield start, end
            start = tail if end - tail <= OVERLAP_CHARS and stop - tail <= CHUNK_CHARS else cursor
        # Giữ nguyên câu dài nếu vẫn nằm trong phạm vi hai chunk thông thường.
        while stop - cursor > CHUNK_CHARS * 2:
            units = re.finditer(r"\d[\d.,/]*(?:\s+(?:%|[^\W\d_]+))?|\S+", text[cursor:cursor + CHUNK_CHARS * 2])
            fitting = [unit.end() for unit in units if unit.end() <= CHUNK_CHARS
                       and not re.search(r"\b(?:không|không được|không bắt buộc)$",
                                         text[cursor:cursor + unit.end()], re.I)]
            if not fitting:
                break
            cut = cursor + fitting[-1]
            yield start, cut
            cursor = cut
            while cursor < stop and text[cursor].isspace():
                cursor += 1
            start = cursor
        tail, end, cursor = cursor, stop, following
    if end > start:
        yield start, end


def split_table(lines: list[tuple[str, int | None]]):
    header_count = 2 if len(lines) > 1 and MARKDOWN_RULE.fullmatch(lines[1][0]) else 1
    group = lines[:header_count]
    size = sum(len(row) + 1 for row, _ in group)
    for row in lines[header_count:]:
        if len(group) > header_count and size + len(row[0]) > CHUNK_CHARS:
            yield group
            group = lines[:header_count]
            size = sum(len(text) + 1 for text, _ in group)
        group.append(row)
        size += len(row[0]) + 1
    yield group


def split_document(pages: list[str], reports: list[dict] | None = None,
                   *, markdown: bool = False) -> list[DocumentChunk]:
    chunks = []
    headings: list[tuple[int, str]] = []
    pending: list[tuple[str, int | None]] = []
    heading_only: tuple[str, int | None] | None = None
    is_table = False
    list_intro = ""
    code: list[tuple[str, int | None]] = []
    fence = ""

    table_number = 0

    def append(text, source_lines, table_row=None):
        positions = [page for _, page in source_lines if page is not None]
        start, end = (min(positions), max(positions)) if positions else (None, None)
        origins = tuple((i, reports[i - 1]["method"], reports[i - 1]["status"])
                        for i in range(start, end + 1)) if reports and start is not None else ()
        context = [title for _, title in headings]
        if list_intro:
            context.append(list_intro)
        if table_row:
            fields = [f"{key}: {value}" for key, value in zip(table_row["columns"], table_row["cells"])]
            context.append(f"Bảng {table_row['number']}, dòng {table_row['row']}: " + "; ".join(fields))
        chunks.append(DocumentChunk(text, start, " › ".join(context), end, origins, table_row=table_row))

    def flush():
        nonlocal heading_only, list_intro, table_number
        if is_table and (parsed := table_rows(pending, markdown)):
            table_number += 1
            headers, rows = parsed
            for index, (cells, line) in enumerate(zip(rows, pending[-len(rows):]), 1):
                append(pending[0][0] + "\n" + line[0], [pending[0], line],
                       dict(number=table_number, row=index, columns=headers, cells=cells))
        elif is_table and pending:
            for group in split_table(pending):
                append("\n".join(row for row, _ in group), group)
        elif pending:
            text = " ".join(line for line, _ in pending)
            offset = 0
            positions = []
            for line, page in pending:
                positions.append((offset, offset + len(line), page))
                offset += len(line) + 1
            index = 0
            for start, end in prose_ranges(text):
                while positions[index][1] <= start:
                    index += 1
                covered = []
                for position in range(index, len(positions)):
                    left, _, page = positions[position]
                    if left >= end:
                        break
                    if not covered or covered[-1][1] != page:
                        covered.append(("", page))
                append(text[start:end], covered)
        if pending:
            heading_only = None
            if not is_table and len(text) <= 180 and text.endswith(":") and not SUBITEM.match(text):
                list_intro = text
            pending.clear()

    for number, text in enumerate(pages, 1):
        page = number if reports is not None else None
        if reports and reports[number - 1]["status"] != "ok":
            flush()
            headings.clear()
            heading_only = None
            list_intro = ""
            continue
        lines = text.splitlines() if markdown else text.strip().splitlines()
        if page is not None:
            if lines and re.fullmatch(rf"(?:Trang\s+{number}|[-–—]\s*{number}\s*[-–—])", lines[-1].strip(), re.I):
                lines.pop()
            first = lines[0].lstrip() if lines else ""
            if is_table or (pending and (not first or re.search(r"[.!?;]$", pending[-1][0])
                                         or first[0].isupper() and not INCOMPLETE.search(pending[-1][0]))):
                flush()
        for raw in lines:
            if code:
                code.append((raw, page))
                marker = FENCE.fullmatch(raw)
                if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                    append("\n".join(line for line, _ in code), code)
                    code.clear()
                continue
            if markdown and (marker := FENCE.fullmatch(raw)) and (marker[1][0] == "~" or "`" not in marker[2]):
                flush()
                heading_only = None
                list_intro = ""
                fence = marker[1]
                code.append((raw, page))
                continue
            line = raw.strip()
            if not line:
                if pending and (markdown or is_table or not INCOMPLETE.search(pending[-1][0])):
                    flush()
                continue
            if pending and not is_table and NUMERIC_CONTINUATION.match(line) and INCOMPLETE.search(pending[-1][0]):
                line = BULLET.sub("", line, count=1)
                pending.append((line, page))
                continue
            table_row = "|" in line if markdown else " | " in raw
            heading = heading_level(line) if not table_row else None
            if heading:
                flush()
                list_intro = ""
                level, title = heading
                headings[:] = [(rank, parent) for rank, parent in headings if rank < level]
                headings.append((level, title))
                heading_only = title, page
                continue
            bullet = BULLET.match(line)
            if table_row != is_table or (not table_row and bullet):
                flush()
                if table_row or (bullet and not SUBITEM.match(line) and BULLET.match(list_intro.lstrip())):
                    list_intro = ""
            if not pending and not table_row and not bullet:
                list_intro = ""
            is_table = table_row
            pending.append((raw.rstrip() if markdown and bullet else line, page))
    flush()
    if code:
        append("\n".join(line for line, _ in code), code)
    if heading_only:
        append(heading_only[0], [heading_only])
    return chunks
