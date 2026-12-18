import re
from collections import Counter
from contextlib import ExitStack
from io import BytesIO
from time import monotonic

import pdfplumber
import pymupdf
from pdfminer.pdfexceptions import PDFException
from pdfplumber.utils.exceptions import PdfminerException

from app.services.document_chunks import pipe_row
from app.services.pdf_ocr import needs_ocr, ocr_candidates

SCALED_VALUE = re.compile(r"\b\d+(?:[.,]\d+)?\s*/\s*\d+(?:[.,]\d+)?\b")
DECIMAL_VALUE = re.compile(r"\b\d+(?:[.,]\d+)+(?!\w|[.,]\d)")
IDENTIFIER = re.compile(r"\b[A-Za-z]+[-‐‑]\d+\b")
OCR_VALUES = (SCALED_VALUE, DECIMAL_VALUE, IDENTIFIER, re.compile(r"\b\d+\b"))
PLUMBER_ERRORS = (PdfminerException, PDFException, ValueError, IndexError, TypeError, RuntimeError)


def numbers(text: str, pattern) -> set[str]:
    return {re.sub(r"\s+", "", value.replace(",", ".")) for value in pattern.findall(text)}


def word_overlap(a: str, b: str) -> float:
    first = Counter(re.findall(r"[^\W\d_]+", a.casefold()))
    second = Counter(re.findall(r"[^\W\d_]+", b.casefold()))
    return sum((first & second).values()) / max(first.total(), second.total(), 1)


def ocr_result(first, second):
    text, confidence = first
    if not text or (len(text.split()) < 0.84 * len(second[0].split()) and second[1] >= confidence - 6):
        text, confidence = second
    warning = None
    if needs_ocr(text) or confidence < 82 or word_overlap(first[0], second[0]) < 0.72:
        warning = "Kết quả OCR thiếu chữ hoặc hai cách phân vùng không thống nhất."
    elif any(numbers(first[0], pattern) != numbers(second[0], pattern) for pattern in OCR_VALUES):
        warning = "Hai lượt OCR không thống nhất về số liệu hoặc mã. Cần đối chiếu bản gốc."
    return text, confidence, warning


def two_column_text(page) -> str | None:
    # Chỉ đổi thứ tự khi các khối chữ tạo thành hai cột tách biệt và cùng dải dọc.
    blocks = sorted((block for block in page.get_text("blocks") if block[6] == 0),
                    key=lambda block: block[0])
    if len(blocks) < 2:
        return None
    right_edge = 0
    for index, block in enumerate(blocks[1:], 1):
        right_edge = max(right_edge, blocks[index - 1][2])
        if block[0] - right_edge < 24:
            continue
        left, right = blocks[:index], blocks[index:]
        if min(max(b[3] for b in left), max(b[3] for b in right)) <= max(
            min(b[1] for b in left), min(b[1] for b in right)
        ):
            continue
        columns = [[b[4].strip().replace("\u00a0", " ") for b in sorted(column, key=lambda b: b[1])]
                   for column in (left, right)]
        # Các dòng rời không có câu hoàn chỉnh có thể thuộc bảng không đường kẻ.
        if all(any("\n" in block for block in column) or
               (len(column) > 1 and any(block.endswith((".", "!", "?")) for block in column))
               for column in columns):
            return "\n\n".join(block for column in columns for block in column)
    return None


def plumber_text(page) -> tuple[str, int]:
    text = page.extract_text() or ""
    if needs_ocr(text):
        # Có thể phát hiện đường kẻ bảng kể cả khi không đọc được chữ trong ô.
        tables = page.find_tables() if page.edges else []
        return text, sum(len(table.rows) >= 2 and len(table.columns) >= 2 for table in tables)
    tables = [table for table in page.find_tables()
              if len(table.rows) >= 2 and len(table.columns) >= 2]
    if not tables:
        return text, 0

    # Loại chữ trong các ô khỏi luồng văn bản, rồi chèn từng hàng vào vị trí của bảng.
    remaining = page.filter(lambda item: item["object_type"] != "char" or not any(
        x0 <= (item["x0"] + item["x1"]) / 2 <= x1 and
        top <= (item["top"] + item["bottom"]) / 2 <= bottom
        for x0, top, x1, bottom in (table.bbox for table in tables)
    ))
    parts, previous = [], None
    for line in remaining.extract_text_lines():
        gap = line["top"] - previous["bottom"] if previous else 0
        height = previous["bottom"] - previous["top"] if previous else 0
        prefix = "\n" if gap > max(4, height * 0.6) else ""
        parts.append((line["top"], prefix + line["text"]))
        previous = line
    for table in tables:
        rows = [pipe_row(row) for row in table.extract()]
        parts.append((table.bbox[1], "\n\n" + "\n".join(rows) + "\n\n"))
    return "\n".join(text for _, text in sorted(parts)), len(tables)


