from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator


class ChatRequest(BaseModel):
    question: str

    @field_validator("question")
    @classmethod
    def validate_question(cls, question: str) -> str:
        # Kiểm tra sau khi bỏ khoảng trắng để API cũng từ chối câu hỏi rỗng.
        question = question.strip()
        if not question:
            raise ValueError("Vui lòng nhập câu hỏi.")
        return question


class ChatResponse(BaseModel):
    answer: str


class DocumentSource(BaseModel):
    table_number: int | None = None
    row_number: int | None = None
    column_indices: list[int] | None = None
    filename: str
    excerpt: str
    page: int | None = None
    page_end: int | None = None
    memory_id: int | None = None
    chunk_id: int | None = None
    document_id: int | None = None
    document_revision: int | None = None
    processing_key: str | None = None
    quote: str | None = None
    context: str = Field(default="", exclude=True)
    semantic_score: float = Field(default=0, exclude=True)


class MessageFile(BaseModel):
    document_id: int | None = None
    filename: str
    byte_size: int


class DocumentSection(BaseModel):
    text: str
    page: int | None = None


class DocumentRead(BaseModel):
    filename: str
    sections: list[DocumentSection]
    review_reason: str | None = None


class EvidenceFinding(BaseModel):
    requirement: str
    status: Literal["supported", "missing", "partial", "conflict"]
    reason: str


class EvidenceAssessment(BaseModel):
    status: Literal["sufficient", "insufficient"]
    relevance: Literal["high", "medium", "low", "undetermined"] = "undetermined"
    findings: list[EvidenceFinding]

    @classmethod
    def from_findings(cls, findings: list[EvidenceFinding]) -> "EvidenceAssessment":
        complete = bool(findings) and all(item.status == "supported" for item in findings)
        return cls(status="sufficient" if complete else "insufficient", findings=findings)


class VerifiedFactGroup(BaseModel):
    answer: str
    first_source: int
    end_source: int
    finding: EvidenceFinding


class DocumentChatResponse(ChatResponse):
    table_data: dict | None = None
    blocks: list[dict] = Field(default_factory=list)
    sources: list[DocumentSource] = Field(default_factory=list)
    search_status: Literal["keyword", "partial", "hybrid"] | None = None
    search_notice: str | None = None
    evidence: EvidenceAssessment | None = None
    clarification: str | None = None
    interpreted_question: str | None = None
    verified_scale: str | None = None
    answer_origin: Literal["memory", "qwen", "mixed", "insufficient", "system"] | None = None
    cache_kind: Literal["exact", "semantic"] | None = None
    verified_fact_groups: list[VerifiedFactGroup] = Field(default_factory=list, exclude=True)


class DocumentLabels(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain: str | None = Field(default=None, max_length=80)
    topics: list[Annotated[str, Field(max_length=120)]] = Field(default_factory=list, max_length=5)
    document_type: str | None = Field(default=None, max_length=60)
    keywords: list[Annotated[str, Field(max_length=60)]] = Field(default_factory=list, max_length=8)


class EvidenceQuote(BaseModel):
    model_config = ConfigDict(strict=True)

    source: int
    quote: str


class EvidenceReply(BaseModel):
    quotes: list[EvidenceQuote] = Field(max_length=8)
    conflict: bool = False


class QuestionIntent(BaseModel):
    question: str = Field(default="", max_length=1500)
    clarification: str = Field(default="", max_length=350)
    requirements: list[str] = Field(default_factory=list, max_length=6)


class QuoteReview(BaseModel):
    supported: bool


ConversationTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class CreateConversation(BaseModel):
    title: ConversationTitle = "Cuộc trò chuyện mới"


class RenameConversation(BaseModel):
    title: ConversationTitle


class SelectDocument(BaseModel):
    document_id: int | None = Field(gt=0)


class PinDocuments(BaseModel):
    document_ids: list[Annotated[int, Field(gt=0)]] = Field(max_length=50)


class Conversation(BaseModel):
    id: int
    title: str
    document_id: int | None
    created_at: str


class StoredMessage(BaseModel):
    blocks: list[dict] = Field(default_factory=list)
    id: int
    role: Literal["user", "assistant"]
    content: str
    sources: list[DocumentSource]
    created_at: str
    attachments: list[MessageFile] = Field(default_factory=list)
    read_documents: list[DocumentRead] = Field(default_factory=list)
    evidence: EvidenceAssessment | None = None
    interpreted_question: str | None = None
    clarification: str | None = None
    answer_origin: Literal["memory", "qwen", "mixed", "insufficient", "system"] | None = None
    cache_kind: Literal["exact", "semantic"] | None = None


class ConversationDetail(Conversation):
    messages: list[StoredMessage]
    pins: list[MessageFile] = Field(default_factory=list)


class ConversationQuestion(ChatRequest):
    question: str = Field(max_length=1500)


class SavedReply(DocumentChatResponse):
    cached: bool = False
    attachments: list[MessageFile] = Field(default_factory=list)
    read_documents: list[DocumentRead] = Field(default_factory=list)
    indexing_documents: list[str] = Field(default_factory=list)
    duplicate_documents: list[str] = Field(default_factory=list)


class StoredDocument(BaseModel):
    id: int
    filename: str
    byte_size: int
    revision: int
    created_at: str
    memory_id: int | None = None
    index_status: str | None = None
    review_reason: str | None = None
    extraction_warning: str | None = None
    operation: Literal["created", "duplicate", "unchanged", "replaced"] | None = None
