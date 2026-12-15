import contextvars
import ipaddress
from typing import Optional
from fastapi import Request
from jose import jwt
from app.config import settings

# Ngữ cảnh từng request (TC-099): correlation ID và cờ "route đã tự ghi AuditLog".
# Lưu dict (đối tượng dùng chung) để thay đổi trong threadpool vẫn thấy được ở middleware.
request_ctx: contextvars.ContextVar = contextvars.ContextVar("request_ctx", default=None)


def current_request_id() -> Optional[str]:
    ctx = request_ctx.get()
    return ctx["id"] if ctx else None


def get_client_ip(request: Request) -> str:
    """Chỉ nhận X-Real-IP từ proxy tin cậy; request trực tiếp dùng địa chỉ TCP."""
    peer = request.client.host if request.client else "unknown"
    try:
        peer_ip = ipaddress.ip_address(peer)
        if any(peer_ip in network for network in settings.TRUSTED_PROXY_NETWORKS):
            real_ip = request.headers.get("x-real-ip", "").strip()
            if real_ip:
                return str(ipaddress.ip_address(real_ip))
    except ValueError:
        pass
    return peer


def _request_token(request: Request) -> str:
    auth_header = request.headers.get("authorization") or ""
    if auth_header.startswith("Bearer "):
        return auth_header[7:].strip()
    return request.cookies.get("malsec_session", "").strip()


def verified_claims(request: Request) -> Optional[dict]:
    """Claims của JWT đã xác minh chữ ký và hạn dùng (TC-098); None nếu không có hoặc không hợp lệ."""
    token = _request_token(request)
    if not token:
        return None
    try:
        return jwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
    except Exception:
        return None


def extract_user_from_request(request: Request) -> str:
    """Actor cho log: username/role từ JWT đã xác minh chữ ký và hạn dùng; token giả hoặc hết hạn ghi InvalidToken."""
    if not _request_token(request):
        return "Anonymous"
    payload = verified_claims(request)
    if payload is None:
        return "InvalidToken"
    username = payload.get("sub")
    role = payload.get("role")
    if username and role:
        return f"{username} ({role})"
    if username:
        return username
    return "UnknownUser"
