import os
import re
import shutil
import subprocess
from csv import QUOTE_NONE, DictReader
from io import StringIO
from math import sqrt
from pathlib import Path
from time import monotonic
from unicodedata import name

import pymupdf


def needs_ocr(text: str) -> bool:
    words = text.split()
    if not any(character.isalnum() for character in text):
        return True
    broken = re.findall(r"\w[~<>?{};\\]+\w|\ufffd|\(cid:\d+\)|[\ue000-\uf8ff]|Ã[\x80-\xbf]|á[º»]|[\x00-\x08\x0e-\x1f]", text)
    if len(broken) >= max(2, len(words) / 40):
        return True
    # Font lỗi có thể ánh xạ glyph sang chữ thuộc hệ chữ khác ngay trong một từ.
    mixed = 0
    for word in re.findall(r"[^\W\d_]{4,}", text):
        scripts = {name(character, "").split(" ", 1)[0] for character in word}
        if "LATIN" in scripts and len(scripts) > 1:
            mixed += 1
    return mixed >= max(2, len(words) / 40)


def ocr_candidates(page, *, rotation=0, deadline=None) -> list[tuple[str, float]]:
    configured = os.environ.get("TESSERACT_PATH")
    candidates = [
        configured or shutil.which("tesseract"),
        Path(__file__).resolve().parents[2] / ".venv" / "ocr" / "tesseract.exe",
        Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Tesseract-OCR" / "tesseract.exe",
    ]
    executable = next((Path(path) for path in candidates if path and Path(path).is_file()), None)
    if executable is None:
        raise ValueError("Trang PDF có lớp chữ lỗi hoặc là ảnh scan. Cần Tesseract OCR và dữ liệu tiếng Việt (vie).")
    area = page.rect.width * page.rect.height
    dpi = min(300, int(72 * sqrt(10_000_000 / max(area, 1))))
    if dpi < 85:
        raise ValueError("Kích thước trang PDF quá lớn để OCR an toàn. Hãy thu nhỏ trang trước.")
    matrix = pymupdf.Matrix(dpi / 72, dpi / 72).prerotate(rotation)
    image = page.get_pixmap(matrix=matrix, colorspace=pymupdf.csGRAY).tobytes("png")
    deadline = deadline if deadline is not None else monotonic() + 35
    candidates = []
    for segmentation in ("3", "6"):
        try:
            result = subprocess.run(
                [str(executable), "stdin", "stdout", "-l", "vie+eng", "--dpi", str(dpi), "--psm", segmentation, "tsv"],
                input=image, capture_output=True, check=True, timeout=max(0.01, deadline - monotonic()),
                env={**os.environ, "OMP_THREAD_LIMIT": os.environ.get("OMP_THREAD_LIMIT", "1")},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError("Không OCR được trang PDF. Kiểm tra Tesseract và các gói vie, eng rồi xử lý lại.") from error
        if b"Failed loading language" in result.stderr or b"Error opening data file" in result.stderr:
            raise ValueError("Tesseract thiếu dữ liệu ngôn ngữ vie hoặc eng. Hãy bổ sung rồi xử lý lại.")
        candidates.append(read_ocr_tsv(result.stdout.decode("utf-8")))
    return candidates


def read_ocr_tsv(output: str) -> tuple[str, float]:
    lines = {}
    confidence = []
    for row in DictReader(StringIO(output), delimiter="\t", quoting=QUOTE_NONE):
        if row["level"] != "5" or not row["text"] or not row["text"].strip():
            continue
        key = (row["block_num"], row["par_num"], row["line_num"])
        lines.setdefault(key, []).append(row["text"])
        confidence.append(float(row["conf"]))
    text, previous = [], None
    for key, words in lines.items():
        if previous is not None and previous[:2] != key[:2]:
            text.append("")
        text.append(" ".join(words))
        previous = key
    return "\n".join(text), sum(confidence) / len(confidence) if confidence else 0
