import re
import unicodedata

from app.models.chat import QuestionIntent
from app.repositories.chat_repository import ChatRepository
from app.services.document_comparison import fee_requirements, operation_for
from app.services.document_service import is_summary_request, normalized_words
from app.services.evidence_facts import IDENTIFIER, attributes_for, identifier_keys, without_identifiers
from app.services.evidence_units import UNIT_PATTERN
from app.services.ollama_service import OllamaError, OllamaService
from app.services.scoped_scores import score_scopes
from app.services.developer_debug import event

CONTEXT_CHARS = 2600
FOLLOW_UP = re.compile(
    r"^(?:the|con|vay|neu toi|neu minh|what about|and if|then|how about)\b|"
    r"\b(?:hai cap do|hai loai do|hai muc do|hai doi tuong do|noi do|"
    r"loai nay|thiet bi do|tai lieu do|quy trinh do|nguon do|cai do|no co|cua no|that one|those two)\b"
)
SHORT_REFERENCE = re.compile(r"^(?:bao nhieu|o dau|khi nao|la gi|the nao|co duoc khong|how much|where|when)\b")
NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
AMBIGUOUS_SCORE = re.compile(r"^diem\s+.+\bcap\b.+\b(?:bao nhieu|la gi)\b")
EXTRA_REQUEST = re.compile(r"\b(?:kem theo|dong thoi|ngoai ra|cung nhu|cho biet them|also|as well as)\b")
SECOND_REQUEST = re.compile(r"\b(?:va|and) (?:cho biet|neu ro|liet ke|giai thich|tinh|ma|dia chi|so luong|"
                            r"thoi han|thoi gian|dieu kien|muc phi|explain|calculate|list)\b")
EXPLICIT_CONDITION = re.compile(r"\b(?:chi khi|tru khi|ngoai tru|provided that|unless) (.+?)(?:[?;]|$)")
NEGATIVE = re.compile(r"\b(?:khong|cam|not|never|without)\b")
UNKNOWN = "Bạn có thể nói rõ đối tượng, tiêu chí hoặc điều kiện đang hỏi không?"
SCOPE_PHRASE = re.compile(r"\bcấp\s+([\w/ -]+?)(?=\s+(?:và cấp|là|thì|bao nhiêu|chênh lệch|có)\b|[?.,;]|$)", re.I)
SCOPE_SWITCH = re.compile(r"^(?:Thế|Còn|Vậy)\s+(cấp\s+[^?]+?)(?:\s+thì sao)?\??$", re.I)
SCOPE_COMPARE = re.compile(r"^(?:hai|cả hai) cấp đó chênh lệch bao nhiêu\??$", re.I)
PERSONAL_NUMBER = re.compile(r"^nếu (?:tôi|mình|em) (?:được|có|đạt) (\d+(?:[.,]\d+)?)(?:/([\d.,]+))? thì sao\??$", re.I)
TRAILING_ASK = re.compile(r"\s+(?:là bao nhiêu|chênh lệch bao nhiêu)\??$", re.I)
SAME_REFERENT = re.compile(r"^(?:thế|còn|vậy)\s+([^?]{2,50}?)\s+(?:đó|ấy|này)\s+thì sao\??$", re.I)
SHORT_CLARIFICATION = re.compile(r"^(?:diem hoc tap|diem ren luyen|gpa|tren thang|thang diem)\b")
ATTRIBUTE = re.compile(
    r"^(?:ma|dia chi|so luong|thoi han dang ky|thoi han|thoi gian|han dang ky|muc phi|hoc phi|"
    r"chi tieu|dieu kien|quyen loi|chi phi|yeu cau|tieu chi|nguong|code|deadline|cost|requirements?)\b"
)
ASK = re.compile(
    r"\b(?:bao nhieu|la gi|the nao|o dau|khi nao|ngay nao|bao lau|tai sao|co .+ khong|"
    r"how many|how much|what|which|where|when|why|who)\b|^(?:ai|o dau|co can)\b"
)
ASK_TAIL = re.compile(r"\s+là (?:gì|bao nhiêu|ngày nào)\s*\??$", re.I)
QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”|‘[^’\n]*’|\([^()\n]*\)')
SEPARATOR = re.compile(r"\s+(?:và|va|and)\s+|,\s+", re.I)
CONSTRAINT = re.compile(r"\b(?:neu|chi khi|tru khi|ngoai tru|truong hop|provided that|unless|if|hoac|or)\b")
HAS_POSSESSIVE = re.compile(r"\s+của\s+(.+)", re.I)
REPEATED_POSSESSIVE = re.compile(r"^(.+?\s+của\s+.+?)\s+và\s+(của\s+.+)$", re.I)
IDENTIFIER_OWNER = re.compile(r"^mã\s+(.+)", re.I)
REFERENCE_SWITCH = re.compile(r"^(?:thế|còn|vậy)\s+(.+?)\s+thì sao\??$", re.I)
EXPLICIT_YEAR = re.compile(r"\bnăm\s+((?:19|20)\d{2})\b", re.I)
WORD = re.compile(r"[^\W\d_]+")
PRESERVED_ATOM = re.compile(
    r"(?<!\w)(?:[A-Za-z]+[-_]\d[\w-]*|[A-Za-z]+\d[\w-]*|"
    r"\d+(?:[.,:/-]\d+)*(?:\s*(?:%|(?:GB|MB|kg|km|đồng|điểm|ngày|tháng|năm|giờ|phút|tín chỉ)\b))?)(?!\w)"
)


