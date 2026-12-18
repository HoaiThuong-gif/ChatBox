from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from app.controllers.auth_controller import get_current_user

from app.models.chat import (
    ChatRequest, ChatResponse, Conversation, ConversationDetail, ConversationQuestion, CreateConversation,
    DocumentChatResponse, RenameConversation, SavedReply, SelectDocument, PinDocuments, StoredDocument,
)
from app.repositories.chat_repository import ChatRepository, RepositoryError
from app.repositories.chroma_repository import VectorStoreError
from app.repositories.memory_repository import MemoryRepository
from app.repositories.rule_repository import RuleRepository
from app.services.document_service import MAX_UPLOAD_BYTES, normalized_words, search_terms
from app.services.memory_service import MAX_FILES, answer_requirements, document_answer, read_attachment, reprocess_memory, send_turn
from app.services.memory_snapshot import MemorySnapshots
from app.services.ollama_service import OllamaError, OllamaService
from app.services.storage_service import store_document
from app.services.semantic_search import EmbeddingError, SemanticSearch
from app.services.rules import AppliedRules, RuleInput, SYSTEM_RULES, one_turn
from app.services.rule_enforcement import PARTIAL_NOTICE, RuleEnforcement, allows_rule_filtering
from app.services.semantic_cache import SemanticCache
from app.services.account_workspaces import AccountWorkspace
from app.services.document_analysis import reports
from app.services.developer_debug import evidence, observe_turn

# Đường dẫn tính từ mã nguồn giúp FastAPI tìm View mà không phụ thuộc thư mục làm việc.
VIEWS_DIR = Path(__file__).resolve().parents[1] / "views"
STATIC_DIR = VIEWS_DIR / "static"

router = APIRouter()
ollama = OllamaService()
reprocessing_workers = CapacityLimiter(2)


def get_workspace(request: Request, user: dict = Depends(get_current_user)) -> AccountWorkspace:
    return request.app.state.accounts.get(user["id"])


Workspace = Annotated[AccountWorkspace, Depends(get_workspace)]


def get_repository(workspace: Workspace) -> ChatRepository:
    return workspace.repository


def get_semantic(workspace: Workspace) -> SemanticSearch:
    return workspace.semantic


def get_snapshots(workspace: Workspace) -> MemorySnapshots:
    return workspace.snapshots


def get_semantic_cache(workspace: Workspace) -> SemanticCache:
    return workspace.cache


Repository = Annotated[ChatRepository, Depends(get_repository)]
Semantic = Annotated[SemanticSearch, Depends(get_semantic)]
Snapshots = Annotated[MemorySnapshots, Depends(get_snapshots)]
Cache = Annotated[SemanticCache, Depends(get_semantic_cache)]
UploadedDocument = Annotated[UploadFile, File()]


def local_configuration(request: Request) -> bool:
    def loopback(host: str | None) -> bool:
        if host == "localhost":
            return True
        try:
            return host is not None and ip_address(host).is_loopback
        except ValueError:
            return False
    try:
        origin = request.headers.get("origin")
        host = urlsplit("//" + request.headers.get("host","")).hostname
        return bool(request.client and loopback(request.client.host) and loopback(host)
                    and request.headers.get("sec-fetch-site") != "cross-site"
                    and (not origin or origin.rstrip("/") == f"{request.url.scheme}://{request.headers.get('host')}"))
    except ValueError:
        return False


def require_local(request: Request) -> None:
    if not local_configuration(request):
        raise HTTPException(403, "Chỉ khách cục bộ cùng nguồn mới được quản lý quy tắc.")


@router.get("/api/rules")
def list_rules(request: Request, repo: Repository, conversation_id: int | None = None) -> dict:
    require_local(request)
    if conversation_id is not None:
        repo.get_chat_context(conversation_id)
    revision, rules = RuleRepository(repo).snapshot(conversation_id, include_inactive=True)
    return {"revision":revision,"system":[{"id":key,"content":text} for key,text in SYSTEM_RULES],"dynamic":rules}


@router.post("/api/rules", status_code=201)
def add_rule(request: Request, payload: RuleInput, repo: Repository) -> dict:
    require_local(request)
    return RuleRepository(repo).change(payload)


@router.put("/api/rules/{rule_id}")
def edit_rule(rule_id: int, request: Request, payload: RuleInput, repo: Repository) -> dict:
    require_local(request)
    return RuleRepository(repo).change(payload,rule_id)


