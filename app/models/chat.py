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
    filename: str
    excerpt: str
    page: int | None = None
    memory_id: int | None = None
    context: str = Field(default="", exclude=True)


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


class DocumentChatResponse(ChatResponse):
    sources: list[DocumentSource] = Field(default_factory=list)


class EvidenceQuote(BaseModel):
    model_config = ConfigDict(strict=True)

    source: int
    quote: str


class EvidenceReply(BaseModel):
    quotes: list[EvidenceQuote] = Field(max_length=8)


ConversationTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class CreateConversation(BaseModel):
    title: ConversationTitle = "Cuộc trò chuyện mới"


class RenameConversation(BaseModel):
    title: ConversationTitle


class SelectDocument(BaseModel):
    document_id: int | None = Field(gt=0)


class Conversation(BaseModel):
    id: int
    title: str
    document_id: int | None
    created_at: str


class StoredMessage(BaseModel):
    id: int
    role: Literal["user", "assistant"]
    content: str
    sources: list[DocumentSource]
    created_at: str
    attachments: list[MessageFile] = Field(default_factory=list)
    read_documents: list[DocumentRead] = Field(default_factory=list)


class ConversationDetail(Conversation):
    messages: list[StoredMessage]


class ConversationQuestion(ChatRequest):
    question: str = Field(max_length=1500)


class SavedReply(DocumentChatResponse):
    cached: bool = False
    attachments: list[MessageFile] = Field(default_factory=list)
    read_documents: list[DocumentRead] = Field(default_factory=list)


class StoredDocument(BaseModel):
    id: int
    filename: str
    byte_size: int
    revision: int
    created_at: str
    memory_id: int | None = None