def folded(text: str) -> str:
    return " ".join(normalized_words(text))


def evidence_questions(question: str) -> list[str]:
    """Split recognizable requests while retaining original words and their constraints."""
    masked = QUOTED.sub(lambda match: "X" * len(match[0]), question)
    boundaries = list(re.finditer(r"(?<=\?)\s*|[;\n]+", masked))
    parts = []
    start = 0
    for boundary in boundaries:
        if (part := question[start:boundary.start()].strip()) and folded(part):
            parts.extend(coordinated_requests(part))
        start = boundary.end()
    if part := question[start:].strip():
        parts.extend(coordinated_requests(part))
    for index in range(1, len(parts)):
        original = parts[index]
        parts[index] = inherit_processing_scope(parts[index - 1], original)
        if original != parts[index]:
            event("requirement_context", original_requirement=original, effective_requirement=parts[index])
    return parts or [question]


def inherit_processing_scope(previous: str, current: str) -> str:
    """Carry an explicit filing location to a bare processing-time question."""
    if not re.fullmatch(r"(?:(?:ho so (?:do|nay)|viec nay) )?xu ly (?:mat )?bao nhieu ngay(?: lam viec)?",
                        folded(current)):
        return current
    if not re.search(r"\bnop ho so\b", folded(previous)):
        return current
    location = re.search(r"\b(?:tại|tai|ở|o)\s+(.+?)\s*\??$", previous, re.I)
    if not location or re.search(r"\b(?:va|hoac|neu)\b", folded(location[1])):
        return current
    return f"Thời gian xử lý hồ sơ tại {location[1]} là bao nhiêu ngày làm việc?" if (
        "ngay lam viec" in folded(current)
    ) else f"Thời gian xử lý hồ sơ tại {location[1]} là bao nhiêu ngày?"


def independent_rule_requirements(question: str) -> list[str]:
    """Resolve a shared owner only for a simple list of attributes."""
    if (operation_for(question) or is_summary_request(question) or QUOTED.search(question)
            or CONSTRAINT.search(folded(without_identifiers(question)))):
        return [question]
    body = question.strip().rstrip(".?")
    head = re.match(r"(?:(?:hãy|hay)\s+)?(?:cho (?:(?:tôi|toi) )?(?:biết|biet)|nêu|neu)\s+", body, re.I)
    tail = re.search(r"\s+(?:(?:là|la)\s+)?(?:bao nhiêu|bao nhieu|bao lâu|bao lau|gì|gi)"
                     rf"(?:\s+(?:{UNIT_PATTERN}))?$", body, re.I)
    if head or tail:
        start = head.end() if head else 0
        end = tail.start() if tail else len(body)
        request = body[start:end]
        subject = re.match(r"(.+?)\s+(?:có|co)\s+", request, re.I)
        prefix = subject[1] if subject and identifier_keys(subject[1]) else None
        if prefix:
            request = request[subject.end():]
        parts = re.split(r"\s+(?:và|va|and)\s+|\s*[,;]\s*(?:(?:và|va|and)\s+)?", request, flags=re.I)
        scoped = [re.split(r"\s+(?:của|cua)\s+", part.strip(), maxsplit=1, flags=re.I) for part in parts]
        labels = [part[0] for part in scoped]
        kinds = [next(iter(found)) if len(found := attributes_for(label)) == 1 else folded(label)
                 for label in labels]
        if (2 <= len(parts) <= 6 and
                all((ATTRIBUTE.match(folded(label)) or len(attributes_for(label)) == 1)
                    and not ASK.search(folded(label)) and not identifier_keys(label) for label in labels)):
            # Only the final explicit owner may scope a bare list. Earlier named owners
            # require every item to carry its own scope.
            shared_owner = scoped[-1][1] if len(scoped[-1]) == 2 and all(len(part) == 1 for part in scoped[:-1]) else None
            if (prefix and all(len(part) == 1 for part in scoped)) or shared_owner or all(len(part) == 2 for part in scoped):
                owners = [part[1] if len(part) == 2 else shared_owner or prefix for part in scoped]
                suffix = tail[0] if tail else " là bao nhiêu"
                if len({(kind, folded(owner)) for kind, owner in zip(kinds, owners, strict=True)}) == len(parts):
                    return [f"{label} của {owner}{suffix}?" for label, owner in zip(labels, owners, strict=True)]
    return evidence_questions(question)


