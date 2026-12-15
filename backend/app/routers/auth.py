import time
import threading
import secrets
from collections import defaultdict
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from app.database import get_db
from app.config import settings
from app.models import User, UserSession, AuditLog
from app.schemas import Token, LoginSchema, UserOut, PasswordChange, ProfileUpdate
from app.security import verify_password, create_access_token, get_current_user, get_current_session, get_password_hash, AUTH_COOKIE, CSRF_COOKIE
from app.request_utils import get_client_ip
from app.logging_config import logger
from app.services.session_service import lock_user, get_active_session, revoke_sessions, cleanup_user, token_hash


class LoginRateLimiter:
    """Sliding window rate limiter that protects against brute-force while preventing collateral lockout on shared IPs."""
    def __init__(self, max_user_ip_attempts: int = 10, max_global_ip_attempts: int = 50, window_seconds: int = 300):
        self.max_user_ip_attempts = max_user_ip_attempts
        self.max_global_ip_attempts = max_global_ip_attempts
        self.window_seconds = window_seconds
        self.max_tracked_keys = 10000
        self._user_ip_failures = defaultdict(list)
        self._global_ip_failures = defaultdict(list)
        self._lock = threading.Lock()

    def _cleanup(self, timestamps: list, now: float) -> list:
        cutoff = now - self.window_seconds
        return [ts for ts in timestamps if ts > cutoff]

    def check_rate_limit(self, ip: str, username: str) -> tuple[bool, str]:
        now = time.time()
        with self._lock:
            user_key = username.lower().strip() if username else ""
            pair_key = f"{ip}:{user_key}"

            # Dọn dẹp các mốc thời gian ngoài cửa sổ trượt
            self._global_ip_failures[ip] = self._cleanup(self._global_ip_failures[ip], now)
            if user_key:
                self._user_ip_failures[pair_key] = self._cleanup(self._user_ip_failures[pair_key], now)

            # 1. Check account rate limit from this IP
            if user_key and len(self._user_ip_failures[pair_key]) >= self.max_user_ip_attempts:
                count = len(self._user_ip_failures[pair_key])
                return True, f"Account '{user_key}' exceeded {count}/{self.max_user_ip_attempts} failed attempts from IP {ip}"

            # 2. Check global IP rate limit (DDoS / Credential Stuffing)
            if len(self._global_ip_failures[ip]) >= self.max_global_ip_attempts:
                count = len(self._global_ip_failures[ip])
                return True, f"IP {ip} exceeded {count}/{self.max_global_ip_attempts} failed attempts across accounts"

            return False, ""

    def _prune(self, now: float):
        # Khóa IP/username giả mạo không được làm bộ nhớ tăng mãi.
        for bucket in (self._global_ip_failures, self._user_ip_failures):
            for key in [k for k, v in bucket.items() if not self._cleanup(v, now)]:
                del bucket[key]

    def record_failure(self, ip: str, username: str):
        now = time.time()
        with self._lock:
            if len(self._global_ip_failures) + len(self._user_ip_failures) > self.max_tracked_keys:
                self._prune(now)
            user_key = username.lower().strip() if username else ""
            pair_key = f"{ip}:{user_key}"
            self._global_ip_failures[ip].append(now)
            if user_key:
                self._user_ip_failures[pair_key].append(now)

    def reset_on_success(self, ip: str, username: str):
        with self._lock:
            user_key = username.lower().strip() if username else ""
            pair_key = f"{ip}:{user_key}"
            if user_key:
                self._user_ip_failures.pop(pair_key, None)


login_limiter = LoginRateLimiter(max_user_ip_attempts=10, max_global_ip_attempts=50, window_seconds=300)

router = APIRouter(prefix="/auth", tags=["Authentication"])


def lock_verified_user(db: Session, user: User) -> None:
    """Khóa user đến hết transaction; mật khẩu vừa kiểm phải vẫn là mật khẩu hiện tại
    để không xen kẽ với đổi/reset mật khẩu."""
    still_current = db.query(User.id).filter(
        User.id == user.id, User.password_hash == user.password_hash
    ).with_for_update().first()
    if still_current is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )


def set_auth_cookies(response: Response, access_token: str, csrf_token: str) -> None:
    """JWT chỉ nằm trong cookie HttpOnly; cookie CSRF đọc được để FE gửi lại qua header."""
    max_age = settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    common = {"max_age": max_age, "secure": settings.AUTH_COOKIE_SECURE, "samesite": "strict"}
    response.set_cookie(AUTH_COOKIE, access_token, path="/api", httponly=True, **common)
    response.set_cookie(CSRF_COOKIE, csrf_token, path="/", httponly=False, **common)


