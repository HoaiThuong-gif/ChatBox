from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse

from app.models.chat import (
    ChatRequest, ChatResponse, Conversation, ConversationDetail, ConversationQuestion, CreateConversation,
    DocumentChatResponse, RenameConversation, SavedReply, SelectDocument, StoredDocument,
)
from app.repositories.chat_repository import ChatRepository, RepositoryError
from app.repositories.memory_repository import MemoryRepository
from app.services.document_service import MAX_UPLOAD_BYTES, normalized_words
from app.services.memory_service import MAX_FILES, grounded_answer, read_attachment, reprocess_memory, send_turn
from app.services.ollama_service import OllamaError, OllamaService
from app.services.storage_service import reply_in_conversation, store_document

# Đường dẫn tính từ mã nguồn giúp FastAPI tìm View mà không phụ thuộc thư mục làm việc.
VIEWS_DIR = Path(__file__).resolve().parents[1] / "views"
STATIC_DIR = VIEWS_DIR / "static"

router = APIRouter()
ollama = OllamaService()


def get_repository(request: Request) -> ChatRepository:
    return request.app.state.repository


Repository = Annotated[ChatRepository, Depends(get_repository)]
UploadedDocument = Annotated[UploadFile, File()]


def read_upload(document: UploadFile) -> tuple[str, bytes]:
    filename = (document.filename or "").replace("\\", "/").rsplit("/", maxsplit=1)[-1].strip()
    if not filename or len(filename) > 255 or any(ord(character) < 32 for character in filename):
        raise HTTPException(status_code=400, detail="Tên tài liệu không hợp lệ.")
    # Giới hạn số byte đọc vào bộ nhớ, kể cả khi client không báo kích thước file.
    content = document.file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Tài liệu vượt quá giới hạn 5 MB.")
    return filename, content


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def show_chat_page() -> HTMLResponse:
    html = (VIEWS_DIR / "index.html").read_text(encoding="utf-8")
    # Mỗi lần nội dung CSS hoặc JS đổi, trình duyệt nhận một URL tài nguyên mới.
    for asset, marker in (("chat.css", "__CSS_VERSION__"), ("chat.js", "__JS_VERSION__")):
        version = sha256((STATIC_DIR / asset).read_bytes()).hexdigest()[:12]
        html = html.replace(marker, version)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@router.post("/api/chat", response_model=ChatResponse)
def create_chat_reply(chat_request: ChatRequest) -> ChatResponse:
    # FastAPI chạy route đồng bộ trong luồng riêng vì urllib phải chờ Ollama trả lời.
    try:
        answer = ollama.generate_reply(chat_request.question)
    except OllamaError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error

    return ChatResponse(answer=answer)


@router.post("/api/documents/chat", response_model=DocumentChatResponse)
def create_document_reply(
    question: Annotated[str, Form(min_length=1, max_length=1500)],
    document: UploadedDocument,
    repo: Repository,
) -> DocumentChatResponse:
    question = question.strip()
    if not question:
        raise HTTPException(status_code=422, detail="Vui lòng nhập câu hỏi.")

    filename, content = read_upload(document)

    try:
        stored = store_document(repo, filename, content, reuse=True)
        attachment = read_attachment(repo, stored["id"])
        if attachment["review_reason"]:
            raise ValueError(attachment["review_reason"])
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    try:
        return grounded_answer(question, [attachment], [], ollama)
    except OllamaError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error


@router.get("/api/conversations", response_model=list[Conversation])
def list_conversations(repo: Repository) -> list[dict]:
    return repo.list_conversations()


@router.post("/api/conversations", response_model=Conversation, status_code=201)
def new_conversation(payload: CreateConversation, repo: Repository) -> dict:
    return repo.create_conversation(payload.title)


@router.get("/api/conversations/{conversation_id}", response_model=ConversationDetail)
def conversation_detail(conversation_id: int, repo: Repository) -> dict:
    return repo.get_conversation(conversation_id)


@router.patch("/api/conversations/{conversation_id}", response_model=Conversation)
def rename_conversation(conversation_id: int, payload: RenameConversation, repo: Repository) -> dict:
    return repo.rename_conversation(conversation_id, payload.title)


