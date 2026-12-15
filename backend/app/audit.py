"""Audit cho các đường route không tự ghi (TC-099 / CM-064): bị từ chối, lỗi, và thao tác ghi chưa có AuditLog riêng."""
from typing import Optional
from sqlalchemy import event, func, select
from app.database import SessionLocal
from app.models import AuditLog, User
from app.request_utils import request_ctx
from app.logging_config import logger


@event.listens_for(AuditLog, "before_insert")
def _mark_request_audited(mapper, connection, target):
    if target.user_id is not None and not target.actor_username:
        target.actor_username = connection.execute(select(User.username).where(User.id == target.user_id)).scalar()
    ctx = request_ctx.get()
    if ctx is not None:
        ctx["audited"] = True


def record_audit(action: str, target: str, ip: Optional[str], result: str,
                 username: Optional[str] = None, user_id: Optional[int] = None) -> None:
    """Ghi một AuditLog bằng session riêng, vì session của route có thể đã rollback hoặc đã đóng."""
    db = SessionLocal()
    try:
        if user_id is None and username:
            row = db.query(User.id).filter(func.lower(User.username) == username.strip().lower()).first()
            user_id = row[0] if row else None
        db.add(AuditLog(user_id=user_id, action=action, target=(target or "")[:500], ip_address=ip, result=result))
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.error(f"[AUDIT_WRITE_FAILED] action={action} | {type(exc).__name__}: {exc}")
    finally:
        db.close()