def clear_auth_cookies(response: Response) -> None:
    common = {"secure": settings.AUTH_COOKIE_SECURE, "samesite": "strict"}
    response.delete_cookie(AUTH_COOKIE, path="/api", httponly=True, **common)
    response.delete_cookie(CSRF_COOKIE, path="/", **common)


@router.post("/login", response_model=Token)
def login(login_data: LoginSchema, request: Request, response: Response, db: Session = Depends(get_db)):
    """Đăng nhập: cùng JWT được trả qua cookie HttpOnly và JSON cho API client."""
    cleaned_username = login_data.username.strip() if login_data.username else ""
    client_ip = get_client_ip(request)
    request.state.login_username = cleaned_username  # để handler 401/403/429 ghi audit login_failed (TC-099)

    # 1. Rate Limiting Check
    is_limited, limit_reason = login_limiter.check_rate_limit(client_ip, cleaned_username)
    if is_limited:
        logger.warning(
            f"[SECURITY] [RATE_LIMITED] Login blocked: Username='{cleaned_username}' | IP: {client_ip} | Reason: {limit_reason}"
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed login attempts ({limit_reason}). Please try again in 5 minutes.",
            headers={"Retry-After": "300"}
        )

    # 2. Find user in database
    # Chưa khóa hàng user ở đây: bcrypt chậm, giữ khóa trong lúc băm làm mọi lần đăng nhập
    # (kể cả của chủ tài khoản) xếp hàng sau tải sai mật khẩu (TC-094). Khóa sau, ngay trước khi tạo session.
    user = db.query(User).filter(User.username.ilike(cleaned_username)).first()
    if not user:
        login_limiter.record_failure(client_ip, cleaned_username)
        logger.warning(
            f"[AUTH_FAILED] Reason: USER_NOT_FOUND | Username='{cleaned_username}' | IP: {client_ip}"
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 3. Verify password
    if not verify_password(login_data.password, user.password_hash):
        login_limiter.record_failure(client_ip, cleaned_username)
        logger.warning(
            f"[AUTH_FAILED] Reason: WRONG_PASSWORD | Username='{cleaned_username}' (UserID: {user.id}, Role: {user.role}) | IP: {client_ip}"
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 4. Check active status
    if not user.is_active:
        login_limiter.record_failure(client_ip, cleaned_username)
        logger.warning(
            f"[AUTH_FAILED] Reason: ACCOUNT_INACTIVE | Username='{cleaned_username}' (UserID: {user.id}) | IP: {client_ip}"
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tài khoản của bạn đã bị khóa hoặc tạm thời bị chặn truy cập hệ thống."
        )

    # 5. Check if student's classes are blocked
    if user.role == "student" and user.classes:
        # If student belongs to classes and all their classes are blocked
        all_blocked = all(getattr(c, 'is_blocked', False) for c in user.classes)
        if all_blocked:
            login_limiter.record_failure(client_ip, cleaned_username)
            logger.warning(
                f"[AUTH_FAILED] Reason: CLASS_BLOCKED | Username='{cleaned_username}' (UserID: {user.id}) | IP: {client_ip}"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Lớp học của bạn đang tạm thời bị chặn truy cập để phục vụ thi/bảo trì hệ thống."
            )
    
    # Tạo JWT và lưu phiên đăng nhập trong cùng transaction đang khóa user.
    lock_verified_user(db, user)
    session_id = secrets.token_hex(16)
    csrf_token = secrets.token_urlsafe(32)
    expires_at = (datetime.utcnow() + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)).replace(microsecond=0)
    access_token = create_access_token(
        data={"sub": user.username, "role": user.role, "sid": session_id, "csrf": csrf_token, "exp": expires_at}
    )
    db.add(UserSession(
        id=session_id,
        user_id=user.id,
        token_hash=token_hash(access_token),
        expires_at=expires_at
    ))

    # Audit log entry
    log = AuditLog(
        user_id=user.id,
        action="login",
        target=f"User {user.username} logged in successfully",
        ip_address=client_ip
    )
    db.add(log)
    db.commit()

    login_limiter.reset_on_success(client_ip, cleaned_username)
    logger.info(
        f"[AUTH_SUCCESS] Login SUCCESS: User '{user.username}' (UserID: {user.id}, Role: {user.role}) | IP: {client_ip}"
    )
    set_auth_cookies(response, access_token, csrf_token)
    response.headers["Cache-Control"] = "no-store"
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "role": user.role,
        "full_name": user.full_name,
        "username": user.username,
        "email": user.email
    }

