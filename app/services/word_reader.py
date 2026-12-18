import os
import shutil
import subprocess
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from docx.oxml.ns import qn
from docx.table import Table
from lxml.etree import XMLSyntaxError

from app.services.document_chunks import pipe_row

OLE_SIGNATURE = bytes.fromhex("D0 CF 11 E0 A1 B1 1A E1")
MAX_EXPANDED_DOCX_BYTES = 25 * 1024 * 1024
MAX_CONVERTED_BYTES = 5 * 1024 * 1024


def read_docx(content: bytes) -> str:
    try:
        with ZipFile(BytesIO(content)) as package:
            parts = package.infolist()
            # DOCX là ZIP. Chặn trước khi thư viện giải nén hoặc đọc XML vào bộ nhớ.
            if len(parts) > 1000 or sum(part.file_size for part in parts) > MAX_EXPANDED_DOCX_BYTES:
                raise ValueError("Nội dung DOCX sau giải nén vượt quá giới hạn.")
            if "word/document.xml" not in package.namelist() or any(part.flag_bits & 1 for part in parts):
                raise ValueError("DOCX không hợp lệ hoặc có mật khẩu.")
        document = Document(BytesIO(content))
        try:
            numbering = document.part.numbering_part.element
        except (KeyError, NotImplementedError):
            numbering = None
        return word_body(document, numbering, {})
    except (BadZipFile, PackageNotFoundError, XMLSyntaxError, KeyError, RuntimeError, NotImplementedError) as error:
        raise ValueError("Không đọc được DOCX. Hãy kiểm tra lại file.") from error


def word_body(container, numbering, counters: dict) -> str:
    blocks = []
    for item in container.iter_inner_content():
        if isinstance(item, Table):
            rows = []
            seen = set()
            for row in item.rows:
                cells = [""] * row.grid_cols_before
                for cell in row.cells:
                    cells.append("" if cell._tc in seen else word_body(cell, numbering, counters))
                    seen.add(cell._tc)
                cells.extend([""] * row.grid_cols_after)
                rows.append(pipe_row(cells))
            blocks.append("\n".join(rows))
        else:
            style = item.style
            outline = item._p.xpath("./w:pPr/w:outlineLvl")
            visited = set()
            while not outline and style is not None and style.style_id not in visited:
                visited.add(style.style_id)
                outline = style.element.xpath("./w:pPr/w:outlineLvl")
                style = style.base_style
            level = int(outline[0].get(qn("w:val"), "9")) if outline else 9
            prefix = "#" * (level + 1) + " " if 0 <= level < 6 else ""
            blocks.append(prefix + list_prefix(item, numbering, counters) + item.text)
    return "\n\n".join(blocks)


def list_prefix(paragraph, numbering, counters: dict) -> str:
    # Word cất dấu đầu dòng và số thứ tự ngoài nội dung paragraph.text.
    properties = paragraph._p.pPr
    style = paragraph.style
    number = properties.numPr if properties is not None else None
    visited_styles = set()
    while number is None and style is not None and style.style_id not in visited_styles:
        visited_styles.add(style.style_id)
        properties = style.element.pPr
        number = properties.numPr if properties is not None else None
        style = style.base_style
    if number is None or number.numId is None or not number.numId.val:
        return ""
    number_id = number.numId.val
    level = min(8, max(0, number.ilvl.val)) if number.ilvl is not None else 0
    indent = "  " * level
    if numbering is None:
        return indent + "• "

    instance = numbering.xpath(f"./w:num[@w:numId='{number_id}']")
    if not instance:
        return indent + "• "
    abstract = instance[0].find(qn("w:abstractNumId"))
    if abstract is None:
        return indent + "• "
    abstract_id = int(abstract.get(qn("w:val"), "0"))
    override = instance[0].xpath(f"./w:lvlOverride[@w:ilvl='{level}']")
    levels = numbering.xpath(f"./w:abstractNum[@w:abstractNumId='{abstract_id}']/w:lvl[@w:ilvl='{level}']")
    overridden = override[0].find(qn("w:lvl")) if override else None
    definition = overridden if overridden is not None else (levels[0] if levels else None)
    if definition is None:
        return indent + "• "
    label = definition.find(qn("w:lvlText"))
    kind = definition.find(qn("w:numFmt"))
    if label is None or kind is None:
        return indent + "• "
    if kind.get(qn("w:val")) == "none":
        return ""
    if kind.get(qn("w:val")) == "bullet":
        marker = label.get(qn("w:val"), "")
        return indent + (marker if marker and not any("\ue000" <= c <= "\uf8ff" for c in marker) else "•") + " "
    if kind.get(qn("w:val")) != "decimal":
        return indent + "• "

    start = override[0].find(qn("w:startOverride")) if override else None
    if start is None:
        start = definition.find(qn("w:start"))
    key = (number_id, level)
    counters[key] = counters.get(key, int(start.get(qn("w:val"), "1")) - 1 if start is not None else 0) + 1
    pattern = label.get(qn("w:val"), f"%{level + 1}.")
    for index in range(level + 1):
        pattern = pattern.replace(f"%{index + 1}", str(counters.get((number_id, index), 1)))
    return indent + pattern + " "


def find_libreoffice() -> Path | None:
    configured = os.environ.get("LIBREOFFICE_PATH")
    if configured:
        path = Path(configured)
        return path.resolve() if path.is_file() else None

    for command in ("soffice.com", "soffice.exe", "soffice"):
        executable = shutil.which(command)
        if executable:
            return Path(executable).resolve()
    for variable in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        directory = os.environ.get(variable)
        if directory:
            path = Path(directory) / "LibreOffice" / "program" / "soffice.com"
            if path.is_file():
                return path
    return None


def read_legacy_doc(content: bytes) -> str:
    if not content.startswith(OLE_SIGNATURE):
        raise ValueError("File .doc không đúng định dạng Word cũ.")
    executable = find_libreoffice()
    if executable is None:
        raise ValueError("Để đọc .doc, hãy cài LibreOffice hoặc mở file và lưu lại dưới dạng .docx.")

    with TemporaryDirectory(prefix="chatbox-doc-") as directory:
        folder = Path(directory).resolve()
        source = folder / "document.doc"
        source.write_bytes(content)
        profile = folder / "profile"
        (profile / "user").mkdir(parents=True)
        # Hồ sơ riêng tránh ảnh hưởng phiên LibreOffice của người dùng và tắt macro từ file tải lên.
        (profile / "user" / "registrymodifications.xcu").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
            '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
            '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>'
            '</item></oor:items>',
            encoding="utf-8",
        )
        arguments = [str(executable), f"-env:UserInstallation={profile.as_uri()}", "--headless",
                     "--convert-to", "docx:Office Open XML Text", "--outdir", str(folder), str(source)]
        try:
            subprocess.run(arguments, capture_output=True, check=True, timeout=60,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError("LibreOffice không chuyển được .doc. Hãy kiểm tra file hoặc lưu lại thành .docx.") from error

        converted = folder / "document.docx"
        if not converted.is_file() or converted.stat().st_size > MAX_CONVERTED_BYTES:
            raise ValueError("LibreOffice không tạo được DOCX hợp lệ từ file .doc.")
        return read_docx(converted.read_bytes())