def coordinated_requests(question: str) -> list[str]:
    if is_summary_request(question) or operation_for(question) or CONSTRAINT.search(folded(without_identifiers(question))):
        return [question]
    if request := fee_requirements(question):
        owner, labels = request
        return [f"{label} của {owner} là bao nhiêu?" for label in labels]
    # When the first request explicitly names an asset, carry it into a trailing attribute.
    subject = IDENTIFIER.search(question)
    if subject and len(identifier_keys(question)) == 1 and not QUOTED.search(question):
        for separator in SEPARATOR.finditer(question, subject.end()):
            left = question[:separator.start()].strip()
            right = question[separator.end():].strip().rstrip("?")
            left_attributes, right_attributes = attributes_for(left), attributes_for(right)
            if ASK.search(folded(left)) and len(left_attributes) == len(right_attributes) == 1 and (
                left_attributes != right_attributes and not IDENTIFIER.search(right) and not ASK.search(folded(right))
            ):
                return [left + "?", f"{right} của {subject[0]} là bao nhiêu?"]
    tail = ASK_TAIL.search(question)
    body = question[:tail.start()] if tail else question.rstrip("?")
    if tail and (repeated := REPEATED_POSSESSIVE.fullmatch(body)) and not QUOTED.search(body):
        first_owner = HAS_POSSESSIVE.search(repeated[1])
        if first_owner and not ASK.search(folded(repeated[1])) and not HAS_POSSESSIVE.search(repeated[2]):
            attribute = repeated[1][:first_owner.start()]
            return [repeated[1] + tail[0], f"{attribute} {repeated[2]}{tail[0]}"]
    masked = QUOTED.sub(lambda match: "X" * len(match[0]), body)
    parts = []
    start = 0
    for separator in SEPARATOR.finditer(masked):
        left, right = body[start:separator.start()], body[separator.end():]
        left_text, right_text = folded(left), folded(right)
        explicit = ASK.search(left_text) and ASK.search(right_text)
        shared = (ATTRIBUTE.match(right_text) and (tail or question.endswith("?") or ASK.search(left_text))
                  and (ATTRIBUTE.match(left_text) or ASK.search(left_text) or " và " in separator[0].casefold()))
        if left_text and right_text and (explicit or shared):
            parts.append(left.strip())
            start = separator.end()
    if not parts:
        return [question]
    parts.append(body[start:].strip())
    scopes = [match[1] for part in parts if (match := HAS_POSSESSIVE.search(part)) and not ASK.search(folded(part))]
    if not scopes:
        # Identifier requests often name the shared subject directly after the attribute.
        scopes = [match[1] for part in parts if (match := IDENTIFIER_OWNER.fullmatch(part))
                  and len(match[1].split()) >= 2 and not ASK.search(folded(part))]
    scope = scopes[0] if len(scopes) == 1 else None
    result = []
    for part in parts:
        if not ASK.search(folded(part)):
            if scope and scope.casefold() not in part.casefold() and (
                ATTRIBUTE.fullmatch(folded(part)) or not ATTRIBUTE.match(folded(part)) and not named_spans(part)
            ):
                part = f"{part} của {scope}"
            part += tail[0] if tail else "?"
        result.append(part)
    return result


def preserved_atoms(text: str) -> set[str]:
    return {"".join(match[0].split()) for match in PRESERVED_ATOM.finditer(text)}


def shared_scope_terms(question: str) -> tuple[set[str], set[str]] | None:
    """Return the attribute and owner anchors of a short, explicitly scoped request."""
    tail = ASK_TAIL.search(question)
    if tail and (owner := HAS_POSSESSIVE.search(question[:tail.start()])):
        attribute = question[:owner.start()]
        if not ASK.search(folded(attribute)) and not operation_for(attribute):
            return set(normalized_words(attribute)), set(normalized_words(owner[1]))
    return None