# Swagger UI OAuth2 login endpoint
@router.post("/swagger-login")
def swagger_login(request: Request, form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    cleaned_username = form_data.username.strip() if form_data.username else ""
    client_ip = get_client_ip(request)
    request.state.login_username = cleaned_username

    is_limited, limit_reason = login_limiter.check_rate_limit(client_ip, cleaned_username)
    if is_limited:
        logger.warning(
            f"[SECURITY] [RATE_LIMITED] [SWAGGER] Login blocked: Username='{cleaned_username}' | IP: {client_ip} | Reason: {limit_reason}"
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed login attempts ({limit_reason}). Please try again in 5 minutes.",
            headers={"Retry-After": "300"}
        )

    # Khóa sau bước kiểm mật khẩu, giống JSON Login.
    user = db.query(User).filter(User.username.ilike(cleaned_username)).first()
    if not user:
        login_limiter.record_failure(client_ip, cleaned_username)
        logger.warning(f"[AUTH_FAILED] [SWAGGER] USER_NOT_FOUND: Username='{cleaned_username}'")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password"
        )
    if not verify_password(form_data.password, user.password_hash):
        login_limiter.record_failure(client_ip, cleaned_username)
        logger.warning(f"[AUTH_FAILED] [SWAGGER] WRONG_PASSWORD: Username='{cleaned_username}'")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password"
        )

    if not user.is_active:
        login_limiter.record_failure(client_ip, cleaned_username)
        logger.warning(
            f"[AUTH_FAILED] [SWAGGER] ACCOUNT_INACTIVE: Username='{cleaned_username}' (UserID: {user.id})"
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tài khoản của bạn đã bị khóa hoặc tạm thời bị chặn truy cập hệ thống."
        )

    if user.role == "student" and user.classes:
        all_blocked = all(getattr(c, 'is_blocked', False) for c in user.classes)
        if all_blocked:
            login_limiter.record_failure(client_ip, cleaned_username)
            logger.warning(
                f"[AUTH_FAILED] [SWAGGER] CLASS_BLOCKED: Username='{cleaned_username}' (UserID: {user.id})"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Lớp học của bạn đang tạm thời bị chặn truy cập để phục vụ thi/bảo trì hệ thống."
            )

    lock_verified_user(db, user)
    session_id = secrets.token_hex(16)
    expires_at = (datetime.utcnow() + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)).replace(microsecond=0)
    access_token = create_access_token(
        data={"sub": user.username, "role": user.role, "sid": session_id, "exp": expires_at}
    )
    db.add(UserSession(
        id=session_id,
        user_id=user.id,
        token_hash=token_hash(access_token),
        expires_at=expires_at
    ))
    db.add(AuditLog(
        user_id=user.id,
        action="login",
        target=f"User {user.username} logged in successfully (swagger-login)",
        ip_address=client_ip
    ))
    db.commit()
    login_limiter.reset_on_success(client_ip, cleaned_username)
    return {"access_token": access_token, "token_type": "bearer"}

@router.post("/logout")
def logout(
    response: Response,
    db: Session = Depends(get_db),
    current_session: UserSession = Depends(get_current_session)
):
    """Thu hồi phiên đăng nhập hiện tại và đóng kết nối VM của phiên đó."""
    lock_user(db, current_session.user_id)
    revoke_sessions(db, current_session.user_id, current_session.id)
    db.commit()
    clear_auth_cookies(response)
    # Retry is safe: LMS revocation is already durable even if Guacamole is down.
    try:
        cleanup_user(current_session.user_id)
    except HTTPException:
        return {"message": "Logged out", "vm_cleanup_pending": True}
    return {"message": "Logged out", "vm_cleanup_pending": False}


@router.get("/me", response_model=UserOut)
def get_me(current_user: User = Depends(get_current_user)):
    """Get current authenticated user profile"""
    return current_user

@router.put("/me", response_model=UserOut)
def update_profile(
    payload: ProfileUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update profile information for current user"""
    if payload.full_name is not None and payload.full_name.strip():
        current_user.full_name = payload.full_name.strip()
    if payload.email is not None:
        current_user.email = payload.email.strip() or None
    
    db.commit()
    db.refresh(current_user)

    log = AuditLog(
        user_id=current_user.id,
        action="update_profile",
        target=f"User {current_user.username} updated profile information",
        ip_address=get_client_ip(request)
    )
    db.add(log)
    db.commit()

    return current_user


@router.post("/change-password")
def change_password(
    payload: PasswordChange,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session)
):
    """Change personal password for authenticated user"""
    lock_user(db, current_user.id)
    get_active_session(db, current_session.id, current_user.id)
    if not verify_password(payload.current_password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect"
        )
    
    current_user.password_hash = get_password_hash(payload.new_password)
    revoke_sessions(db, current_user.id)
    db.commit()
    clear_auth_cookies(response)
    try:
        cleanup_user(current_user.id)
    except HTTPException:
        pass  # Durable revocation prevents reuse; background cleanup retries.

    log = AuditLog(
        user_id=current_user.id,
        action="change_password",
        target=f"User {current_user.username} changed password",
        ip_address=get_client_ip(request)
    )
    db.add(log)
    db.commit()

    return {"message": "Password changed successfully!"}

