from pydantic import BaseModel, Field, computed_field, field_validator
from typing import List, Dict, Any, Optional, Literal
from datetime import datetime
from app.config import settings

# --- TOKEN & LOGIN SCHEMAS ---
class Token(BaseModel):
    access_token: str
    token_type: str
    role: str
    full_name: str
    username: str
    email: Optional[str] = None

class TokenData(BaseModel):
    username: Optional[str] = None
    role: Optional[str] = None

class LoginSchema(BaseModel):
    username: str
    password: str

class PasswordChange(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=6)

class ProfileUpdate(BaseModel):
    full_name: Optional[str] = None
    email: Optional[str] = None



# --- USER SCHEMAS ---
class UserBase(BaseModel):
    username: str
    full_name: str
    role: str
    email: Optional[str] = None
    is_active: Optional[bool] = True

class UserCreate(UserBase):
    password: str

class UserUpdate(BaseModel):
    full_name: Optional[str] = None
    password: Optional[str] = None
    role: Optional[str] = None
    email: Optional[str] = None
    is_active: Optional[bool] = None

class UserOut(UserBase):
    id: int
    created_at: datetime

    class Config:
        from_attributes = True

# --- CLASS SCHEMAS ---
class ClassBase(BaseModel):
    name: str
    description: Optional[str] = None
    semester: Optional[str] = "unknown"
    is_blocked: Optional[bool] = False

class ClassCreate(ClassBase):
    pass

class ClassUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    semester: Optional[str] = None
    is_blocked: Optional[bool] = None

class ClassOut(ClassBase):
    id: int
    created_at: datetime

    class Config:
        from_attributes = True

class ClassWithStudents(ClassOut):
    users: List[UserOut] = []

    class Config:
        from_attributes = True

# --- EXTENSION REQUEST SCHEMAS ---
class ExtensionRequestCreate(BaseModel):
    reason: str

class ExtensionRequestRespond(BaseModel):
    status: Literal["approved", "rejected"]
    granted_deadline: Optional[datetime] = None
    response_note: Optional[str] = None

class ExtensionRequestBatchRespond(BaseModel):
    request_ids: Optional[List[int]] = None # If None or empty, applies to all pending requests in the lab
    status: Literal["approved", "rejected"]
    granted_deadline: Optional[datetime] = None
    response_note: Optional[str] = None

class ExtensionRequestOut(BaseModel):
    id: int
    lab_id: int
    student_id: int
    student: Optional[UserOut] = None
    reason: str
    status: str
    granted_deadline: Optional[datetime] = None
    response_note: Optional[str] = None
    created_at: datetime
    responded_at: Optional[datetime] = None

    @computed_field
    @property
    def student_username(self) -> Optional[str]:
        return self.student.username if self.student else None

    @computed_field
    @property
    def student_name(self) -> Optional[str]:
        return self.student.full_name if self.student else None

    class Config:
        from_attributes = True

# --- DIRECT MESSAGE SCHEMAS ---
class DirectMessageCreate(BaseModel):
    recipient_id: int
    content: str

class DirectMessageOut(BaseModel):
    id: int
    sender_id: int
    recipient_id: int
    content: str
    is_read: bool
    created_at: datetime
    sender: Optional[UserOut] = None
    recipient: Optional[UserOut] = None

    class Config:
        from_attributes = True

# --- CLASS POST & COMMENT SCHEMAS ---
class ClassCommentCreate(BaseModel):
    content: str

class ClassCommentOut(BaseModel):
    id: int
    post_id: int
    author_id: int
    author: Optional[UserOut] = None
    content: str
    created_at: datetime

    class Config:
        from_attributes = True

class ClassPostCreate(BaseModel):
    content: str

class ClassPostOut(BaseModel):
    id: int
    class_id: int
    author_id: int
    author: Optional[UserOut] = None
    content: str
    created_at: datetime
    comments: List[ClassCommentOut] = []

    class Config:
        from_attributes = True

# --- SEMESTER SCHEMAS ---
class SemesterBase(BaseModel):
    name: str
    description: Optional[str] = None
    is_active: Optional[bool] = False

class SemesterCreate(SemesterBase):
    pass

class SemesterUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    is_active: Optional[bool] = None

class SemesterOut(SemesterBase):
    id: int
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True

