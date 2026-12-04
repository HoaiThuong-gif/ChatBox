import os
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.controllers.auth_controller import HASHER, router as auth_router
from app.controllers.chat_controller import STATIC_DIR, router
from app.controllers.inspector_controller import router as inspector_router
from app.repositories.auth_repository import AuthRepository
from app.repositories.chat_repository import RepositoryError
from app.services.account_workspaces import AccountWorkspaces
from app.services.document_service import RETRIEVAL_VERSION

PROJECT_DIR = Path(__file__).resolve().parents[1]


def backend_build() -> str:
    digest = sha256()
    for path in sorted((PROJECT_DIR / "app").rglob("*.py")):
        digest.update(path.relative_to(PROJECT_DIR).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


@asynccontextmanager
async def lifespan(application: FastAPI):
    data_override = os.environ.get("CHATBOX_DATA_DIR")
    data_dir = Path(data_override).resolve() if data_override else PROJECT_DIR / "data"
    ttl = int(os.environ.get("CHATBOX_SESSION_TTL_SECONDS", "604800"))
    if not 60 <= ttl <= 30 * 86400:
        raise ValueError("CHATBOX_SESSION_TTL_SECONDS must be between 60 and 2592000")
    secure = os.environ.get("CHATBOX_SECURE_COOKIE", "1")
    if secure not in {"0", "1"}:
        raise ValueError("CHATBOX_SECURE_COOKIE must be 0 or 1")
    workspaces = AccountWorkspaces(data_dir)
    auth = AuthRepository(workspaces.database)
    auth.initialize()
    application.state.auth = auth
    application.state.accounts = workspaces
    application.state.session_ttl = ttl
    application.state.secure_cookie = secure == "1"
    application.state.dummy_password_hash = HASHER.hash(token_urlsafe(32))
    application.state.build = backend_build()
    try:
        for owner in auth.active_owners():
            workspaces.get(owner)
        yield
    finally:
        workspaces.close()


app = FastAPI(title="Chatbot AI", lifespan=lifespan)


@app.get("/api/version")
def backend_version(request: Request) -> dict:
    return {"build": request.app.state.build, "retrieval": RETRIEVAL_VERSION}


@app.exception_handler(RepositoryError)
async def handle_repository_error(_request: Request, error: RepositoryError) -> JSONResponse:
    content = {"detail": str(error)}
    if error.code:
        content["code"] = error.code
    return JSONResponse(status_code=error.status_code, content=content)


@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, error: RequestValidationError) -> JSONResponse:
    errors = [{key: item[key] for key in ("loc", "msg", "type")} for item in error.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


@app.middleware("http")
async def api_cache_control(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


app.include_router(auth_router)
app.include_router(router)
app.include_router(inspector_router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
