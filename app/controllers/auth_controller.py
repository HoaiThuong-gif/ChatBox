import os
import re
import unicodedata
from hashlib import sha256
from ipaddress import ip_address
from secrets import token_urlsafe
from threading import BoundedSemaphore

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.repositories.auth_repository import PUBLIC_USER, WINDOW


COOKIE = "chatbox_session"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
USERNAME = re.compile(r"[a-z0-9][a-z0-9_.-]{2,39}")
EMAIL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
HASHER = PasswordHasher(type=Type.ID, time_cost=3, memory_cost=65536, parallelism=2)
HASH_CAPACITY = BoundedSemaphore(2)
router = APIRouter(prefix="/api/auth")


class Register(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(max_length=80)
    email: str = Field(max_length=254)
    password: SecretStr = Field(min_length=8, max_length=256)


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    identity: str = Field(min_length=1, max_length=254)
    password: SecretStr = Field(max_length=256)


def normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value.strip()).casefold()


def digest(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def request_token(request: Request) -> str | None:
    value = request.cookies.get(COOKIE, "")
    return digest(value) if TOKEN.fullmatch(value) else None


def require_csrf(request: Request) -> None:
    origin = request.headers.get("origin")
    expected = os.environ.get("CHATBOX_PUBLIC_ORIGIN") or f"{request.url.scheme}://{request.url.netloc}"
    if (request.headers.get("x-chatbox-request") != "1"
        or request.headers.get("sec-fetch-site") == "cross-site"
        or (origin is not None and origin != expected)):
        raise HTTPException(403, "Yêu cầu phải xuất phát từ ứng dụng ChatBox.")


def require_login_transport(request: Request) -> None:
    if request.url.scheme == "https":
        return
    host = request.url.hostname or ""
    try:
        loopback = host == "localhost" or ip_address(host).is_loopback
    except ValueError:
        loopback = False
    try:
        peer_is_local = request.client and ip_address(request.client.host).is_loopback
    except ValueError:
        peer_is_local = False
    if request.app.state.secure_cookie or not loopback or not peer_is_local:
        raise HTTPException(403, "Cần HTTPS để đăng nhập ngoài môi trường thử nghiệm cục bộ.")


def get_current_user(request: Request) -> dict:
    token = request_token(request)
    user = request.app.state.auth.session_user(token) if token else None
    if user is None:
        raise HTTPException(401, "Vui lòng đăng nhập.")
    if request.method in UNSAFE_METHODS:
        require_csrf(request)
    return user


def allow_attempt(request: Request, identity: str, *, registration: bool = False) -> None:
    address = request.client.host if request.client else "unknown"
    if not request.app.state.auth.reserve_attempt(digest(identity), digest(address), registration=registration):
        raise HTTPException(429, "Quá nhiều lần thử. Vui lòng thử lại sau.",
                            headers={"Retry-After": str(WINDOW)})


@router.post("/register", status_code=201, dependencies=[Depends(require_csrf), Depends(require_login_transport)])
def register(payload: Register, request: Request) -> dict:
    username, email = normalize(payload.username), normalize(payload.email)
    if not USERNAME.fullmatch(username) or len(email) > 254 or not EMAIL.fullmatch(email):
        raise HTTPException(422, "Tên tài khoản hoặc email không hợp lệ.")
    allow_attempt(request, username, registration=True)
    with HASH_CAPACITY:
        encoded = HASHER.hash(payload.password.get_secret_value())
    user = request.app.state.auth.create(username, email, encoded)
    if not user:
        raise HTTPException(409, "Tên tài khoản hoặc email đã được sử dụng.")
    return user


@router.post("/login", dependencies=[Depends(require_csrf), Depends(require_login_transport)])
def login(payload: Login, request: Request, response: Response) -> dict:
    identity = normalize(payload.identity)
    allow_attempt(request, identity)
    repository = request.app.state.auth
    candidate = repository.login_candidate(identity)
    encoded = candidate["password_hash"] if candidate else request.app.state.dummy_password_hash
    password = payload.password.get_secret_value()
    with HASH_CAPACITY:
        try:
            valid = HASHER.verify(encoded, password)
        except (InvalidHashError, VerificationError):
            valid = False
        replacement = HASHER.hash(password) if valid and candidate and HASHER.check_needs_rehash(encoded) else None
    if not valid or not candidate or not candidate["is_active"]:
        raise HTTPException(401, "Thông tin đăng nhập không chính xác.")
    token = token_urlsafe(32)
    ttl = request.app.state.session_ttl
    if not repository.start_session(candidate["id"], digest(token), ttl, request_token(request), encoded, replacement):
        raise HTTPException(401, "Thông tin đăng nhập không chính xác.")
    response.set_cookie(COOKIE, token, max_age=ttl, httponly=True, samesite="strict",
                        secure=request.app.state.secure_cookie or request.url.scheme == "https")
    return {field: candidate[field] for field in PUBLIC_USER}


@router.get("/me")
def me(user: dict = Depends(get_current_user)) -> dict:
    return user


@router.post("/logout", status_code=204, dependencies=[Depends(get_current_user)])
def logout(request: Request, response: Response) -> None:
    request.app.state.auth.revoke(request_token(request))
    response.delete_cookie(COOKIE, httponly=True, samesite="strict",
                           secure=request.app.state.secure_cookie or request.url.scheme == "https")
