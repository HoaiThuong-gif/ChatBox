"""Conservative, full-question patterns for reusing an answer across paraphrases."""
import re
import unicodedata

GREEN = 0.93
YELLOW = 0.80
TOP_K = 16
SHORTLIST = 5

SUBJECT = r"(?:ngành )?(?P<entity>cntt|kế toán|kinh tế|quản trị kinh doanh|luật|marketing|kỹ thuật phần mềm)"
YEAR = r"(?: (?:năm )?(?P<year>(?:19|20)\d\d))?"
UNIT = r"(?: (?:mỗi|một|trên) (?P<unit>tín chỉ|học kỳ|năm))?"
PLACE = r"(?P<entity>thư viện|phòng đào tạo|phòng công tác sinh viên|phòng [a-z]?\d+)"
PATTERNS = [
    ("học phí", rf"(?:học phí|chi phí (?:theo )?học) (?:của )?{SUBJECT}{YEAR}{UNIT}(?: (?:là )?bao nhiêu(?: tiền)?)?"),
    ("học phí", rf"{SUBJECT}{YEAR} học phí{UNIT} (?:là )?bao nhiêu(?: tiền)?"),
    ("học phí", rf"(?:theo )?học {SUBJECT}{YEAR} (?:thì )?(?:cần |phải )?đóng bao nhiêu tiền{UNIT}"),
    ("tầng", rf"{PLACE} (?:được bố trí |nằm )?(?:ở|tại) tầng (?:nào|mấy|bao nhiêu)"),
    ("tầng", rf"(?:muốn |để )?(?:đến|tới) {PLACE} (?:thì )?(?:phải |cần )?lên tầng (?:nào|mấy|bao nhiêu)"),
    ("giờ", rf"{PLACE} (?P<action>mở|đóng) cửa (?:lúc |vào )?(?:mấy giờ|khi nào|lúc nào)"),
    ("giờ", rf"(?:giờ|thời gian) (?P<action>mở|đóng) cửa (?:của )?{PLACE}(?: là (?:khi nào|mấy giờ))?"),
    ("tín chỉ", rf"{SUBJECT}{YEAR} (?:cần |có |phải học )(?:học )?(?:mấy|bao nhiêu) tín chỉ"),
    ("tín chỉ", rf"số tín chỉ (?:của )?{SUBJECT}{YEAR}(?: là bao nhiêu)?"),
]


def normalize(value: str) -> str:
    text = unicodedata.normalize("NFC", " ".join(value.casefold().split()))
    return re.sub(r"\bcông nghệ thông tin\b", "cntt", text)


def intent(question: str) -> dict:
    text = re.sub(r"^(?:vui lòng |hãy |xin )?(?:cho tôi biết|cho biết)[: ,]+", "",
                  normalize(question).rstrip(" ?."))
    result = dict(version=1, complete=False, entity=None, attribute=None, action=None, unit=None,
                  numbers=re.findall(r"\d+(?:[.,]\d+)?", text),
                  identifiers=re.findall(r"\b[a-z]+[a-z\d-]*\d[a-z\d-]*\b", text),
                  negative=bool(re.search(r"\b(không|chưa|chẳng|cấm|not|never)\b", text)))
    for attribute, pattern in PATTERNS:
        if match := re.fullmatch(pattern, text):
            result.update(match.groupdict(), attribute=attribute, complete=True)
            break
    return result


def mismatch(current: dict, stored: dict) -> str | None:
    for field in ("negative", "identifiers", "year", "numbers", "entity", "attribute", "unit", "action", "version"):
        if current.get(field) != stored.get(field):
            return field + "_mismatch"
    if not current["complete"] or not stored.get("complete"):
        return "incomplete_intent"
    return None


def supports(slots: dict, reply) -> bool:
    """Require the same verified quote to carry all identifying terms."""
    terms = [slots.get(k) for k in ("entity", "attribute", "year", "unit", "action")]
    for source in reply.sources:
        if not source.quote:
            continue
        text = normalize(source.quote)
        if all(re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text) for term in terms if term):
            return True
    return False


def ranked_candidates(lexical, nearest, keyword_weight, vector_weight, constant):
    candidates = {}
    for branch, hits, weight in (("bm25", lexical, keyword_weight), ("cosine", nearest, vector_weight)):
        for position, (key, score) in enumerate(hits, 1):
            item = candidates.setdefault(key, {"id": key, "rrf": 0.0})
            item[branch] = score
            item[branch + "_rank"] = position
            item["rrf"] += weight / (constant + position)
    return sorted(candidates.values(), key=lambda item: (-item["rrf"], item["id"]))[:SHORTLIST]
