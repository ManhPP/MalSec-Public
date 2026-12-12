from datetime import datetime, timedelta
from typing import Optional
import hashlib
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

# Cấu hình OAuth2
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="api/auth/login")

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Kiểm tra mật khẩu khớp với mã băm"""
    try:
        return pwd_context.verify(plain_password, hashed_password)
    except Exception:
        return False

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

def _authenticate_token(token: str, db: Session) -> UserSession:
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
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db)
) -> UserSession:
    """Dependency lấy phiên đăng nhập hiện tại sau khi xác thực JWT và tài khoản."""
    return _authenticate_token(token, db)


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
    """Dependency getting User from JWT (Header or Query Param)"""
    authorization: str = request.headers.get("Authorization")
    token = None
    if authorization and authorization.startswith("Bearer "):
        token = authorization.partition(" ")[2].strip()
    else:
        token = request.query_params.get("token")

    return _authenticate_token(token, db).user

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

