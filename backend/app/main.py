import time
from fastapi import FastAPI, Request, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import settings
from app.database import engine, Base, SessionLocal
from app.models import User
from app.security import get_password_hash
from app.routers import auth, users, classes, labs, submissions, admin, configuration, semesters, messages, community, guacamole
from app.logging_config import setup_logging, logger
from app.request_utils import get_client_ip, extract_user_from_request, request_ctx, verified_claims, current_request_id
from app.audit import record_audit
from starlette.concurrency import run_in_threadpool
import threading
import uuid
from urllib.parse import parse_qsl, urlencode
import re

# Khởi tạo hệ thống logging
setup_logging()

# Khởi tạo bảng CSDL (Tự động đồng bộ Schema)
# Thử kết nối nhiều lần phòng trường hợp Postgres Container khởi động chậm hơn FastAPI
for i in range(5):
    try:
        Base.metadata.create_all(bind=engine)
        # Dev schema transition only: discard legacy per-VM lab configuration.
        # No data is copied; machine definitions must be created in lab_vms.
        # Ownership now uses naming/inventory; the old mapping FK must not
        # prevent deletion of lab_vms after the mapping model was removed.
        with engine.connect() as conn:
            from sqlalchemy import text
            conn.execute(text("""
                DROP TABLE IF EXISTS lab_vms_instances;
                ALTER TABLE labs
                    DROP COLUMN IF EXISTS template_vmid,
                    DROP COLUMN IF EXISTS is_linked_clone,
                    DROP COLUMN IF EXISTS cpu_cores,
                    DROP COLUMN IF EXISTS ram_mb,
                    DROP COLUMN IF EXISTS vm_protocol,
                    DROP COLUMN IF EXISTS vm_port,
                    DROP COLUMN IF EXISTS vm_username,
                    DROP COLUMN IF EXISTS vm_password,
                    DROP COLUMN IF EXISTS vm_drive_mode,
                    DROP COLUMN IF EXISTS vm_drive_files;
            """))
            conn.execute(text("ALTER TABLE classes ADD COLUMN IF NOT EXISTS semester VARCHAR DEFAULT 'unknown';"))
            conn.execute(text("ALTER TABLE lab_vms ADD COLUMN IF NOT EXISTS is_exam_submission_vm BOOLEAN NOT NULL DEFAULT FALSE;"))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS student_vm_ips (
                    vmid INTEGER PRIMARY KEY,
                    student_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    lab_id INTEGER NOT NULL REFERENCES labs(id) ON DELETE CASCADE,
                    lab_vm_id INTEGER NOT NULL REFERENCES lab_vms(id) ON DELETE CASCADE,
                    ip_address VARCHAR(45) NOT NULL UNIQUE,
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    CONSTRAINT uq_student_vm_ips_owner UNIQUE (student_id, lab_id, lab_vm_id)
                );
                CREATE INDEX IF NOT EXISTS ix_student_vm_ips_student_id ON student_vm_ips (student_id);
                CREATE INDEX IF NOT EXISTS ix_student_vm_ips_lab_id ON student_vm_ips (lab_id);
                CREATE INDEX IF NOT EXISTS ix_student_vm_ips_lab_vm_id ON student_vm_ips (lab_vm_id);
            """))
            conn.execute(text("ALTER TABLE classes ADD COLUMN IF NOT EXISTS is_blocked BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS result VARCHAR DEFAULT 'success';"))
            conn.execute(text("ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS correlation_id VARCHAR;"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_audit_logs_correlation_id ON audit_logs (correlation_id);"))
            conn.execute(text("ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS actor_username VARCHAR;"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_audit_logs_actor_username ON audit_logs (actor_username);"))
            # Điền bù cho dòng cũ còn user_id; dòng đã bị SET NULL trước bản này thì không khôi phục được
            conn.execute(text("UPDATE audit_logs a SET actor_username = u.username FROM users u WHERE a.user_id = u.id AND a.actor_username IS NULL;"))
            conn.execute(text("UPDATE classes SET semester = 'unknown' WHERE semester IS NULL;"))
            # Auto-seed semesters table from classes table if empty
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS semesters (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR UNIQUE NOT NULL,
                    is_active BOOLEAN DEFAULT FALSE NOT NULL,
                    description VARCHAR,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """))
            conn.execute(text("UPDATE semesters SET created_at = CURRENT_TIMESTAMP WHERE created_at IS NULL;"))
            # Populate semesters from existing classes if semesters table is empty
            sem_count = conn.execute(text("SELECT COUNT(*) FROM semesters;")).scalar()
            if sem_count == 0:
                conn.execute(text("""
                    INSERT INTO semesters (name, is_active, description, created_at)
                    SELECT DISTINCT semester, FALSE, 'Imported from existing classes', CURRENT_TIMESTAMP
                    FROM classes 
                    WHERE semester IS NOT NULL AND semester != 'unknown'
                    ON CONFLICT (name) DO NOTHING;
                """))
                # Set first semester active if exists, else insert current term like FA26 or SP26
                active_count = conn.execute(text("SELECT COUNT(*) FROM semesters WHERE is_active = TRUE;")).scalar()
                if active_count == 0:
                    first_id = conn.execute(text("SELECT id FROM semesters ORDER BY id ASC LIMIT 1;")).scalar()
                    if first_id:
                        conn.execute(text("INSERT INTO semesters (name, is_active, description, created_at) VALUES ('FA26', TRUE, 'Default Semester', CURRENT_TIMESTAMP);"))

            # Create vm_tool_files table for file ownership tracking
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS vm_tool_files (
                    id SERIAL PRIMARY KEY,
                    filename VARCHAR NOT NULL,
                    scope VARCHAR NOT NULL DEFAULT 'common',
                    uploaded_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    size_bytes INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_vm_tool_files_scope ON vm_tool_files(scope);
                CREATE INDEX IF NOT EXISTS idx_vm_tool_files_filename ON vm_tool_files(filename);
                ALTER TABLE vm_tool_files ADD COLUMN IF NOT EXISTS sha256 VARCHAR(64);
                ALTER TABLE vm_tool_files ADD COLUMN IF NOT EXISTS approved_sha256 VARCHAR(64);
                ALTER TABLE vm_tool_files ADD COLUMN IF NOT EXISTS approved_version INTEGER;
            """))
            conn.commit()
        break
    except Exception as e:
        logger.warning(f"Database connection or migration failed, retrying {i+1}/5... Error: {e}")
        time.sleep(3)

app = FastAPI(
    title="MalSec LMS API",
    description="Malware Analysis Lab Learning Management System",
    version="1.0.0"
)

# Cấu hình CORS để cho phép Frontend React giao tiếp API mượt mà
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# Request định kỳ của trình duyệt, không phải thao tác của người dùng: không ghi audit.
AUDIT_SKIP_PATHS = re.compile(r"/vm-heartbeat$")
# TC-083 / CM-051: lỗi 5xx không trả chi tiết nội bộ (Proxmox, SSH, DB) cho client; chi tiết chỉ nằm trong log theo ReqID
GENERIC_5XX = {
    500: "Lỗi máy chủ nội bộ. Vui lòng thử lại sau.",
    502: "Dịch vụ máy ảo/hạ tầng đang gặp lỗi. Vui lòng thử lại hoặc báo giảng viên.",
}


def error_content(status_code: int, detail):
    """503 trong code là câu cố định nên giữ; mọi 5xx khác thay bằng thông báo chung kèm request_id để tra log."""
    if status_code >= 500 and status_code != 503:
        return {"detail": GENERIC_5XX.get(status_code, GENERIC_5XX[500]), "request_id": current_request_id()}
    return {"detail": detail}


@app.middleware("http")
async def log_requests_middleware(request: Request, call_next):
    start_time = time.perf_counter()
    ctx = {"id": uuid.uuid4().hex, "audited": False}
    request_ctx.set(ctx)
    client_ip = get_client_ip(request)
    user_str = extract_user_from_request(request)
    path = re.sub(r'(/guacamole/api/tokens/)[^/]+', r'\1[redacted]', request.url.path)
    method = request.method
    safe_query = urlencode([(key, '[redacted]' if key.lower() in {'token', 'data', 'guac_auth_token'} else value)
                            for key, value in parse_qsl(request.url.query)])
    query = f"?{safe_query}" if safe_query else ""

    try:
        response = await call_next(request)
        duration_ms = (time.perf_counter() - start_time) * 1000
        status_code = response.status_code

        # Bỏ qua log spam endpoint healthcheck gốc nếu thành công
        if path == "/" and status_code == 200:
            return response

        response.headers["X-Request-ID"] = ctx["id"]

        # Thao tác ghi thành công mà route chưa tự ghi AuditLog (sửa/xóa Lab, VM, xóa lớp...) vẫn có dấu vết.
        if method in WRITE_METHODS and status_code < 400 and not ctx["audited"] and not AUDIT_SKIP_PATHS.search(path):
            claims = verified_claims(request)
            route_path = getattr(request.scope.get("route"), "path", path)
            await run_in_threadpool(
                record_audit, f"{method} {route_path}", f"{method} {path}{query}", client_ip, "success",
                claims.get("sub") if claims else None,
            )

        log_msg = f"[API] {status_code} | {method} {path}{query} | User: {user_str} | IP: {client_ip} | {duration_ms:.1f}ms | ReqID: {ctx['id']}"
        if status_code >= 500:
            logger.error(log_msg)
        elif status_code >= 400:
            logger.warning(log_msg)
        else:
            logger.info(log_msg)

        if duration_ms > 1500:
            logger.warning(
                f"[SLOW_REQUEST] {method} {path}{query} took {duration_ms:.1f}ms (>1500ms) | User: {user_str} | IP: {client_ip}"
            )

        return response
    except Exception as exc:
        duration_ms = (time.perf_counter() - start_time) * 1000
        logger.error(
            f"[EXCEPTION] 500 | {method} {path}{query} | User: {user_str} | IP: {client_ip} | {duration_ms:.1f}ms | Error: {exc}",
            exc_info=True
        )
        raise exc


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    client_ip = get_client_ip(request)
    user_str = extract_user_from_request(request)
    headers = getattr(exc, "headers", None)
    logger.warning(
        f"[API_ERROR] {exc.status_code} | {request.method} {request.url.path} | User: {user_str} | IP: {client_ip} | Reason: {exc.detail} | ReqID: {current_request_id()}"
    )
    if exc.status_code in (401, 403, 429):
        login_username = getattr(request.state, "login_username", None)
        if login_username is not None:
            action = "login_rate_limited" if exc.status_code == 429 else "login_failed"
            result, username = "failure", login_username
            target = f"username='{login_username[:100]}' | {exc.status_code} {exc.detail}"
        else:
            claims = verified_claims(request)
            action = {401: "auth_denied", 403: "access_denied", 429: "rate_limited"}[exc.status_code]
            result, username = "denied", (claims.get("sub") if claims else None)
            target = f"{request.method} {request.url.path} | {exc.status_code} {exc.detail}"
        await run_in_threadpool(record_audit, action, target, client_ip, result, username)
    return JSONResponse(
        status_code=exc.status_code,
        content=error_content(exc.status_code, exc.detail),
        headers=headers
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    from fastapi.encoders import jsonable_encoder
    client_ip = get_client_ip(request)
    user_str = extract_user_from_request(request)
    errors = exc.errors()
    error_details = "; ".join([f"{'.'.join(str(loc) for loc in err.get('loc', []))}: {err.get('msg')}" for err in errors])
    logger.warning(
        f"[VALIDATION_ERROR] 422 | {request.method} {request.url.path} | User: {user_str} | IP: {client_ip} | InvalidFields: {error_details}"
    )
    return JSONResponse(
        status_code=422,
        content={"detail": jsonable_encoder(errors)}
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    client_ip = get_client_ip(request)
    user_str = extract_user_from_request(request)
    logger.error(
        f"[UNHANDLED] {request.method} {request.url.path} | User: {user_str} | IP: {client_ip} | ReqID: {current_request_id()} | {type(exc).__name__}: {exc}",
        exc_info=True
    )
    claims = verified_claims(request)
    await run_in_threadpool(
        record_audit, "server_error", f"{request.method} {request.url.path} | {type(exc).__name__}", client_ip,
        "failure", claims.get("sub") if claims else None,
    )
    rid = current_request_id()
    return JSONResponse(
        status_code=500,
        content=error_content(500, None),
        headers={"X-Request-ID": rid} if rid else None,
    )


# Register API Routers
app.include_router(auth.router, prefix="/api")
app.include_router(users.router, prefix="/api")
app.include_router(classes.router, prefix="/api")
app.include_router(labs.router, prefix="/api")
app.include_router(submissions.router, prefix="/api")
app.include_router(admin.router, prefix="/api")
app.include_router(configuration.router, prefix="/api")
app.include_router(semesters.router, prefix="/api")
app.include_router(messages.router, prefix="/api")
app.include_router(community.router, prefix="/api")
app.include_router(guacamole.router)


_lease_worker_stop = threading.Event()
_lease_worker = None


@app.on_event("startup")
def start_lease_cleanup():
    global _lease_worker
    from app.services.session_service import cleanup_expired
    _lease_worker_stop.clear()

    def run():
        while not _lease_worker_stop.is_set():
            try:
                cleanup_expired()
            except Exception:
                logger.warning("[VM_LEASE] Cleanup unavailable; will retry")
            _lease_worker_stop.wait(1)

    _lease_worker = threading.Thread(target=run, daemon=True, name="vm-lease-cleanup")
    _lease_worker.start()


@app.on_event("shutdown")
def stop_lease_cleanup():
    _lease_worker_stop.set()
    if _lease_worker:
        _lease_worker.join(timeout=2)

@app.get("/")
def read_root():
    return {"message": "MalSec LMS API is running normally"}

# --- DATA SEEDING (SYSTEM STARTUP EVENT) ---
@app.on_event("startup")
def seed_data():
    db = SessionLocal()
    try:
        # Initialize admin account on empty database
        user_count = db.query(User).count()

        if user_count == 0:
            print("Initializing default admin account...")
            admin_user = User(
                username=settings.INITIAL_ADMIN_USERNAME,
                password_hash=get_password_hash(settings.INITIAL_ADMIN_PASSWORD),
                full_name=settings.INITIAL_ADMIN_FULL_NAME,
                role="admin",
                email=settings.INITIAL_ADMIN_EMAIL,
                is_active=True
            )
            db.add(admin_user)
            db.commit()

            print("Default admin account created successfully.")
    except Exception as e:
        print(f"Error during admin account initialization: {e}")
    finally:
        db.close()
