"""Quản lý phiên LMS và quyền sử dụng VM. Các mốc thời gian dùng UTC."""
import base64
import hashlib
import json
import secrets
from datetime import datetime, timedelta
from urllib.parse import quote, urlsplit, parse_qs

import requests
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models import User, UserSession, Lab
from app.logging_config import logger

HEARTBEAT_SECONDS = 30
LEASE_SECONDS = 90


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _get_guacamole_cipher():
    # Domain separation from JWT signing; no additional deployment secret needed.
    key = hashlib.sha256(("malsec-guac-session:" + settings.JWT_SECRET).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def get_guacamole_auth(session: UserSession):
    return json.loads(_get_guacamole_cipher().decrypt(session.guac_auth.encode()))


def get_guacamole_url(path: str) -> str:
    return settings.GUAC_UPSTREAM.rstrip("/") + "/" + path


def lock_user(db: Session, user_id: int):
    """Khóa dòng user để hai phiên không cùng được cấp quyền VM."""
    return db.query(User).filter(User.id == user_id).populate_existing().with_for_update().one()


def get_active_session(db: Session, session_id: str, user_id: int):
    session = db.query(UserSession).filter_by(id=session_id, user_id=user_id).populate_existing().first()
    if not session or session.revoked_at or session.expires_at <= datetime.utcnow():
        raise HTTPException(
            status_code=401,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"}
        )
    return session


def check_lab(db: Session, user: User, lab_id: int):
    lab = db.query(Lab).filter_by(id=lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")
    if user.role != "admin" and user not in lab.class_.users:
        raise HTTPException(status_code=403, detail="Bạn không thuộc lớp học phần chứa bài lab này")
    if not lab.enable_vm or (user.role == "student" and (not lab.is_active or lab.class_.is_blocked)):
        raise HTTPException(status_code=403, detail="Bài lab không cho phép sử dụng VM")
    return lab


def is_vm_lease_active(session: UserSession, now=None):
    now = now or datetime.utcnow()
    if session.revoked_at or session.expires_at <= now:
        return False
    if not session.vm_lease_expires_at or session.vm_lease_expires_at <= now:
        return False
    user = session.user
    if not user.is_active:
        return False
    lab = session.lab
    if not lab or not lab.enable_vm:
        return False
    if user.role == "admin":
        return True
    if user not in lab.class_.users:
        return False
    if user.role == "student" and (not lab.is_active or lab.class_.is_blocked):
        return False
    return True


def close_guacamole(session: UserSession):
    """Đóng phiên Guacamole; giữ thông tin để thử lại nếu upstream gặp lỗi."""
    if session.guac_auth:
        try:
            token = get_guacamole_auth(session)["authToken"]
            response = requests.delete(get_guacamole_url("api/tokens/" + quote(token, safe="")), timeout=10)
            if response.status_code not in (200, 204, 404):
                raise RuntimeError("upstream refused session revocation")
        except Exception:
            logger.warning(f"[VM_LEASE] Guacamole cleanup pending for LMS session {session.id}")
            raise HTTPException(status_code=503, detail="Chưa thể đóng phiên VM cũ. Vui lòng thử lại sau.")
    session.guac_auth = None
    session.guac_token_hash = None
    session.vm_lease_expires_at = None
    session.vm_lab_id = None
    session.vm_generation = None


def acquire_lease(db: Session, user: User, session_id: str, lab_id: int):
    """Cấp quyền VM cho một phiên, đóng kết nối cũ trước khi cấp quyền mới."""
    lock_user(db, user.id)
    session = get_active_session(db, session_id, user.id)
    check_lab(db, user, lab_id)
    sessions = db.query(UserSession).filter_by(user_id=user.id).populate_existing().all()
    for other in sessions:
        if is_vm_lease_active(other) and other.id != session.id:
            raise HTTPException(status_code=409, detail="Tài khoản đang sử dụng VM ở phiên đăng nhập khác.")
    # Đóng phiên cũ trước khi cấp quyền mới, kể cả khi reload cùng session.
    for other in sessions:
        if other.guac_auth and (not is_vm_lease_active(other) or other.id == session.id):
            close_guacamole(other)
    # Request từ lần mở trước không được gia hạn hoặc giải phóng quyền mới.
    session.vm_generation = secrets.token_hex(16)
    session.vm_lab_id = lab_id
    # Giữ quyền trong lúc khởi tạo; chưa có Guacamole để frontend gửi heartbeat.
    session.vm_lease_expires_at = min(
        session.expires_at, datetime.utcnow() + timedelta(seconds=settings.VM_CLONE_TIMEOUT_SECONDS))
    db.commit()
    return {
        "generation": session.vm_generation,
        "expires_at": session.vm_lease_expires_at.isoformat() + "Z",
        "heartbeat_seconds": HEARTBEAT_SECONDS,
        "lease_seconds": LEASE_SECONDS
    }


def require_lease(db: Session, user: User, session_id: str, lab_id: int, generation: str):
    check_lab(db, user, lab_id)
    session = get_active_session(db, session_id, user.id)
    if (not is_vm_lease_active(session)
            or session.vm_lab_id != lab_id
            or generation != session.vm_generation):
        raise HTTPException(status_code=409, detail="Quyền sử dụng VM đã hết hạn hoặc thuộc phiên khác. Vui lòng mở lại VM.")
    return session


def heartbeat(db: Session, user: User, session_id: str, lab_id: int, generation: str):
    """Chỉ gia hạn khi phiên còn giữ quyền, không khôi phục quyền đã hết hạn."""
    lock_user(db, user.id)
    session = require_lease(db, user, session_id, lab_id, generation)
    session.vm_lease_expires_at = min(session.expires_at, datetime.utcnow() + timedelta(seconds=LEASE_SECONDS))
    db.commit()
    return {"expires_at": session.vm_lease_expires_at.isoformat() + "Z"}


def release_lease(db: Session, user_id: int, session_id: str, generation: str):
    lock_user(db, user_id)
    session = db.query(UserSession).filter_by(id=session_id, user_id=user_id).populate_existing().first()
    if session and session.vm_generation == generation:
        close_guacamole(session)
    db.commit()


def bind_guacamole(db: Session, user: User, session_id: str, lab_id: int, generation: str, urls: dict):
    lock_user(db, user.id)
    session = require_lease(db, user, session_id, lab_id, generation)
    # Reload/rollback replaces all connections of this workspace, never leaves old tickets active.
    if session.guac_auth:
        lease_until = session.vm_lease_expires_at
        close_guacamole(session)
        session.vm_lab_id = lab_id
        session.vm_generation = generation
        session.vm_lease_expires_at = lease_until
    data = parse_qs(urlsplit(next(iter(urls.values()))).fragment.partition("?")[2])["data"][0]
    try:
        response = requests.post(get_guacamole_url("api/tokens"), data={"data": data}, timeout=15)
        response.raise_for_status()
        auth = response.json()
        if not isinstance(auth, dict) or not isinstance(auth.get("authToken"), str) or not auth["authToken"].strip():
            raise ValueError("Missing upstream token")
    except Exception:
        raise HTTPException(status_code=502, detail="Không thể xác thực phiên Guacamole")
    session.guac_auth = _get_guacamole_cipher().encrypt(json.dumps(auth).encode()).decode()
    session.guac_token_hash = token_hash(auth["authToken"])
    # VM đã sẵn sàng: từ đây cần heartbeat 30 giây, hết quyền sau 90 giây.
    session.vm_lease_expires_at = min(session.expires_at, datetime.utcnow() + timedelta(seconds=LEASE_SECONDS))
    db.commit()
    # No encrypted JSON credentials leave the backend. Old tickets cannot mint new sessions.
    public_urls = {
        vm_id: "/guacamole/#" + urlsplit(url).fragment.partition("?")[0]
        for vm_id, url in urls.items()
    }
    return auth, public_urls


def revoke_sessions(db: Session, user_id: int, session_id: str | None = None):
    query = db.query(UserSession).filter_by(user_id=user_id, revoked_at=None)
    if session_id:
        query = query.filter_by(id=session_id)
    query.update({"revoked_at": datetime.utcnow(), "vm_lease_expires_at": None}, synchronize_session=False)
    # Caller commits together with the password change (or logout).


def cleanup_user(user_id: int):
    with SessionLocal() as db:
        lock_user(db, user_id)
        for session in db.query(UserSession).filter_by(user_id=user_id).all():
            if (session.guac_auth or session.vm_lease_expires_at) and not is_vm_lease_active(session):
                close_guacamole(session)
        db.commit()


def cleanup_expired():
    with SessionLocal() as db:
        # Also examine active leases for disabled users / blocked classes.
        user_ids = [row[0] for row in db.query(UserSession.user_id).filter(
            or_(UserSession.guac_auth.is_not(None), UserSession.vm_lease_expires_at.is_not(None))
        ).distinct().all()]
    for user_id in user_ids:
        try:
            cleanup_user(user_id)
        except Exception:
            logger.warning(f"[VM_LEASE] Cleanup will retry for user {user_id}")
