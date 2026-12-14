from datetime import datetime, timedelta
from typing import Optional
import hashlib
import hmac
import threading
from jose import jwt, JWTError
from passlib.context import CryptContext
from fastapi import Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session
from app.config import settings
from app.database import get_db
from app.models import User, UserSession
from app.schemas import TokenData

# Cấu hình mã hóa mật khẩu sử dụng bcrypt
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# Cấu hình OAuth2 (Swagger/script vẫn dùng header Bearer; trình duyệt dùng cookie HttpOnly)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="api/auth/swagger-login", auto_error=False)

# JWT của trình duyệt nằm trong cookie HttpOnly để mã JS bên thứ ba không đọc được (TC-091).
AUTH_COOKIE = "malsec_session"
# Double-submit CSRF: cookie đọc được + header, giá trị được ký trong claim "csrf" của JWT.
CSRF_COOKIE = "malsec_csrf"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def request_token(request: Request, bearer: Optional[str] = None) -> tuple[Optional[str], bool]:
    """Trả về (token, lấy_từ_cookie). Header Authorization được ưu tiên cho Swagger/script."""
    if bearer is None:
        authorization = request.headers.get("Authorization") or ""
        if authorization.startswith("Bearer "):
            bearer = authorization.partition(" ")[2].strip()
    if bearer:
        return bearer, False
    return request.cookies.get(AUTH_COOKIE), True

# bcrypt tốn CPU: giới hạn số phép kiểm mật khẩu chạy cùng lúc để tải đăng nhập
# (kể cả khi kẻ tấn công né giới hạn theo IP) không chiếm hết CPU/threadpool (TC-094).
PASSWORD_CHECK_SLOTS = 4
PASSWORD_CHECK_WAIT_SECONDS = 3
_password_check_slots = threading.BoundedSemaphore(PASSWORD_CHECK_SLOTS)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Kiểm tra mật khẩu khớp với mã băm; trả 503 khi hệ thống xác thực đang quá tải."""
    if not _password_check_slots.acquire(timeout=PASSWORD_CHECK_WAIT_SECONDS):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service is busy. Please try again in a few seconds.",
            headers={"Retry-After": "5"},
        )
    try:
        return pwd_context.verify(plain_password, hashed_password)
    except Exception:
        return False
    finally:
        _password_check_slots.release()

def get_password_hash(password: str) -> str:
    """Băm mật khẩu sử dụng bcrypt"""
    return pwd_context.hash(password)

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Tạo JWT Token"""
    to_encode = data.copy()
    if "exp" not in to_encode:
        lifetime = expires_delta if expires_delta is not None else timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
        to_encode["exp"] = (datetime.utcnow() + lifetime).replace(microsecond=0)
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt

def _authenticate_token(token: str, db: Session, request: Optional[Request] = None, from_cookie: bool = False) -> UserSession:
    """Apply the same JWT profile and account checks to every authentication path."""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not token:
        raise credentials_exception
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALGORITHM],
            options={"require_exp": True, "require_sub": True, "require_role": True},
        )
        username = payload.get("sub")
        role = payload.get("role")
        if (not isinstance(username, str) or not username.strip()
                or not isinstance(role, str) or not role.strip()):
            raise credentials_exception
        token_data = TokenData(username=username, role=role)
    except (JWTError, TypeError, ValueError, OverflowError):
        raise credentials_exception

    # Cookie được trình duyệt tự gửi nên yêu cầu thay đổi trạng thái phải kèm header CSRF khớp JWT.
    if from_cookie and request is not None and request.method not in SAFE_METHODS:
        expected = payload.get("csrf")
        provided = request.headers.get(CSRF_HEADER) or ""
        if not isinstance(expected, str) or not expected or not hmac.compare_digest(provided, expected):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="CSRF token missing or invalid"
            )

    user = db.query(User).filter(User.username == token_data.username).first()
    if user is None:
        raise credentials_exception
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User account is disabled or locked by administrator"
        )
    if user.role == "student" and user.classes:
        all_blocked = all(getattr(c, 'is_blocked', False) for c in user.classes)
        if all_blocked:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Lớp học của bạn đang tạm thời bị chặn truy cập để phục vụ thi/bảo trì hệ thống."
            )
    session = db.query(UserSession).filter(
        UserSession.token_hash == hashlib.sha256(token.encode()).hexdigest(),
        UserSession.user_id == user.id,
        UserSession.revoked_at.is_(None),
        UserSession.expires_at > datetime.utcnow(),
    ).first()
    if session is None:
        raise credentials_exception
    return session


def get_current_session(
    request: Request,
    bearer: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db)
) -> UserSession:
    """Dependency lấy phiên đăng nhập hiện tại sau khi xác thực JWT (header hoặc cookie HttpOnly)."""
    token, from_cookie = request_token(request, bearer)
    return _authenticate_token(token, db, request, from_cookie)


def get_current_user(current_session: UserSession = Depends(get_current_session)) -> User:
    """Dependency lấy thông tin User hiện tại từ JWT Token"""
    return current_session.user

class RoleChecker:
    """RBAC role checker dependency"""
    def __init__(self, allowed_roles: list):
        self.allowed_roles = allowed_roles

    def __call__(self, current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in self.allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access forbidden: Insufficient permissions"
            )
        return current_user

# Shortcut RBAC checkers
require_admin = RoleChecker(["admin"])
require_lecturer = RoleChecker(["lecturer", "admin"])
require_student = RoleChecker(["student"])
require_any_user = RoleChecker(["admin", "lecturer", "student"])

def get_current_user_flexible(request: Request, db: Session = Depends(get_db)) -> User:
    """Dependency cho link tải/xem file: JWT từ header hoặc cookie HttpOnly.
    Không còn nhận ?token= vì JWT trong URL lộ qua log, lịch sử và Referer."""
    token, from_cookie = request_token(request)
    return _authenticate_token(token, db, request, from_cookie).user

class FlexibleRoleChecker:
    """Flexible RBAC role checker dependency"""
    def __init__(self, allowed_roles: list):
        self.allowed_roles = allowed_roles

    def __call__(self, current_user: User = Depends(get_current_user_flexible)) -> User:
        if current_user.role not in self.allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access forbidden: Insufficient permissions"
            )
        return current_user

require_lecturer_flexible = FlexibleRoleChecker(["lecturer", "admin"])
require_any_user_flexible = FlexibleRoleChecker(["admin", "lecturer", "student"])