@router.delete("/api/rules/{rule_id}", status_code=204)
def delete_rule(rule_id: int, request: Request, repo: Repository, version: int | None = None) -> None:
    require_local(request)
    RuleRepository(repo).delete(rule_id, version)


MAX_BATCH_BYTES = 100 * 1024 * 1024


def upload_name(document: UploadFile) -> str:
    filename = (document.filename or "").replace("\\", "/").rsplit("/", maxsplit=1)[-1].strip()
    if not filename or len(filename) > 255 or any(ord(character) < 32 for character in filename):
        raise HTTPException(status_code=400, detail="Tên tài liệu không hợp lệ.")
    return filename


def validate_uploads(files: list[UploadFile], document_ids: list[int]) -> None:
    if len(files) + len(document_ids) > MAX_FILES:
        raise HTTPException(413, f"Mỗi tin nhắn đính kèm tối đa {MAX_FILES} tệp.")
    total = 0
    for file in files:
        name = upload_name(file)
        # Đo trên tệp tạm multipart trước khi lưu bất kỳ tài liệu nào.
        size = file.file.seek(0, 2)
        file.file.seek(0)
        if size > MAX_UPLOAD_BYTES:
            raise HTTPException(413, f"{name} vượt quá giới hạn 5 MB.")
        total += size
        if total > MAX_BATCH_BYTES:
            raise HTTPException(413, "Tổng dung lượng tải lên mỗi lần tối đa 100 MB.")


def read_upload(document: UploadFile) -> tuple[str, bytes]:
    filename = upload_name(document)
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
@observe_turn(local_configuration)
def create_chat_reply(chat_request: ChatRequest, repo: Repository, request: Request, semantic: Semantic) -> ChatResponse:
    # FastAPI chạy route đồng bộ trong luồng riêng vì urllib phải chờ Ollama trả lời.
    try:
        policy = AppliedRules(*RuleRepository(repo).snapshot(None))
        policy.snapshot_trace()
        guard = RuleEnforcement(policy, ollama)
        question, style = one_turn(chat_request.question)
        verdict = guard.denied(chat_request.question, "input", "question")
        parts = guard.allowed_parts(question) if verdict else []
        if verdict and not parts:
            answer = guard.refusal(verdict).answer
        else:
            if parts:
                question = "\n".join(parts)
            if question:
                statuses = []
                def recall(text):
                    rows, status = semantic.recall(text, search_terms(text), None)
                    statuses.append(status)
                    return rows
                reply = answer_requirements(repo,question,[],ollama,recall,statuses,parts or None)
            else:
                reply = DocumentChatResponse(answer="Bạn muốn hỏi nội dung gì trong lượt này?", answer_origin="system")
            reply = guard.output(reply)
            answer = f"{PARTIAL_NOTICE}\n\n{reply.answer}" if parts and reply.sources else reply.answer
            if policy.rules:
                evidence("rule_final", revision=policy.revision, origin=reply.answer_origin,
                         partial=bool(parts and reply.sources))
        with repo.connect() as db:
            RuleRepository.check_revision(db,policy.revision)
    except OllamaError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error

    return ChatResponse(answer=answer)


@router.post("/api/documents/chat", response_model=DocumentChatResponse)
@observe_turn(local_configuration)
def create_document_reply(
    question: Annotated[str, Form(min_length=1, max_length=1500)],
    document: UploadedDocument,
    repo: Repository,
    semantic: Semantic,
    request: Request,
) -> DocumentChatResponse:
    question = question.strip()
    if not question:
        raise HTTPException(status_code=422, detail="Vui lòng nhập câu hỏi.")

    policy = AppliedRules(*RuleRepository(repo).snapshot(None))
    policy.snapshot_trace()
    guard = RuleEnforcement(policy, ollama)
    verdict = guard.denied(question, "input", "question") or guard.denied_calculation_operand(question)
    parts = guard.allowed_parts(question) if verdict else []
    if verdict and not parts:
        with repo.connect() as db:
            RuleRepository.check_revision(db,policy.revision)
        return guard.refusal(verdict)
    if parts:
        question = "\n".join(parts)
    filename, content = read_upload(document)

    try:
        stored = store_document(repo, filename, content, reuse=True)
        attachment = read_attachment(repo, stored["id"])
        if attachment["review_reason"]:
            raise ValueError(attachment["review_reason"])
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    try:
        revision = MemoryRepository(repo).current_revision()
        answer = document_answer(question, attachment, ollama, semantic, requirements=parts or None)
        answer = guard.output(answer, allow_partial=allows_rule_filtering(question) or len(parts) > 1)
        if parts and answer.sources and answer.answer_origin != "system":
            answer.answer = f"{PARTIAL_NOTICE}\n\n{answer.answer}"
            answer.answer_origin = "mixed"
        if policy.rules:
            evidence("rule_final", revision=policy.revision, origin=answer.answer_origin,
                     partial=answer.answer_origin == "mixed" and bool(parts or guard.withheld))
        with repo.connect() as db:
            RuleRepository.check_revision(db,policy.revision)
            memory = MemoryRepository(repo)
            memory.check_revision(db, revision)
            memory.check_attachments(db,[attachment])
        return answer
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


