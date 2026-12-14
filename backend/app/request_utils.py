from fastapi import Request
from jose import jwt
from app.config import settings


def get_client_ip(request: Request) -> str:
    """IP client cho audit và rate limit (TC-097).
    Chỉ tin X-Real-IP do nginx ghi đè bằng địa chỉ nó thấy (sau Cloudflare thì nginx realip
    đã đổi thành IP thật); CF-Connecting-IP / X-Forwarded-For do client tự gửi bị bỏ qua."""
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip.strip()
    return request.client.host if request.client else "unknown"


def extract_user_from_request(request: Request) -> str:
    """Actor cho log: username/role từ JWT đã xác minh chữ ký và hạn dùng; token giả hoặc hết hạn ghi InvalidToken."""
    auth_header = request.headers.get("authorization") or ""
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    else:
        token = request.cookies.get("malsec_session", "").strip()
    if not token:
        return "Anonymous"

    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALGORITHM],
        )  # TC-098: chỉ ghi actor khi chữ ký và hạn dùng hợp lệ; token giả/hết hạn -> InvalidToken
        username = payload.get("sub")
        role = payload.get("role")
        if username and role:
            return f"{username} ({role})"
        if username:
            return username
        return "UnknownUser"
    except Exception:
        return "InvalidToken"