@router.delete("/api/conversations/{conversation_id}", status_code=204)
def delete_conversation(conversation_id: int, repo: Repository) -> None:
    repo.delete_conversation(conversation_id)


@router.put("/api/conversations/{conversation_id}/document", response_model=Conversation)
def select_document(conversation_id: int, payload: SelectDocument, repo: Repository) -> dict:
    return repo.select_document(conversation_id, payload.document_id)


@router.post("/api/conversations/{conversation_id}/messages", response_model=SavedReply)
def create_message(conversation_id: int, payload: ConversationQuestion, repo: Repository) -> SavedReply:
    try:
        return reply_in_conversation(repo, ollama, conversation_id, payload.question)
    except OllamaError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error


@router.post("/api/conversations/{conversation_id}/turns", response_model=SavedReply)
def create_turn(
    conversation_id: int,
    repo: Repository,
    question: Annotated[str, Form(max_length=1500)] = "",
    mode: Annotated[Literal["normal", "grounded"], Form()] = "normal",
    files: Annotated[list[UploadFile] | None, File()] = None,
    document_ids: Annotated[list[int] | None, Form()] = None,
) -> SavedReply:
    question = question.strip()
    files, document_ids = files or [], document_ids or []
    if len(files) + len(document_ids) > MAX_FILES:
        raise HTTPException(413, "Mỗi tin nhắn đính kèm tối đa 4 tệp, mỗi tệp tối đa 5 MB.")
    if not question and not (files or document_ids):
        raise HTTPException(422, "Nhập câu hỏi hoặc đính kèm tệp.")
    try:
        uploads = [read_upload(file) for file in files]
        return send_turn(repo, ollama, conversation_id, question or "Đọc tài liệu đính kèm.", mode, uploads, document_ids)
    except ValueError as error:
        raise HTTPException(400, f"Chưa xử lý được yêu cầu. {error}") from error
    except OllamaError as error:
        raise HTTPException(error.status_code, str(error)) from error


@router.get("/api/attachments/{document_id}")
def download_attachment(document_id: int, repo: Repository) -> FileResponse:
    with repo.connect() as db:
        document = repo.require_document(db, document_id)
    path = repo.uploads / document["storage_name"]
    if not path.is_file():
        raise RepositoryError("Không tìm thấy tệp gốc.")
    return FileResponse(path, filename=document["filename"], media_type="application/octet-stream")


@router.get("/api/memory")
def list_memory(repo: Repository, q: str = "") -> list[dict]:
    return MemoryRepository(repo).list_items(normalized_words(q[:200]))


@router.get("/api/memory/{memory_id}")
def memory_detail(memory_id: int, repo: Repository) -> dict:
    return MemoryRepository(repo).get_item(memory_id)


@router.post("/api/memory/{memory_id}/reprocess")
def reprocess_document(memory_id: int, repo: Repository) -> dict:
    return reprocess_memory(repo, memory_id)


@router.delete("/api/memory/{memory_id}", status_code=204)
def forget_memory(memory_id: int, repo: Repository) -> None:
    MemoryRepository(repo).forget(memory_id)


@router.delete("/api/memory", status_code=204)
def clear_memory(repo: Repository) -> None:
    MemoryRepository(repo).forget()


@router.get("/api/documents", response_model=list[StoredDocument])
def list_documents(repo: Repository) -> list[dict]:
    return repo.list_documents()


def save_upload(repo: ChatRepository, document: UploadFile, document_id: int | None = None) -> dict:
    filename, content = read_upload(document)
    try:
        return store_document(repo, filename, content, document_id, reuse=document_id is None)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/api/documents", response_model=StoredDocument, status_code=201)
def upload_document(document: UploadedDocument, repo: Repository) -> dict:
    return save_upload(repo, document)


@router.put("/api/documents/{document_id}", response_model=StoredDocument)
def replace_document(document_id: int, document: UploadedDocument, repo: Repository) -> dict:
    return save_upload(repo, document, document_id)


@router.delete("/api/documents/{document_id}", status_code=204)
def delete_document(document_id: int, repo: Repository) -> None:
    repo.delete_document(document_id)
