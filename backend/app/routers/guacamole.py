"""Xác nhận quyền cho Nginx; không chuyển tiếp dữ liệu Guacamole qua Python."""
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import UserSession
from app.services.session_service import token_hash, is_vm_lease_active, get_guacamole_auth

router = APIRouter(include_in_schema=False)
GUAC_COOKIE = "malsec_guac"


def get_vm_session(token: str, db: Session) -> UserSession:
    """Token Guacamole phải thuộc một phiên LMS còn giữ quyền VM."""
    session = db.query(UserSession).filter_by(guac_token_hash=token_hash(token)).first()
    if not session or not is_vm_lease_active(session):
        raise HTTPException(status_code=403, detail="VM lease expired or revoked")
    return session


@router.post("/guacamole/api/tokens")
def confirm_guacamole_session(
    request: Request,
    token: str | None = Form(None),
    db: Session = Depends(get_db)
):
    """Xác nhận token đã cấp, đặt cookie để Nginx nhận diện HTTP/WebSocket tunnel."""
    token = token or request.cookies.get(GUAC_COOKIE)
    if not token:
        raise HTTPException(status_code=403, detail="VM session credentials required")
    session = get_vm_session(token, db)
    response = JSONResponse(get_guacamole_auth(session))
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        key=GUAC_COOKIE,
        value=token,
        path="/guacamole/",
        httponly=True,
        secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https",
        samesite="strict"
    )
    return response


@router.get("/api/auth/guacamole-check")
def check_guacamole_access(request: Request, db: Session = Depends(get_db)):
    """Nginx auth_request: 204 cho phép, 403 từ chối; không gia hạn quyền VM."""
    original = urlsplit(request.headers.get("x-original-uri", ""))
    path = original.path
    method = request.headers.get("x-original-method", "GET")
    if not path.startswith("/guacamole/"):
        raise HTTPException(status_code=403, detail="Invalid Guacamole path")
    path = path[len("/guacamole/"):]
    if any(value in path for value in ("%", "\\", ";", "//")) or any(part in (".", "..") for part in path.split("/")):
        raise HTTPException(status_code=403, detail="Invalid Guacamole path")
    if path.startswith("api/tokens"):
        # Không cho browser replay vé JSON hoặc tự tạo token upstream.
        raise HTTPException(status_code=403, detail="Open the VM through the LMS workspace")
    protected = path.startswith("api/") or path in ("tunnel", "websocket-tunnel")
    if path in ("api/languages", "api/patches") and method in ("GET", "HEAD"):
        protected = False
    if not protected:
        if method not in ("GET", "HEAD"):
            raise HTTPException(status_code=403, detail="Method not allowed")
        return Response(status_code=204)

    cookie_token = request.cookies.get(GUAC_COOKIE)
    query_token = parse_qs(original.query).get("token", [None])[0]
    header_token = request.headers.get("guacamole-token")
    token = header_token or query_token or cookie_token
    if not token:
        raise HTTPException(status_code=403, detail="VM session credentials required")
    # HTTP tunnel gửi token mở kết nối trong body nên cần cookie từ bước xác nhận.
    if cookie_token and token != cookie_token:
        raise HTTPException(status_code=403, detail="Guacamole session does not match this workspace")
    get_vm_session(token, db)
    return Response(status_code=204)