def named_spans(text: str) -> list[tuple[int, int]]:
    spans = []
    for word in WORD.finditer(text):
        if word[0].istitle():
            if spans and text[spans[-1][1]:word.start()].isspace():
                spans[-1] = (spans[-1][0], word.end())
            else:
                spans.append(word.span())
    return [(start, end) for start, end in spans if start or " " in text[start:end]]


def replace_reference(question: str, previous: str) -> str | None:
    switch = REFERENCE_SWITCH.fullmatch(question)
    if not switch or len(evidence_questions(previous)) != 1 or operation_for(previous):
        return None
    target = switch[1]
    if new_year := EXPLICIT_YEAR.fullmatch(target):
        years = list(EXPLICIT_YEAR.finditer(previous))
        if len(years) == 1:
            start, end = years[0].span(1)
            return previous[:start] + new_year[1] + previous[end:]
        return None
    before, after = named_spans(previous), named_spans(target)
    if not after and target.istitle() and WORD.fullmatch(target):
        after = [(0, len(target))]
    if len(before) != 1 or len(after) != 1 or after[0][1] != len(target):
        return None
    start, end = before[0]
    prefix = folded(target[:after[0][0]])
    if prefix and not folded(previous[:start]).endswith(prefix):
        return None
    return previous[:start] + target[after[0][0]:] + previous[end:]


def bounded_messages(repo: ChatRepository, conversation_id: int) -> list[dict]:
    budget = CONTEXT_CHARS
    messages = []
    for row in reversed(repo.recent_context(conversation_id, grounded=False)):
        content = row["content"][:budget]
        messages.append({"role": row["role"], "content": content})
        budget -= len(content)
        if budget <= 0:
            break
    return list(reversed(messages))


def numeric_values(text: str) -> set[str]:
    return {n.replace(",", ".") for n in NUMBER.findall(text)}


def previous_intent(row: dict, revision: int) -> str:
    if row["memory_revision"] != revision:
        return row["content"]
    return row["intent"] or row["content"]


def inherit_scope(question: str, history: list[dict]) -> QuestionIntent | None:
    """Deterministic substitutions where the user supplies a scope or selects two named scopes."""
    recent = history[0]
    base = recent["intent"]
    scopes = list(SCOPE_PHRASE.finditer(base))
    if not scopes or not score_scopes(base):
        return None
    if switch := SCOPE_SWITCH.fullmatch(question):
        if len(scopes) == 1:
            return QuestionIntent(question=SCOPE_PHRASE.sub(switch[1], base, count=1))
    if SCOPE_COMPARE.fullmatch(question) and len(scopes) == 1 and len(history) > 1:
        older = history[1]["intent"]
        other = list(SCOPE_PHRASE.finditer(older))
        if len(other) == 1 and SCOPE_PHRASE.sub("cấp", older).casefold() == SCOPE_PHRASE.sub("cấp", base).casefold():
            if other[0][0].casefold() != scopes[0][0].casefold():
                comparison = SCOPE_PHRASE.sub(f"{other[0][0]} và {scopes[0][0]}", base, count=1)
                return QuestionIntent(question=TRAILING_ASK.sub(" chênh lệch bao nhiêu?", comparison))
    if user_value := PERSONAL_NUMBER.fullmatch(question):
        scale = user_value[2] or recent.get("verified_scale")
        if not scale:
            return QuestionIntent(clarification="Điểm của bạn được tính trên thang bao nhiêu?")
        subject = TRAILING_ASK.sub("", base).rstrip("?")
        return QuestionIntent(question=f"{subject}, với điểm {user_value[1]}/{scale} có đáp ứng riêng tiêu chí điểm học tập không?")
    return None


