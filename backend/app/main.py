import time
from fastapi import FastAPI, Request, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import settings
from app.database import engine, Base, SessionLocal
from app.models import User
from app.security import get_password_hash
from app.routers import auth, users, classes, labs, submissions, admin, configuration, semesters, messages, community
from app.logging_config import setup_logging, logger
from app.request_utils import get_client_ip, extract_user_from_request

# Khởi tạo hệ thống logging
setup_logging()

# Khởi tạo bảng CSDL (Tự động đồng bộ Schema)
# Thử kết nối nhiều lần phòng trường hợp Postgres Container khởi động chậm hơn FastAPI
for i in range(5):
    try:
        Base.metadata.create_all(bind=engine)
        # Migration an toàn: Tự động bổ sung cột grade_tag vào bảng labs nếu chưa có
        with engine.connect() as conn:
            from sqlalchemy import text
            conn.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS grade_tag VARCHAR;"))
            conn.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS attachment_files JSONB DEFAULT '[]'::jsonb;"))
            conn.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS vm_drive_mode VARCHAR DEFAULT 'default';"))
            conn.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS vm_drive_files JSONB DEFAULT '[]'::jsonb;"))
            conn.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS disable_vm_copy BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS disable_vm_paste BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS is_exam_mode BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS cpu_cores INTEGER;"))
            conn.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS ram_mb INTEGER;"))
            conn.execute(text("ALTER TABLE classes ADD COLUMN IF NOT EXISTS semester VARCHAR DEFAULT 'unknown';"))
            conn.execute(text("ALTER TABLE classes ADD COLUMN IF NOT EXISTS is_blocked BOOLEAN DEFAULT FALSE;"))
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


@app.middleware("http")
async def log_requests_middleware(request: Request, call_next):
    start_time = time.perf_counter()
    client_ip = get_client_ip(request)
    user_str = extract_user_from_request(request)
    path = request.url.path
    method = request.method
    query = f"?{request.url.query}" if request.url.query else ""

    try:
        response = await call_next(request)
        duration_ms = (time.perf_counter() - start_time) * 1000
        status_code = response.status_code

        # Bỏ qua log spam endpoint healthcheck gốc nếu thành công
        if path == "/" and status_code == 200:
            return response

        log_msg = f"[API] {status_code} | {method} {path}{query} | User: {user_str} | IP: {client_ip} | {duration_ms:.1f}ms"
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
        f"[API_ERROR] {exc.status_code} | {request.method} {request.url.path} | User: {user_str} | IP: {client_ip} | Reason: {exc.detail}"
    )
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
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
        f"[UNHANDLED] {request.method} {request.url.path} | User: {user_str} | IP: {client_ip} | {type(exc).__name__}: {exc}",
        exc_info=True
    )
    return JSONResponse(
        status_code=500,
        # Không trả chi tiết lỗi/stack trace cho client; chi tiết đã được ghi log phía server
        content={"detail": "Internal server error"}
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

@app.get("/")
def read_root():
    return {"message": "MalSec LMS API is running normally"}

# --- DATA SEEDING (SYSTEM STARTUP EVENT) ---
@app.on_event("startup")
def seed_data():
    db = SessionLocal()
    try:
        # Auto-migration: Ensure template_vmid columns exist
        try:
            from sqlalchemy import text
            db.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS template_vmid INTEGER;"))
            db.execute(
                text("UPDATE labs SET template_vmid = :value WHERE template_vmid IS NULL"),
                {"value": settings.DEFAULT_TEMPLATE_VMID},
            )
            db.execute(text("ALTER TABLE labs ALTER COLUMN template_vmid DROP DEFAULT;"))
            db.execute(text("ALTER TABLE labs ALTER COLUMN template_vmid SET NOT NULL;"))
            db.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS vm_protocol VARCHAR;"))
            db.execute(
                text("UPDATE labs SET vm_protocol = :value WHERE vm_protocol IS NULL"),
                {"value": settings.DEFAULT_VM_PROTOCOL},
            )
            db.execute(text("ALTER TABLE labs ALTER COLUMN vm_protocol DROP DEFAULT;"))
            db.execute(text("ALTER TABLE labs ALTER COLUMN vm_protocol SET NOT NULL;"))
            db.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS vm_port INTEGER;"))
            db.execute(
                text("UPDATE labs SET vm_port = :value WHERE vm_port IS NULL"),
                {"value": settings.DEFAULT_VM_PORT},
            )
            db.execute(text("ALTER TABLE labs ALTER COLUMN vm_port DROP DEFAULT;"))
            db.execute(text("ALTER TABLE labs ALTER COLUMN vm_port SET NOT NULL;"))
            db.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS vm_username VARCHAR;"))
            db.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS vm_password VARCHAR;"))
            db.execute(text("ALTER TABLE labs ADD COLUMN IF NOT EXISTS is_linked_clone BOOLEAN DEFAULT TRUE;"))
            db.execute(text("UPDATE labs SET is_linked_clone = TRUE WHERE is_linked_clone IS NULL;"))
            db.execute(text("ALTER TABLE labs ALTER COLUMN is_linked_clone SET NOT NULL;"))
            db.commit()
        except Exception as e:
            db.rollback()
            print(f"Auto migration template_vmid / is_linked_clone: {e}")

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