def page_text(page, alternative, can_ocr: bool) -> tuple[str, dict]:
    native = page.get_text(sort=True).strip()
    fallback, tables = "", 0
    if alternative is not None:
        try:
            fallback, tables = plumber_text(alternative)
        except PLUMBER_ERRORS:
            pass
    bad_native = needs_ocr(native)
    bad_fallback = needs_ocr(fallback)
    report = {"page": page.number + 1, "method": "PyMuPDF", "tables": 0, "warning": None}
    images = page.get_image_info()
    bounds = page.rect * page.derotation_matrix
    image_area = sum((pymupdf.Rect(image["bbox"]) & bounds).get_area() for image in images)
    has_image = image_area >= page.rect.get_area() * 0.20
    sparse_image = has_image and max(len(native.split()), len(fallback.split())) < 35

    if not sparse_image and (not bad_native or not bad_fallback):
        if not bad_fallback and (bad_native or tables or len(fallback.split()) > len(native.split()) * 1.12):
            report.update(method="pdfplumber", tables=tables)
        if not bad_native and not bad_fallback and (
            numbers(native, SCALED_VALUE) != numbers(fallback, SCALED_VALUE)
            or numbers(native, DECIMAL_VALUE) != numbers(fallback, DECIMAL_VALUE)
            or word_overlap(native, fallback) < 0.78
        ):
            report["warning"] = "Hai bộ đọc lớp chữ không thống nhất về nội dung hoặc số liệu."
        if not tables and not bad_native and report["method"] == "PyMuPDF":
            if columns := two_column_text(page):
                return columns, report
        return (fallback if report["method"] == "pdfplumber" else native), report

    if not (native or fallback or images or page.get_drawings()):
        report["method"] = "Trang trống"
        return "", report

    report["method"] = "Tesseract"
    report["ocr_trigger"] = ("sparse_image" if sparse_image else "unreliable_text" if native or fallback else "no_text")
    use_fallback = not bad_fallback or not native
    preview = fallback if use_fallback else native
    preview_method = ("pdfplumber" if use_fallback else "PyMuPDF") if preview else None
    if not can_ocr:
        report.update(warning="Đã vượt giới hạn OCR 12 trang.", preview_method=preview_method)
        return preview, report
    deadline = monotonic() + 35
    try:
        first, second = ocr_candidates(page, deadline=deadline)
    except ValueError as error:
        report.update(warning=str(error), preview_method=preview_method)
        return preview, report

    # PSM 3 giữ các khối theo bố cục. PSM 6 giúp đối chiếu và thay thế khi khối chữ bị bỏ nhiều.
    text, confidence, warning = ocr_result(first, second)
    if text and warning and page.rect.height > page.rect.width and not tables:
        successful = []
        for rotation in (90, 270):
            if monotonic() >= deadline:
                break
            try:
                rotated = ocr_result(*ocr_candidates(page, rotation=rotation, deadline=deadline))
            except ValueError:
                break
            if rotated[2] is None:
                successful.append((rotation, rotated))
        else:
            if len(successful) == 1:
                report["rotation"], (text, confidence, warning) = successful[0]
    report.update(confidence=round(confidence, 1), layout_warning="OCR có thể sai dấu hoặc bố cục.")
    if warning:
        report["warning"] = warning
    elif sparse_image and numbers(text, IDENTIFIER) & (numbers(native, IDENTIFIER) | numbers(fallback, IDENTIFIER)):
        report["warning"] = "OCR có thể đã đọc mã từ lớp chữ phủ trên ảnh. Cần đối chiếu bản gốc."
    elif not numbers(native, SCALED_VALUE).intersection(numbers(fallback, SCALED_VALUE)) <= numbers(text, SCALED_VALUE):
        report["warning"] = "OCR bỏ sót giá trị có trong cả hai bản trích xuất lớp chữ."
    elif tables:
        report["warning"] = "Trang cần OCR có ô bảng. Cần đối chiếu thứ tự và nội dung từng ô."
    if not text and preview:
        report["preview_method"] = preview_method
    return text or preview, report


def read_pdf(content: bytes, max_pages: int, max_chars: int) -> tuple[list[str], list[dict]]:
    pages, report = [], []
    total, ocr_pages = 0, 0
    try:
        with ExitStack() as stack:
            pdf = stack.enter_context(pymupdf.open(stream=content, filetype="pdf"))
            if not pdf.is_pdf or pdf.needs_pass:
                raise ValueError("Tệp không phải PDF hợp lệ hoặc đang được bảo vệ bằng mật khẩu.")
            if len(pdf) > max_pages:
                raise ValueError(f"PDF vượt quá giới hạn {max_pages} trang.")
            try:
                alternative = stack.enter_context(pdfplumber.open(BytesIO(content)))
                alternatives = {page.page_number: page for page in alternative.pages}
            except PLUMBER_ERRORS:
                alternatives = {}
            for page in pdf:
                text, entry = page_text(page, alternatives.get(page.number + 1), ocr_pages < 12)
                entry["status"] = ("needs_review" if entry["warning"] else "blank" if not text.strip() else "ok")
                ocr_pages += entry["method"] == "Tesseract"
                total += len(text)
                if total > max_chars:
                    raise ValueError(f"PDF vượt quá giới hạn {max_chars:,} ký tự.")
                pages.append(text)
                report.append(entry)
    except (pymupdf.FileDataError, RuntimeError) as error:
        raise ValueError("Không đọc được file PDF. Hãy kiểm tra lại file.") from error
    return pages, report
