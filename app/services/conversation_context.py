import re

from app.models.chat import QuestionIntent
from app.repositories.chat_repository import ChatRepository
from app.services.document_service import normalized_words
from app.services.ollama_service import OllamaService
from app.services.scoped_scores import score_scopes
from app.services.developer_debug import event

CONTEXT_CHARS = 2600
FOLLOW_UP = re.compile(
    r"^(?:the|con|vay|neu toi|neu minh|what about|and if|then|how about)\b|"
    r"\b(?:hai cap do|hai loai do|hai muc do|hai doi tuong do|noi do|"
    r"loai nay|thiet bi do|tai lieu do|quy trinh do|nguon do|cai do|no co|that one|those two)\b"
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
NAMED_REQUIREMENT = re.compile(r"\s+(?:và|and)\s+(?=(?:mã|địa chỉ|số lượng|thời hạn|thời gian|mức phí)\b)", re.I)
SHORT_CLARIFICATION = re.compile(r"^(?:diem hoc tap|diem ren luyen|gpa|tren thang|thang diem)\b")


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
    intent = row["intent"] or row["content"]
    scale = row["scale"]
    if scale and row["memory_revision"] != revision and "/" + scale not in row["content"]:
        intent = re.sub(r"(?<=\d)/" + re.escape(scale) + r"(?![\d.,])", "", intent)
        intent = re.sub(r"\s+trên thang\s+" + re.escape(scale) + r"(?![\d.,])", "", intent, flags=re.I)
    return intent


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
              revision: int, *, split_count: int = 1) -> QuestionIntent:
    text = " ".join(normalized_words(question))
    followup = bool(FOLLOW_UP.search(text) or re.search(r"\b(?:it|they)\b", question, re.I)
                    or (len(text.split()) <= 5 and (SHORT_REFERENCE.search(text) or SHORT_CLARIFICATION.search(text))))
    if AMBIGUOUS_SCORE.search(text) and not score_scopes(question) and not followup:
        event("context_guard", decision="ambiguous_score")
        return QuestionIntent(clarification="Bạn muốn hỏi ngưỡng điểm học tập, điểm rèn luyện hay tiêu chí điểm khác?")
    multi = split_count == 1 and bool(EXTRA_REQUEST.search(text) or SECOND_REQUEST.search(text))
    event("context_analysis", followup=followup, multi=multi, structural_parts=split_count)
    if multi and not followup:
        explicit = NAMED_REQUIREMENT.split(question)
        if len(explicit) > 1 and all(len(normalized_words(part)) >= 4 for part in explicit):
            event("context_guard", decision="explicit_named_split", parts=explicit)
            return QuestionIntent(question=question, requirements=explicit)
    if not followup and not multi:
        event("context_guard", decision="use_original_question")
        return QuestionIntent(question=question)

    history = []
    budget = CONTEXT_CHARS
    if followup:
        recent = list(reversed(repo.recent_context(conversation_id, grounded=True)))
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
        if referent := SAME_REFERENT.fullmatch(question):
            base = history[0]["intent"]
            phrase = " ".join(normalized_words(referent[1]))
            if phrase in " ".join(normalized_words(base)) and "?" in base and not FOLLOW_UP.search(
                " ".join(normalized_words(base))
            ):
                return QuestionIntent(question=base)

    result = ollama.interpret_question(question, history)
    event("context_qwen_result", history_count=len(history), question=result.question,
          parts=result.requirements, clarification=result.clarification)
    if result.clarification:
        return QuestionIntent(clarification=result.clarification)
    allowed = numeric_values(question) | numeric_values(" ".join(
        f"{row['intent']} {row.get('verified_scale', '')}" for row in history))
    if not result.question or not numeric_values(question) <= numeric_values(result.question) <= allowed:
        event("context_guard", decision="rewrite_numeric_validation_failed")
        return QuestionIntent(clarification=UNKNOWN)
    if NEGATIVE.search(text) and not NEGATIVE.search(" ".join(normalized_words(result.question))):
        event("context_guard", decision="rewrite_negation_lost")
        return QuestionIntent(clarification=UNKNOWN)
    rewritten = " ".join(normalized_words(result.question))
    if followup and FOLLOW_UP.search(rewritten):
        event("context_guard", decision="unresolved_followup")
        return QuestionIntent(clarification=UNKNOWN)
    if any(" ".join(normalized_words(match[0])) not in rewritten for match in SCOPE_PHRASE.finditer(question)):
        event("context_guard", decision="rewrite_scope_lost")
        return QuestionIntent(clarification=UNKNOWN)
    if any(match[0] not in rewritten for match in EXPLICIT_CONDITION.finditer(text)):
        event("context_guard", decision="rewrite_condition_lost")
        return QuestionIntent(clarification=UNKNOWN)
    if multi:
        requirements = [part.strip() for part in result.requirements if part.strip()]
        combined = " ".join(requirements)
        combined_words = set(normalized_words(combined))
        anchor = SECOND_REQUEST.search(text)
        clause_terms = set(text[anchor.start():].split()[1:]) if anchor else set()
        if len(set(requirements)) < 2 or numeric_values(combined) != numeric_values(question) or (
            NEGATIVE.search(text) and not NEGATIVE.search(" ".join(normalized_words(combined)))
        ) or (clause_terms and len(clause_terms & combined_words) * 2 < len(clause_terms)):
            event("context_guard", decision="requirements_validation_failed", parts=requirements)
            return QuestionIntent(clarification="Bạn có thể tách các yêu cầu cần trả lời thành từng câu không?")
        return QuestionIntent(question=question, requirements=requirements)
    return QuestionIntent(question=result.question)