def interpret(repo: ChatRepository, ollama: OllamaService, conversation_id: int, question: str,
              revision: int) -> QuestionIntent:
    normalized = unicodedata.normalize("NFC", question)
    text = folded(normalized)
    parts = evidence_questions(normalized)
    if len(parts) > 1:
        event("context_analysis", normalized_question=normalized, followup=False, multi=True,
              structural_parts=len(parts))
        if len(parts) <= 6 and any(re.match(r"^(?:con|the con|vay con|the)\b", folded(p)) for p in parts[1:]):
            from app.services.query_plan import rewrite_fragments
            rewritten = rewrite_fragments(ollama, parts)
            if not rewritten:
                return QuestionIntent(clarification="Bạn có thể nêu rõ đối tượng và thời gian cho từng vế không?")
            return QuestionIntent(question=question, requirements=rewritten)
        event("context_guard", decision="explicit_requirements", parts=parts)
        return QuestionIntent(question=question, requirements=parts)
    followup = bool(FOLLOW_UP.search(text) or re.search(r"\b(?:it|they)\b", question, re.I)
                    or (len(text.split()) <= 5 and SHORT_REFERENCE.search(text)))
    recent = []
    if followup or SHORT_CLARIFICATION.match(text):
        recent = list(reversed(repo.recent_context(conversation_id, grounded=True)))
        followup = followup or bool(recent and recent[0]["clarification"])
    if AMBIGUOUS_SCORE.search(text) and not score_scopes(question) and not followup:
        event("context_guard", decision="ambiguous_score")
        return QuestionIntent(clarification="Bạn muốn hỏi ngưỡng điểm học tập, điểm rèn luyện hay tiêu chí điểm khác?")
    multi = not operation_for(question) and not CONSTRAINT.search(text) and bool(
        EXTRA_REQUEST.search(text) or SECOND_REQUEST.search(text)
    )
    event("context_analysis", normalized_question=normalized, followup=followup, multi=multi, structural_parts=1)
    if not followup and not multi:
        event("context_guard", decision="use_original_question")
        return QuestionIntent(question=question)

    history = []
    budget = CONTEXT_CHARS
    if followup:
        if recent and recent[0]["clarification"] and not SHORT_CLARIFICATION.search(text):
            event("context_guard", decision="prior_clarification_reused")
            return QuestionIntent(clarification=recent[0]["clarification"])
        for row in recent:
            intent = previous_intent(row, revision)[:min(budget, 600)]
            scale = row["scale"] if not history and row["memory_revision"] == revision else None
            history.append({"intent": intent, **({"verified_scale": scale} if scale else {})})
            budget -= len(intent)
            if budget <= 0:
                break
        if not history:
            event("context_guard", decision="missing_followup_context")
            return QuestionIntent(clarification=UNKNOWN)
        if scoped := inherit_scope(question, history):
            event("context_guard", decision="inherit_scope")
            return scoped
        if not recent[0]["clarification"] and (rewritten := replace_reference(question, history[0]["intent"])):
            event("context_guard", decision="replace_explicit_reference")
            return QuestionIntent(question=rewritten)
        if referent := SAME_REFERENT.fullmatch(question):
            base = history[0]["intent"]
            phrase = " ".join(normalized_words(referent[1]))
            if phrase in " ".join(normalized_words(base)) and "?" in base and not FOLLOW_UP.search(
                " ".join(normalized_words(base))
            ):
                return QuestionIntent(question=base)

    def fallback(reason: str) -> QuestionIntent:
        event("context_guard", decision="clarify_reference" if followup else "fallback_original", reason=reason)
        if followup:
            return QuestionIntent(clarification=UNKNOWN)
        return QuestionIntent(question=question)

    if multi:
        from app.services.query_plan import rewrite_fragments
        clauses = re.split(r"\s+(?:đồng thời|ngoài ra|cũng như|kèm theo|và|and|also)\s+", normalized, flags=re.I)
        if 2 <= len(clauses) <= 6:
            if rewritten := rewrite_fragments(ollama, clauses):
                return QuestionIntent(question=question, requirements=rewritten)
        return fallback("requirements_validation_failed")
    try:
        result = ollama.interpret_question(question, history)
    except OllamaError:
        return fallback("qwen_unavailable")
    event("context_qwen_result", history_count=len(history), question=result.question,
          parts=result.requirements, clarification=result.clarification)
    if result.clarification:
        if followup and not result.requirements:
            return QuestionIntent(clarification=result.clarification)
        return fallback("qwen_clarification")
    allowed = numeric_values(question) | numeric_values(" ".join(
        f"{row['intent']} {row.get('verified_scale', '')}" for row in history))
    if (not result.question or not numeric_values(question) <= numeric_values(result.question) <= allowed
            or not preserved_atoms(question) <= preserved_atoms(result.question)):
        return fallback("rewrite_numeric_or_identifier_validation_failed")
    if NEGATIVE.search(text) and not NEGATIVE.search(" ".join(normalized_words(result.question))):
        return fallback("rewrite_negation_lost")
    rewritten = " ".join(normalized_words(result.question))
    if followup and FOLLOW_UP.search(rewritten):
        return fallback("unresolved_followup")
    if any(" ".join(normalized_words(match[0])) not in rewritten for match in SCOPE_PHRASE.finditer(question)):
        return fallback("rewrite_scope_lost")
    if any(match[0] not in rewritten for match in EXPLICIT_CONDITION.finditer(text)):
        return fallback("rewrite_condition_lost")
    return QuestionIntent(question=result.question)
