import logging
import sys
import os
import time
import re
from sqlalchemy import event
from app.models import AuditLog

# Enforce Hanoi / Vietnam Timezone (Asia/Ho_Chi_Minh, UTC+7)
os.environ["TZ"] = "Asia/Ho_Chi_Minh"
if hasattr(time, "tzset"):
    time.tzset()

# Configure logger
logger = logging.getLogger("malsec")


def _clean_record(record, clean):
    """Áp clean lên nội dung log. Giữ nguyên tuple args (chỉ làm sạch phần tử chuỗi) vì
    AccessFormatter của uvicorn unpack đúng 5 args; xóa args làm mọi access log ném 'Logging error'."""
    if isinstance(record.args, tuple) and record.args:
        record.args = tuple(clean(a) if isinstance(a, str) else a for a in record.args)
    else:
        record.msg, record.args = clean(record.getMessage()), ()
    return True


def _redact_credentials(text):
    text = re.sub(r'(?i)((?:token|data|GUAC_AUTH_TOKEN)=)[^&\s"\']+', r'\1[redacted]', text)
    return re.sub(r'(/guacamole/api/tokens/)[^/?\s"\']+', r'\1[redacted]', text)


class CredentialURLFilter(logging.Filter):
    def filter(self, record):
        return _clean_record(record, _redact_credentials)

# CR/LF và ký tự điều khiển từ input (username, path đã decode %0a, tên file...) bị escape
# để mỗi record luôn là đúng một dòng, không giả được event mới trong stdout/Loki (TC-096).
_UNSAFE_LOG_CHARS = re.compile(r'[\x00-\x1f\x7f\x85\u2028\u2029]')


class SingleLineFilter(logging.Filter):
    def filter(self, record):
        return _clean_record(record, lambda text: _UNSAFE_LOG_CHARS.sub(lambda m: repr(m.group())[1:-1], text))


def setup_logging():
    """Configure structured logging for MalSec."""
    # Root logger formatting
    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )
    
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    
    # Configure malsec logger
    logger.setLevel(logging.INFO)
    logger.addFilter(CredentialURLFilter())
    logger.addFilter(SingleLineFilter())
    if not logger.handlers:
        logger.addHandler(handler)
        
    # Silence noisy dependencies
    logging.getLogger("passlib").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)
    for name in ('uvicorn.access', 'uvicorn.error'):
        logging.getLogger(name).addFilter(CredentialURLFilter())
        logging.getLogger(name).addFilter(SingleLineFilter())
    
    logger.info("[SYSTEM] MalSec Logging System initialized successfully.")


# SQLAlchemy hook to automatically mirror database AuditLogs to stdout
@event.listens_for(AuditLog, "after_insert")
def on_audit_log_insert(mapper, connection, target):
    try:
        user_info = f"UserID:{target.user_id}"
        # Safely check if user relation is loaded in object dict
        user_obj = target.__dict__.get("user")
        if user_obj and hasattr(user_obj, "username"):
            role_str = f" ({user_obj.role})" if hasattr(user_obj, "role") else ""
            user_info = f"{user_obj.username}{role_str}"
            
        ip = target.ip_address or "unknown"
        action = (target.action or "UNKNOWN").upper()
        details = target.target or ""
        
        logger.info(f"[ACTION] User: {user_info} | Action: {action} | IP: {ip} | Details: {details}")
    except Exception as e:
        logger.info(f"[ACTION] UserID: {target.user_id} | Action: {target.action} | IP: {target.ip_address} | Details: {target.target}")