@router.put("/api/conversations/{conversation_id}/pins")
def set_pins(conversation_id: int, payload: PinDocuments, repo: Repository) -> list[dict]:
    return repo.set_pins(conversation_id, payload.document_ids)


@router.put("/api/conversations/{conversation_id}/document", response_model=Conversation)
def select_document(conversation_id: int, payload: SelectDocument, repo: Repository) -> dict:
    return repo.select_document(conversation_id, payload.document_id)


@router.post("/api/conversations/{conversation_id}/messages", response_model=SavedReply)
@observe_turn(local_configuration)
def create_message(conversation_id: int, payload: ConversationQuestion, request: Request, repo: Repository,
                   semantic: Semantic, cache: Cache) -> SavedReply:
    try:
        return send_turn(repo,ollama,conversation_id,payload.question,"auto",[],
                         [],semantic=semantic,cache=cache,
                         local_configuration=local_configuration(request))
    except OllamaError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error


@router.post("/api/conversations/{conversation_id}/turns", response_model=SavedReply)
@observe_turn(local_configuration)
def create_turn(
    conversation_id: int,
    request: Request,
    repo: Repository,
    semantic: Semantic,
    snapshots: Snapshots,
    cache: Cache,
    question: Annotated[str, Form(max_length=1500)] = "",
    mode: Annotated[Literal["auto", "normal", "grounded"], Form()] = "auto",
    depth: Annotated[Literal["short", "normal", "detailed"] | None, Form()] = None,
    files: Annotated[list[UploadFile] | None, File()] = None,
    document_ids: Annotated[list[int] | None, Form()] = None,
) -> SavedReply:
    question = question.strip()
    files, document_ids = files or [], document_ids or []
    validate_uploads(files, document_ids)
    if not question and not (files or document_ids):
        raise HTTPException(422, "Nhập câu hỏi hoặc đính kèm tệp.")
    try:
        uploads = (read_upload(file) for file in files) if files else []
        reply = send_turn(repo, ollama, conversation_id, question or "Đọc tài liệu đính kèm.", mode, uploads,
                          document_ids, semantic=semantic,cache=cache,local_configuration=local_configuration(request),
                          file_only=not question,depth=depth)
        if uploads or document_ids or reply.answer_origin=="system":
            snapshots.wake.set()
        return reply
    except ValueError as error:
        raise HTTPException(400, f"Chưa xử lý được yêu cầu. {error}") from error
    except OllamaError as error:
        raise HTTPException(error.status_code, str(error)) from error


@router.get("/api/attachments/{document_id}")
def download_attachment(document_id: int, repo: Repository) -> FileResponse:
    with repo.connect() as db:
        document = repo.require_document(db, document_id)
    path = repo.upload_path(document["storage_name"])
    if not path.is_file():
        raise RepositoryError("Không tìm thấy tệp gốc.")
    return FileResponse(path, filename=document["filename"], media_type="application/octet-stream")


@router.get("/api/memory")
def list_memory(repo: Repository, semantic: Semantic, snapshots: Snapshots, q: str = "") -> list[dict]:
    _, counts = semantic.snapshot()
    return [snapshots.status(semantic.item_status(item, counts))
            for item in MemoryRepository(repo).list_items(normalized_words(q[:200]))]


@router.get("/api/memory/{memory_id}")
def memory_detail(memory_id: int, repo: Repository, semantic: Semantic, snapshots: Snapshots) -> dict:
    _, counts = semantic.snapshot()
    item = MemoryRepository(repo).get_item(memory_id)
    return snapshots.status(snapshots.detail(semantic.item_status(item, counts)))


@router.get("/api/memory/{memory_id}/snapshot")
def read_snapshot(memory_id: int, snapshots: Snapshots) -> Response:
    content, filename = snapshots.read(memory_id)
    return Response(content, media_type="application/json",
                    headers={"Cache-Control": "no-store", "Content-Disposition": f'inline; filename="{filename}"'})


