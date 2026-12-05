"""Versioned, bilingual knowledge domains. Entries are maintained in source control."""

from dataclasses import dataclass
import re
import unicodedata

TAXONOMY_VERSION = "knowledge-domains-1"


@dataclass(frozen=True)
class Domain:
    id: str
    vi: str
    en: str
    description: str
    aliases: tuple[str, ...] = ()
    cues: tuple[str, ...] = ()


REGISTRY = (
    Domain("it", "Công nghệ thông tin", "Information Technology", "Software, data systems and networks",
           ("CNTT", "IT"), ("sql", "database", "cơ sở dữ liệu", "máy chủ", "server", "ram", "dns", "tls",
                          "phần mềm", "backup", "bản sao hệ thống", "mật khẩu", "xác thực hai lớp", "reverse proxy",
                          "transaction", "execution plan", "resolver", "ttl", "máy ảo", "tường lửa")),
    Domain("education", "Giáo dục", "Education", "Teaching, curriculum and academic administration",
           (), ("học bổng", "scholarship", "gpa", "tín chỉ", "sinh viên", "grade average", "học phần",
                "học phí", "chương trình đào tạo", "ngưỡng điểm", "first-year students", "academic rubric")),
    Domain("finance", "Tài chính và kế toán", "Finance and Accounting", "Payments, pricing, bookkeeping and financial controls",
           ("Tài chính", "Kế toán", "Finance", "Accounting"),
           ("chuyển khoản", "chuyển tiền", "phí giao dịch", "biểu phí", "phí gia hạn", "phí thuê",
            "đối soát", "sao kê", "ledger", "invoice", "invoices", "bank statements", "lương thử việc",
            "bảng lương", "hỗ trợ tài chính")),
    Domain("hr", "Nhân sự", "Human Resources", "Employment, recruitment and employee benefits",
           ("HR", "HRM"), ("hđlđ", "hợp đồng lao động", "thử việc", "nhân viên chính thức",
                           "nghỉ phép", "annual leave", "paid holiday", "employees", "parental leave",
                           "tuyển dụng", "phỏng vấn", "ứng viên", "quyền lợi nhân viên")),
    Domain("healthcare", "Y tế", "Healthcare", "Clinical practice, patients and care delivery",
           ("Sức khỏe",), ("phòng khám", "xét nghiệm", "bệnh nhân", "điều dưỡng", "hospital",
                            "triage", "patients", "nurses", "diagnosis", "đường huyết")),
    Domain("policy", "Luật và chính sách", "Law and Policy", "Regulatory obligations and public administration",
           ("Hành chính công",), ("giấy phép", "quy định hành chính", "cư trú", "thủ tục hành chính",
                                 "appeal", "regulation", "chỉ thị lưu hồ sơ", "docket number", "ngày hết hiệu lực")),
    Domain("business", "Kinh doanh và quản trị", "Business and Management", "Business operations and governance",
           ("Kinh doanh",), ("quản trị doanh nghiệp", "chiến lược kinh doanh", "supply chain", "governance",
                             "quản lý vận hành", "business strategy")),
    Domain("engineering", "Khoa học và kỹ thuật", "Science and Engineering", "Experimental science and engineering",
           (), ("rơ-le", "rơ le", "mạch điện", "ngắt nhiệt", "oscillator", "oscilloscope", "dòng điện",
                "calibration setpoint", "kỹ sư", "waveform")),
    Domain("general", "Tổng hợp", "General", "Useful general reference without a specialist subject"),
    Domain("unknown", "Chưa xác định", "Unknown", "Insufficient evidence for a domain"),
)


def folded(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text.casefold().replace("đ", "d"))
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return " ".join(re.findall(r"[^\W_]+", plain))


BY_ID = {domain.id: domain for domain in REGISTRY}
ALIASES = {folded(name): domain.id for domain in REGISTRY
           for name in (domain.id, domain.vi, domain.en, *domain.aliases)}
QUERY_CUES = {
    domain.id: tuple(f" {folded(cue)} " for cue in (domain.vi, domain.en, *domain.aliases, *domain.cues)
                     if cue not in {"IT"})
    for domain in REGISTRY if domain.id not in {"general", "unknown"}
}
DOCUMENT_CUES = {
    domain.id: tuple(sorted({folded(cue) for cue in domain.cues}, key=lambda cue: (-len(cue), cue)))
    for domain in REGISTRY if domain.cues
}


def classify_query(question: str) -> tuple[str, ...]:
    """Classify the resolved requirement without mutating it or inferring missing context."""
    text = f" {folded(question)} "
    return tuple(domain for domain, cues in QUERY_CUES.items()
                 if any(cue in text for cue in cues) or (domain == "it" and re.search(r"\bIT\b", question))) or ("unknown",)


def classification_body(text: str) -> str:
    # Common instruction-like lines cannot serve as a domain citation.
    instruction = re.compile(r"\b(?:phan loai|classify|categorize|gan nhan)\b")
    directive = re.compile(r"\b(?:hay|vui long|please|ignore|force|must|system|assistant)\b")
    clean = []
    for line in text.splitlines(keepends=True):
        normalized = folded(line)
        matched = instruction.search(normalized)
        if matched and (matched.start() == 0 or directive.search(normalized)):
            continue
        clean.append(line)
    return "".join(clean)


def canonical_metadata(proposal: str | None, windows: list[str], *, malformed: bool = False) -> dict:
    paragraphs = [line for window in windows for line in window.splitlines() if not line.lstrip().startswith("#")]
    body = f" {folded(' '.join(paragraphs))} "
    original = folded(proposal or "")
    proposed_id = ALIASES.get(original)
    basis = {}
    for identifier, cues in DOCUMENT_CUES.items():
        # Count distinct concepts. A short cue inside a longer match is not corroboration.
        matches = []
        for cue in cues:
            if f" {cue} " in body and not any(f" {cue} " in f" {other} " for other in matches):
                matches.append(cue)
        if (identifier == proposed_id and f" {original} " in body
                and any(f" {cue} " not in f" {original} " for cue in matches)):
            basis[identifier] = "model_and_body"
        elif len(matches) >= 2:
            basis[identifier] = "body_cues"
    domains = [{"id": d.id, "vi": d.vi, "en": d.en} for d in REGISTRY if d.id in (basis or {"unknown"})]
    return {"taxonomy_version": TAXONOMY_VERSION, "domains": domains,
            "domain_basis": basis,
            "classification_status": "malformed" if malformed else "classified" if basis else "undetermined"}