# --- LAB SCHEMAS ---
class LabBase(BaseModel):
    title: str
    description: Optional[str] = None
    grade_tag: Optional[str] = None
    form_fields: List[Dict[str, Any]] = []
    attachment_files: Optional[List[Dict[str, Any]]] = []
    deadline: datetime
    late_policy: Dict[str, Any] = {
        "allow_late": True,
        "penalty_per_hour_percent": 0.0,
        "max_penalty_percent": 0.0
    }
    individual_extensions: Optional[Dict[str, str]] = {}
    is_active: Optional[bool] = True
    enable_vm: Optional[bool] = True
    template_vmid: Optional[int] = settings.DEFAULT_TEMPLATE_VMID
    is_linked_clone: Optional[bool] = True
    vm_protocol: Literal["rdp", "vnc", "ssh"] = settings.DEFAULT_VM_PROTOCOL
    vm_port: int = Field(default=settings.DEFAULT_VM_PORT, ge=1, le=65535)
    vm_username: Optional[str] = None
    vm_drive_mode: Optional[Literal["default", "custom"]] = "default"
    vm_drive_files: Optional[List[str]] = []
    disable_vm_copy: Optional[bool] = False
    disable_vm_paste: Optional[bool] = False
    is_exam_mode: Optional[bool] = False
    cpu_cores: Optional[int] = None
    ram_mb: Optional[int] = None
    class_id: int

class LabCreate(LabBase):
    vm_password: Optional[str] = Field(default=None, min_length=1)

class LabUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    grade_tag: Optional[str] = None
    form_fields: Optional[List[Dict[str, Any]]] = None
    attachment_files: Optional[List[Dict[str, Any]]] = None
    deadline: Optional[datetime] = None
    late_policy: Optional[Dict[str, Any]] = None
    individual_extensions: Optional[Dict[str, str]] = None
    is_active: Optional[bool] = None
    enable_vm: Optional[bool] = None
    template_vmid: Optional[int] = None
    is_linked_clone: Optional[bool] = None
    vm_protocol: Optional[Literal["rdp", "vnc", "ssh"]] = None
    vm_port: Optional[int] = Field(default=None, ge=1, le=65535)
    vm_username: Optional[str] = None
    vm_password: Optional[str] = Field(default=None, min_length=1)
    vm_drive_mode: Optional[Literal["default", "custom"]] = None
    vm_drive_files: Optional[List[str]] = None
    disable_vm_copy: Optional[bool] = None
    disable_vm_paste: Optional[bool] = None
    is_exam_mode: Optional[bool] = None
    cpu_cores: Optional[int] = None
    ram_mb: Optional[int] = None
    class_id: Optional[int] = None

class LabClone(BaseModel):
    target_class_id: int
    new_title: Optional[str] = None
    new_deadline: Optional[datetime] = None
    grade_tag: Optional[str] = None


class LabOut(LabBase):
    id: int
    created_by_id: int
    created_at: datetime

    class Config:
        from_attributes = True

# --- SUBMISSION SCHEMAS ---
class SubmissionBase(BaseModel):
    lab_id: int
    answers: Dict[str, Any] = {}

class SubmissionCreate(SubmissionBase):
    pass

class SubmissionDraft(BaseModel):
    answers: Dict[str, Any] = {}

class SubmissionOut(BaseModel):
    id: int
    lab_id: int
    student_id: int
    student: Optional[UserOut] = None
    answers: Dict[str, Any]
    file_attachments: List[Dict[str, Any]] = []
    status: str
    score: Optional[float] = None
    late_penalty: float
    comment: Optional[str] = None
    submitted_at: Optional[datetime] = None
    updated_at: datetime
    is_plagiarized: bool
    plagiarism_score: float
    plagiarism_details: Optional[List[Dict[str, Any]]] = []

    @field_validator("answers", mode="before")
    @classmethod
    def _coerce_answers(cls, value):
        # Dữ liệu cũ có thể bị lưu sai kiểu (list/chuỗi); trả về dict rỗng thay vì lỗi 500
        return value if isinstance(value, dict) else {}

    class Config:
        from_attributes = True

class GradeSubmissionSchema(BaseModel):
    # Thang điểm 0 - 10 (không chấp nhận NaN/Infinity)
    score: float = Field(..., ge=0, le=10, allow_inf_nan=False)
    comment: Optional[str] = None
    request_resubmit: Optional[bool] = False

# --- AUDIT LOG SCHEMAS ---
class AuditLogOut(BaseModel):
    id: int
    user_id: Optional[int] = None
    user: Optional[UserOut] = None
    action: str
    target: Optional[str] = None
    ip_address: Optional[str] = None
    timestamp: datetime

    class Config:
        from_attributes = True