@router.post("/api/memory/{memory_id}/snapshot")
def export_snapshot(memory_id: int, snapshots: Snapshots) -> dict:
    item = snapshots.export(memory_id)
    snapshots.wake.set()
    return {key: item[key] for key in ("id", "snapshot_revision", "snapshot_status", "snapshot_path", "snapshot_error",
                                      "snapshot_attempts", "snapshot_retry_at", "snapshot_error_type")}


@router.get("/api/memory/{memory_id}/chunks/{chunk_id}/embedding")
def chunk_embedding(memory_id: int, chunk_id: int, repo: Repository, semantic: Semantic) -> dict:
    memory = MemoryRepository(repo)
    version, digest = memory.vector_link(memory_id, chunk_id)
    try:
        vector = semantic.repository.vectors.read_vector(version, digest)
    except VectorStoreError as error:
        semantic.needs_reconcile.set()
        raise RepositoryError(str(error), 503) from error
    if memory.vector_link(memory_id, chunk_id) != (version, digest):
        raise RepositoryError("Liên kết vector vừa đổi. Hãy tải lại chi tiết Memory.", 409)
    return dict(MemorySnapshots.embedding(version, digest), dimensions=len(vector), vector=vector)


@router.get("/api/search/status")
def search_status(semantic: Semantic) -> dict:
    return semantic.status()


@router.post("/api/memory/{memory_id}/reprocess")
async def reprocess_document(memory_id: int, repo: Repository, semantic: Semantic, snapshots: Snapshots) -> dict:
    result = await to_thread.run_sync(reprocess_memory, repo, memory_id, limiter=reprocessing_workers)
    snapshots.wake.set()
    _, counts = semantic.snapshot()
    return snapshots.status(semantic.item_status(result, counts))


@router.delete("/api/memory/{memory_id}", status_code=204)
def forget_memory(memory_id: int, repo: Repository, snapshots: Snapshots) -> None:
    MemoryRepository(repo).forget(memory_id)
    snapshots.wake.set()


@router.delete("/api/memory", status_code=204)
def clear_memory(repo: Repository, snapshots: Snapshots) -> None:
    MemoryRepository(repo).forget()
    snapshots.wake.set()


@router.get("/api/document-analysis")
def analysis_progress(repo: Repository) -> list[dict]:
    return reports(repo)


@router.post("/api/document-analysis/{document_id}/retry")
def retry_analysis(document_id: int, repo: Repository) -> dict:
    with repo.connect(write=True) as db:
        document = repo.require_document(db, document_id)
        db.execute("""UPDATE document_analysis SET state='pending',error=NULL
                      WHERE processing_key=? AND state='error'""", (document["processing_key"],))
    return {"id": document_id}


@router.get("/api/documents", response_model=list[StoredDocument])
def list_documents(repo: Repository) -> list[dict]:
    return repo.list_documents()


def save_upload(repo: ChatRepository, semantic: SemanticSearch, document: UploadFile,
                document_id: int | None = None, *, independent: bool = False,
                expected_revision: int | None = None) -> dict:
    filename, content = read_upload(document)
    try:
        result = store_document(repo, filename, content, document_id, reuse=document_id is None,
                                independent=independent, semantic=semantic, expected_revision=expected_revision)
        if result["operation"] == "replaced":
            return dict(result, index_status="ready")
        _, counts = semantic.snapshot()
        state = semantic.item_status({"id": result["memory_id"],
                                      "status": "needs_review" if result["review_reason"] else "learned"}, counts)
        return dict(result, index_status=state["index_status"])
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except (EmbeddingError, VectorStoreError) as error:
        raise HTTPException(503, "Chỉ mục ngữ nghĩa chưa sẵn sàng. Tài liệu hiện hành được giữ nguyên.") from error


@router.post("/api/documents", response_model=StoredDocument, status_code=201)
def upload_document(document: UploadedDocument, repo: Repository, semantic: Semantic,
                    independent: Annotated[bool, Form()] = False) -> dict:
    return save_upload(repo, semantic, document, independent=independent)


@router.put("/api/documents/{document_id}", response_model=StoredDocument)
def replace_document(document_id: int, document: UploadedDocument, repo: Repository, semantic: Semantic,
                     expected_revision: Annotated[int | None, Form(gt=0)] = None) -> dict:
    return save_upload(repo, semantic, document, document_id, expected_revision=expected_revision)


@router.delete("/api/documents/{document_id}", status_code=204)
def delete_document(document_id: int, repo: Repository) -> None:
    repo.delete_document(document_id)
