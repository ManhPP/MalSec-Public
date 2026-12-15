import os
import re
import shutil
import zipfile
import uuid
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException, Request, status, UploadFile, File, Query, Form, Header
from sqlalchemy.orm import Session, joinedload
from typing import List, Dict, Any, Optional
from app.database import get_db
from app.config import settings
from app.logging_config import logger
from app.models import Lab, LabVM, User, UserSession, Class, AuditLog, VmToolFile, ExtensionRequest
from app.request_utils import get_client_ip, current_request_id
from app.schemas import LabOut, LabCreate, LabUpdate, LabClone, ExtensionRequestCreate, ExtensionRequestRespond, ExtensionRequestBatchRespond, ExtensionRequestOut, VMLeasePayload
from app.security import require_lecturer, require_student, get_current_user, get_current_session, require_any_user
from app.services.file_service import FileService
from app.services.iso_tool_service import IsoToolService

router = APIRouter(prefix="/labs", tags=["Labs"])


def _filter_lab_attachments_for_user(lab: Lab, user: User) -> LabOut:
    """Nếu là sinh viên, lọc chỉ hiển thị các attachment_files mà sinh viên này được phép xem"""
    lab_out = LabOut.model_validate(lab)
    if user.role == "student":
        filtered_files = []
        for att in (lab.attachment_files or []):
            vis_mode = att.get("visibility_mode", "all")
            allowed_students = att.get("allowed_students", [])
            if vis_mode == "all" or user.username in allowed_students:
                filtered_files.append(att)
        lab_out.attachment_files = filtered_files
    return lab_out


@router.get("/", response_model=List[LabOut])
def get_all_labs(
    db: Session = Depends(get_db), 
    current_user: User = Depends(require_lecturer)
):
    """API Lấy toàn bộ danh sách bài lab (Giảng viên/Admin)"""
    if current_user.role == "lecturer":
        class_ids = [c.id for c in current_user.classes]
        return db.query(Lab).filter(Lab.class_id.in_(class_ids)).order_by(Lab.id.desc()).all()
    return db.query(Lab).order_by(Lab.id.desc()).all()

@router.get("/class/{class_id}", response_model=List[LabOut])
def get_labs_by_class(
    class_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_user)
):
    """API Lấy danh sách bài lab theo lớp học phần"""
    if current_user.role == "student":
        belongs = db.query(Class).filter(
            Class.id == class_id, 
            Class.users.any(id=current_user.id)
        ).first()
        if not belongs:
            raise HTTPException(status_code=403, detail="Bạn không thuộc lớp học phần này")
        labs = db.query(Lab).filter(Lab.class_id == class_id, Lab.is_active == True).order_by(Lab.id.desc()).all()
        return [_filter_lab_attachments_for_user(l, current_user) for l in labs]
    elif current_user.role == "lecturer":
        belongs = db.query(Class).filter(
            Class.id == class_id,
            Class.users.any(id=current_user.id)
        ).first()
        if not belongs:
            raise HTTPException(status_code=403, detail="Bạn không quản lý lớp học phần này")
        return db.query(Lab).filter(Lab.class_id == class_id).order_by(Lab.id.desc()).all()
    else: # admin
        return db.query(Lab).filter(Lab.class_id == class_id).order_by(Lab.id.desc()).all()

@router.get("/student/active", response_model=List[LabOut])
def get_active_student_labs(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student)
):
    """API Lấy danh sách toàn bộ các bài lab đang hoạt động cho tất cả lớp của Sinh viên hiện tại"""
    class_ids = [c.id for c in current_user.classes]
    if not class_ids:
        return []
    labs = db.query(Lab).filter(
        Lab.class_id.in_(class_ids), 
        Lab.is_active == True
    ).order_by(Lab.deadline.asc()).all()
    return [_filter_lab_attachments_for_user(l, current_user) for l in labs]

@router.get("/{lab_id}", response_model=LabOut)
def get_lab_detail(
    lab_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_user)
):
    """API Lấy thông tin chi tiết bài lab (bao gồm cấu trúc Form câu hỏi)"""
    lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")
        
    # Nếu sinh viên xem, kiểm tra quyền lớp học
    if current_user.role == "student":
        belongs = db.query(Class).filter(
            Class.id == lab.class_id, 
            Class.users.any(id=current_user.id)
        ).first()
        if not belongs:
            raise HTTPException(status_code=403, detail="Bạn không thuộc lớp học phần chứa bài lab này")
        if not lab.is_active:
            raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")
        return _filter_lab_attachments_for_user(lab, current_user)

    if current_user.role == "lecturer":
        belongs = db.query(Class).filter(
            Class.id == lab.class_id,
            Class.users.any(id=current_user.id)
        ).first()
        if not belongs:
            raise HTTPException(status_code=403, detail="Bạn không quản lý lớp học phần chứa bài lab này")
            
    return lab

def _validate_lab_vm(configuration: LabVM, enabled: bool) -> None:
    """Apply the original Malsec VM checks to each saved machine definition."""
    configuration.vm_username = (configuration.vm_username or "").strip() or None
    configuration.vm_password = configuration.vm_password or None
    if not enabled:
        return
    if configuration.template_vmid is None or not (
            settings.TEMPLATE_VMID_MIN <= configuration.template_vmid <= settings.TEMPLATE_VMID_MAX):
        raise HTTPException(status_code=422, detail=(
            "VM template phải nằm trong dải "
            f"{settings.TEMPLATE_VMID_MIN} - {settings.TEMPLATE_VMID_MAX}"))
    if configuration.vm_protocol in {"rdp", "ssh"} and not configuration.vm_username:
        raise HTTPException(status_code=422, detail="RDP/SSH yêu cầu tên đăng nhập máy ảo")
    if not configuration.vm_password:
        raise HTTPException(status_code=422, detail="Vui lòng nhập mật khẩu kết nối máy ảo")

def _validate_lab_iso_selection(configuration: LabVM, user: User, db: Session) -> None:
    IsoToolService.validate_iso_selection(
        configuration.vm_drive_files or [], user.username, db=db, allow_all_private=user.role == "admin",
    )


def _validate_exam_submission_vms(definitions: List[LabVM], is_exam_mode: bool) -> None:
    selected = sum(bool(configuration.is_exam_submission_vm) for configuration in definitions)
    
    if is_exam_mode:
        if selected == 0:
            raise HTTPException(status_code=422, detail="Chế độ thi (Exam Mode) yêu cầu phải chọn 1 máy ảo làm máy nộp bài")
        if selected > 1:
            raise HTTPException(status_code=422, detail="Chế độ thi (Exam Mode) chỉ cho phép chọn duy nhất 1 máy nộp bài")
    else:
        # Nếu không phải bài thi thì không được đánh dấu máy nào là máy nộp bài thi
        if selected > 0:
            raise HTTPException(status_code=422, detail="Không thể chỉ định máy nộp bài thi khi bài lab chưa bật chế độ thi (Exam Mode)")

@router.post("/", response_model=LabOut, status_code=status.HTTP_201_CREATED)
def create_lab(
    lab_data: LabCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer)
):
    """API Tạo bài tập Lab mới kèm thiết kế Form câu hỏi động (Giảng viên/Admin)"""
    # Đảm bảo lớp học phần tồn tại
    class_exists = db.query(Class).filter(Class.id == lab_data.class_id).first()
    if not class_exists:
        raise HTTPException(status_code=404, detail="Không tìm thấy lớp học phần")
        
    if current_user.role == "lecturer" and current_user not in class_exists.users:
        raise HTTPException(status_code=403, detail="Bạn không có quyền tạo bài lab cho lớp học phần này")

    vm_fields = ("template_vmid", "is_linked_clone", "vm_protocol", "vm_port", "vm_username",
                 "vm_password", "vm_drive_mode", "vm_drive_files", "cpu_cores", "ram_mb")
    if lab_data.vms and set(vm_fields) & lab_data.model_fields_set:
        raise HTTPException(status_code=422, detail="Không kết hợp cấu hình VM đơn và danh sách vms")
    rows = ([item.model_dump() for item in lab_data.vms] if "vms" in lab_data.model_fields_set
            else [{key: getattr(lab_data, key) for key in vm_fields}])
    # An old flat request may disable VMs and explicitly have no template.
    # Represent that as no machine definition, not an invalid NOT NULL record.
    if not lab_data.enable_vm and "vms" not in lab_data.model_fields_set and lab_data.template_vmid is None:
        rows = []
    if lab_data.enable_vm and not rows:
        raise HTTPException(status_code=422, detail="Bài lab cần ít nhất một cấu hình máy ảo")
    definitions = []
    for values in rows:
        values["is_linked_clone"] = True if values.get("is_linked_clone") is None else values["is_linked_clone"]
        values["vm_drive_mode"] = values.get("vm_drive_mode") or "default"
        values["vm_drive_files"] = values.get("vm_drive_files") or []
        configuration = LabVM(**values)
        _validate_lab_vm(configuration, bool(lab_data.enable_vm))
        definitions.append(configuration)

    _validate_exam_submission_vms(definitions, bool(lab_data.is_exam_mode))
    for configuration in definitions:
        _validate_lab_iso_selection(configuration, current_user, db)

    new_lab = Lab(
        title=lab_data.title,
        description=lab_data.description,
        grade_tag=lab_data.grade_tag.strip() if lab_data.grade_tag and lab_data.grade_tag.strip() else None,
        form_fields=lab_data.form_fields,
        attachment_files=FileService.validate_lab_attachments(lab_data.attachment_files, current_user),
        deadline=lab_data.deadline,
        late_policy=lab_data.late_policy,
        individual_extensions=lab_data.individual_extensions,
        class_id=lab_data.class_id,
        created_by_id=current_user.id,
        is_active=lab_data.is_active,
        enable_vm=lab_data.enable_vm,
        disable_vm_copy=bool(lab_data.disable_vm_copy) if lab_data.disable_vm_copy is not None else False,
        disable_vm_paste=bool(lab_data.disable_vm_paste) if lab_data.disable_vm_paste is not None else False,
        is_exam_mode=bool(lab_data.is_exam_mode) if lab_data.is_exam_mode is not None else False,
    )
    new_lab.vms = definitions
    db.add(new_lab)
    db.commit()
    db.refresh(new_lab)

    # Custom ISO remains one artifact per machine configuration.
    for configuration in new_lab.vms:
        if configuration.vm_drive_mode == "custom" and configuration.vm_drive_files:
            try:
                IsoToolService.build_lab_iso(
                    new_lab.id, configuration.id, configuration.vm_drive_files,
                    db=db, username=current_user.username, allow_all_private=current_user.role == "admin",
                )
            except Exception as e:
                logger.error(f"[LABS] Failed to build custom lab ISO for Lab {new_lab.id}, "
                             f"VM configuration {configuration.id}: {e}")

    # Ghi log hoạt động
    log = AuditLog(
        user_id=current_user.id,
        action="create_lab",
        target=f"Created lab: {new_lab.title} (Class: {class_exists.name})",
        ip_address=get_client_ip(request)
    )
    db.add(log)
    db.commit()
    
    return new_lab

@router.put("/{lab_id}", response_model=LabOut)
def update_lab(
    lab_id: int,
    lab_data: LabUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer)
):
    """API Sửa đổi thông tin bài lab (Giảng viên/Admin)"""
    lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")
        
    if current_user.role == "lecturer":
        class_exists = db.query(Class).filter(Class.id == lab.class_id).first()
        if not class_exists or current_user not in class_exists.users:
            raise HTTPException(status_code=403, detail="Bạn không quản lý lớp chứa bài lab này")
            
    editable_fields = ("cpu_cores", "ram_mb", "vm_drive_mode", "vm_drive_files",
                       "vm_protocol", "vm_port", "vm_username", "vm_password", "is_exam_submission_vm")
    legacy_fields = set(editable_fields) | {"template_vmid", "is_linked_clone"}
    if lab_data.vms is not None and legacy_fields & lab_data.model_fields_set:
        raise HTTPException(status_code=422, detail="Không kết hợp cấu hình VM đơn và danh sách vms")
    changes = {}
    if lab_data.vms is not None:
        for item in lab_data.vms:
            if item.id in changes:
                raise HTTPException(status_code=422, detail="ID cấu hình máy bị lặp")
            changes[item.id] = item.model_dump(exclude_unset=True, exclude_none=True, exclude={"id"})
    elif legacy_fields & lab_data.model_fields_set:
        if len(lab.vms) != 1:
            raise HTTPException(status_code=422, detail="Cần chỉ định cấu hình máy bằng vms[].id")
        configuration = lab.vms[0]
        for key in ("template_vmid", "is_linked_clone"):
            value = getattr(lab_data, key)
            if value is not None and value != getattr(configuration, key):
                raise HTTPException(status_code=422, detail=f"Không được sửa {key} của cấu hình máy")
        changes[configuration.id] = {
            key: getattr(lab_data, key) for key in editable_fields
            if key in lab_data.model_fields_set and getattr(lab_data, key) is not None}
    definitions = {item.id: item for item in lab.vms}
    if changes.keys() - definitions.keys():
        raise HTTPException(status_code=422, detail="Cấu hình máy không thuộc bài lab")
    enabled = lab.enable_vm if lab_data.enable_vm is None else lab_data.enable_vm
    if enabled and not definitions:
        raise HTTPException(status_code=422, detail="Bài lab cần ít nhất một cấu hình máy ảo")
    iso_changed = []
    candidates = {}
    for definition_id, definition in definitions.items():
        definition_changes = changes.get(definition_id, {})
        candidate = LabVM(**{
            key: getattr(definition, key) for key in
            ("template_vmid", "is_linked_clone", *editable_fields)})
        for key, value in definition_changes.items():
            setattr(candidate, key, value)
        _validate_lab_vm(candidate, bool(enabled))
        if "vm_drive_files" in definition_changes or (
            "vm_drive_mode" in definition_changes and candidate.vm_drive_mode == "custom"
        ):
            _validate_lab_iso_selection(candidate, current_user, db)
        if (candidate.vm_drive_mode, candidate.vm_drive_files) != (
                definition.vm_drive_mode, definition.vm_drive_files):
            iso_changed.append(definition_id)
        candidates[definition_id] = candidate
    exam_mode = lab.is_exam_mode if lab_data.is_exam_mode is None else lab_data.is_exam_mode
    _validate_exam_submission_vms(list(candidates.values()), bool(exam_mode))
    for definition_id, definition in definitions.items():
        for key in changes.get(definition_id, {}):
            setattr(definition, key, getattr(candidates[definition_id], key))

    if lab_data.title is not None:
        lab.title = lab_data.title
    if lab_data.description is not None:
        lab.description = lab_data.description
    if lab_data.grade_tag is not None:
        lab.grade_tag = lab_data.grade_tag.strip() or None
    if lab_data.form_fields is not None:
        lab.form_fields = lab_data.form_fields
    if lab_data.attachment_files is not None:
        lab.attachment_files = FileService.validate_lab_attachments(
            lab_data.attachment_files, current_user, lab.attachment_files)
    if lab_data.deadline is not None:
        lab.deadline = lab_data.deadline
    if lab_data.late_policy is not None:
        lab.late_policy = lab_data.late_policy
    if lab_data.individual_extensions is not None:
        lab.individual_extensions = lab_data.individual_extensions
    if lab_data.is_active is not None:
        lab.is_active = lab_data.is_active
    if lab_data.enable_vm is not None:
        lab.enable_vm = lab_data.enable_vm
    if lab_data.class_id is not None:

        # Check class exists
        class_exists = db.query(Class).filter(Class.id == lab_data.class_id).first()
        if not class_exists:
            raise HTTPException(status_code=404, detail="Không tìm thấy lớp học phần")
        if current_user.role == "lecturer" and current_user not in class_exists.users:
            raise HTTPException(status_code=403, detail="Bạn không quản lý lớp học phần mới này")
        lab.class_id = lab_data.class_id

    if lab_data.disable_vm_copy is not None:
        lab.disable_vm_copy = bool(lab_data.disable_vm_copy)
    if lab_data.disable_vm_paste is not None:
        lab.disable_vm_paste = bool(lab_data.disable_vm_paste)
    if lab_data.is_exam_mode is not None:
        lab.is_exam_mode = bool(lab_data.is_exam_mode)

    db.commit()
    db.refresh(lab)

    # Rebuild/remount only an ISO whose machine configuration actually changed.
    for definition_id in iso_changed:
        configuration = definitions[definition_id]
        if configuration.vm_drive_mode == "custom" and configuration.vm_drive_files:
            try:
                IsoToolService.build_lab_iso(
                    lab.id, configuration.id, configuration.vm_drive_files,
                    db=db, username=current_user.username, allow_all_private=current_user.role == "admin",
                )
                iso_name = IsoToolService.get_lab_iso_basename(lab.id, configuration.id)
                IsoToolService.sync_to_running_vms(lab_id=lab.id, lab_vm_id=configuration.id, iso_name=iso_name)
            except Exception as e:
                logger.error(f"[LABS] Failed to rebuild custom lab ISO for Lab {lab.id}, "
                             f"VM configuration {configuration.id}: {e}")

    return lab

@router.delete("/{lab_id}", status_code=status.HTTP_200_OK)
def delete_lab(
    lab_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer)
):
    """API Xóa bài lab (Giảng viên/Admin) - Tự động xóa file vật lý đính kèm và máy ảo sinh viên trên Proxmox"""
    import os
    from app.models import Submission
    from app.services.vm_service import delete_lab_groups

    lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")
        
    if current_user.role == "lecturer":
        class_exists = db.query(Class).filter(Class.id == lab.class_id).first()
        if not class_exists or current_user not in class_exists.users:
            raise HTTPException(status_code=403, detail="Bạn không quản lý lớp chứa bài lab này")

    # Native cleanup must finish before deleting the lab/configuration records.
    try:
        delete_lab_groups(lab_id)
    except Exception as exc:
        logger.exception("delete_lab failed | ReqID: %s", current_request_id())
        raise HTTPException(status_code=502, detail="Không thể xóa máy ảo của bài lab. Vui lòng thử lại.") from exc

    # 1. Xóa an toàn các file vật lý đính kèm của bài lab này và các bài nộp thuộc lab này
    # CHỈ xóa file trên ổ đĩa nếu không còn bất kỳ bài lab hoặc bài nộp nào khác tham chiếu đến file đó (ví dụ trường hợp bài lab được clone)
    lab_attachments = lab.attachment_files or []
    for att in lab_attachments:
        try:
            filepath = FileService.resolve_upload_path(att.get("filepath"))
        except HTTPException:
            logger.warning("[DELETE_LAB] Skipped attachment outside uploads")
            continue
        if os.path.isfile(filepath):
            try:
                # Kiểm tra xem có bài lab nào khác (chưa xóa) đang dùng chung file này không
                other_labs_using = db.query(Lab).filter(Lab.id != lab_id).all()
                is_shared_lab = any(
                    any(other_att.get("filepath") == filepath for other_att in (l.attachment_files or []))
                    for l in other_labs_using
                )
                if not is_shared_lab:
                    os.remove(filepath)
            except Exception:
                pass

    submissions = db.query(Submission).filter(Submission.lab_id == lab_id).all()
    for sub in submissions:
        attachments = sub.file_attachments or []
        for att in attachments:
            try:
                filepath = FileService.resolve_upload_path(att.get("filepath"))
            except HTTPException:
                logger.warning("[DELETE_LAB] Skipped submission file outside uploads")
                continue
            if os.path.isfile(filepath):
                try:
                    # Kiểm tra xem có bài nộp nào khác đang tham chiếu cùng file không
                    other_sub_using = db.query(Submission).filter(Submission.id != sub.id).all()
                    is_shared_sub = any(
                        any(o_att.get("filepath") == filepath for o_att in (s.file_attachments or []))
                        for s in other_sub_using
                    )
                    if not is_shared_sub:
                        os.remove(filepath)
                except Exception:
                    pass

    # Xóa toàn bộ thư mục bài nộp và workspace của sinh viên cho lab này
    try:
        lab_sub_dir = os.path.join(settings.UPLOAD_DIR, "submissions", f"lab_{lab_id}")
        if os.path.exists(lab_sub_dir):
            shutil.rmtree(FileService.resolve_upload_path(lab_sub_dir), ignore_errors=True)
    except Exception as e:
        logger.warning(f"Error removing submissions folder for lab {lab_id}: {e}")

    try:
        lab_ws_dir = os.path.join(settings.UPLOAD_DIR, "exam_workspaces", f"lab_{lab_id}")
        if os.path.exists(lab_ws_dir):
            shutil.rmtree(FileService.resolve_upload_path(lab_ws_dir), ignore_errors=True)
    except Exception as e:
        logger.warning(f"Error removing exam workspace folder for lab {lab_id}: {e}")

    # Clean each machine's ISO using the old best-effort artifact cleanup behavior.
    for configuration in lab.vms:
        try:
            from app.services.iso_tool_service import IsoToolService
            IsoToolService.build_lab_iso(lab_id, configuration.id, [])
        except Exception:
            pass
    # These definitions are already loaded through lab.vms; delete via the ORM
    # so parent deletion does not try to null references to bulk-deleted rows.
    for configuration in list(lab.vms):
        db.delete(configuration)

    db.delete(lab)
    db.commit()
    return {"message": "Xóa bài lab và thu dọn máy ảo, tệp đính kèm thành công"}

@router.post("/{lab_id}/clone", response_model=LabOut, status_code=status.HTTP_201_CREATED)
def clone_lab(
    lab_id: int,
    clone_data: LabClone,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer)
):
    """API Nhân bản bài lab sang lớp khác (Giảng viên/Admin)"""
    source_lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if not source_lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab gốc")

    # Kiểm tra quyền với lớp nguồn (nếu là giảng viên)
    if current_user.role == "lecturer":
        source_class = db.query(Class).filter(Class.id == source_lab.class_id).first()
        if not source_class or current_user not in source_class.users:
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản lý bài lab nguồn này")

    # Kiểm tra lớp đích
    target_class = db.query(Class).filter(Class.id == clone_data.target_class_id).first()
    if not target_class:
        raise HTTPException(status_code=404, detail="Không tìm thấy lớp học phần đích")

    if current_user.role == "lecturer" and current_user not in target_class.users:
        raise HTTPException(status_code=403, detail="Bạn không có quyền giao bài cho lớp học phần đích này")

    for configuration in source_lab.vms:
        _validate_lab_iso_selection(configuration, current_user, db)

    # Sao chép độc lập các tệp đính kèm sang bản ghi và file vật lý mới để tránh việc xóa một bài lab làm mất file của bài lab kia
    cloned_attachments = []
    if source_lab.attachment_files:
        for att in source_lab.attachment_files:
            src_path = FileService.resolve_upload_path(att.get("filepath"))
            if os.path.isfile(src_path):
                ext = os.path.splitext(src_path)[1]
                if not re.fullmatch(r"\.[A-Za-z0-9]+", ext):
                    ext = ""
                new_safe_filename = f"{uuid.uuid4().hex}{ext}"
                new_filepath = FileService.resolve_upload_path(os.path.join(settings.UPLOAD_DIR, new_safe_filename))
                try:
                    shutil.copy2(src_path, new_filepath)
                    cloned_att = dict(att)
                    cloned_att["filename"] = new_safe_filename
                    cloned_att["filepath"] = new_filepath
                    cloned_attachments.append(cloned_att)
                except Exception as copy_err:
                    logger.warning(f"[CLONE_LAB] Failed to duplicate attachment {src_path}: {copy_err}")
                    cloned_attachments.append(dict(att))
            else:
                cloned_attachments.append(dict(att))

    # Xác định title và deadline cho bản sao
    title = clone_data.new_title if clone_data.new_title else source_lab.title
    deadline = clone_data.new_deadline if clone_data.new_deadline else source_lab.deadline

    # Tạo bản sao bài lab với dữ liệu cấu hình giống bài lab gốc
    cloned_lab = Lab(
        title=title,
        description=source_lab.description,
        grade_tag=clone_data.grade_tag if clone_data.grade_tag is not None else source_lab.grade_tag,
        form_fields=source_lab.form_fields,
        attachment_files=cloned_attachments,
        deadline=deadline,
        late_policy=source_lab.late_policy,
        individual_extensions={}, # Làm mới danh sách gia hạn cá nhân
        class_id=clone_data.target_class_id,
        created_by_id=current_user.id,
        is_active=source_lab.is_active,
        enable_vm=source_lab.enable_vm,
        disable_vm_copy=getattr(source_lab, 'disable_vm_copy', False),
        disable_vm_paste=getattr(source_lab, 'disable_vm_paste', False),
        is_exam_mode=getattr(source_lab, 'is_exam_mode', False),
    )
    cloned_lab.vms = [LabVM(**{key: getattr(configuration, key) for key in (
        "template_vmid", "is_linked_clone", "vm_protocol", "vm_port", "vm_username", "vm_password",
        "vm_drive_mode", "vm_drive_files", "cpu_cores", "ram_mb", "is_exam_submission_vm")}) for configuration in source_lab.vms]
    _validate_exam_submission_vms(cloned_lab.vms, bool(cloned_lab.is_exam_mode))
    db.add(cloned_lab)
    db.commit()
    db.refresh(cloned_lab)

    for configuration in cloned_lab.vms:
        if configuration.vm_drive_mode == "custom" and configuration.vm_drive_files:
            try:
                IsoToolService.build_lab_iso(
                    cloned_lab.id, configuration.id, configuration.vm_drive_files,
                    db=db, username=current_user.username, allow_all_private=current_user.role == "admin",
                )
                logger.info(f"[LABS] Custom ISO built for Cloned Lab {cloned_lab.id}, configuration {configuration.id}")
            except Exception as e:
                logger.error(f"[LABS] Failed to build custom lab ISO for Cloned Lab {cloned_lab.id}: {e}")

    log = AuditLog(
        user_id=current_user.id,
        action="clone_lab",
        target=f"Cloned lab '{source_lab.title}' (ID {source_lab.id}) to class '{target_class.name}' (ID {target_class.id}) as '{cloned_lab.title}' (ID {cloned_lab.id})",
        ip_address=get_client_ip(request)
    )
    db.add(log)
    db.commit()
    return cloned_lab

@router.post("/{lab_id}/extensions", response_model=LabOut)
def update_individual_extensions(
    lab_id: int,
    extensions: Dict[str, str], # {"sv_username": "2026-05-30T23:59:59"}
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer)
):
    """API Cấu hình gia hạn riêng cho cá nhân sinh viên (Giảng viên/Admin)"""
    lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")
        
    if current_user.role == "lecturer":
        class_exists = db.query(Class).filter(Class.id == lab.class_id).first()
        if not class_exists or current_user not in class_exists.users:
            raise HTTPException(status_code=403, detail="Bạn không quản lý lớp chứa bài lab này")
            
    # Cập nhật gia hạn cá nhân
    current_extensions = dict(lab.individual_extensions or {})
    for student_username, deadline_str in extensions.items():
        # Kiểm tra sinh viên có tồn tại hay không
        student = db.query(User).filter(User.username == student_username, User.role == "student").first()
        if not student:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy sinh viên có tên đăng nhập '{student_username}'")
            
        current_extensions[student_username] = deadline_str
        
    lab.individual_extensions = current_extensions
    db.commit()
    db.refresh(lab)
    
    # Audit log
    log = AuditLog(
        user_id=current_user.id,
        action="grant_extension",
        target=f"Granted deadline extension on Lab ID {lab.id} to: {', '.join(extensions.keys())}",
        ip_address=get_client_ip(request)
    )
    db.add(log)
    db.commit()
    
    return lab

# --- EXTENSION REQUEST ENDPOINTS ---

@router.post("/{lab_id}/extension-request", response_model=Dict[str, Any])
def create_extension_request(
    lab_id: int,
    payload: ExtensionRequestCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student)
):
    """API Sinh viên gửi yêu cầu mở hạn nộp bài khi đã hết hạn"""
    lab = db.query(Lab).filter(Lab.id == lab_id, Lab.is_active == True).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")

    # Kiểm tra bài lab có thuộc lớp học của sinh viên hay không
    student_class_ids = [c.id for c in current_user.classes]
    if lab.class_id not in student_class_ids:
        raise HTTPException(status_code=403, detail="Bạn không thuộc lớp học có bài lab này")

    # Kiểm tra xem có yêu cầu đang pending hay không
    existing_pending = db.query(ExtensionRequest).filter(
        ExtensionRequest.lab_id == lab_id,
        ExtensionRequest.student_id == current_user.id,
        ExtensionRequest.status == "pending"
    ).first()
    if existing_pending:
        existing_pending.reason = payload.reason
        existing_pending.created_at = datetime.now()
        db.commit()
        return {"success": True, "message": "Đã cập nhật yêu cầu gia hạn nộp bài chờ giảng viên phê duyệt"}

    ext_req = ExtensionRequest(
        lab_id=lab_id,
        student_id=current_user.id,
        reason=payload.reason,
        status="pending"
    )
    db.add(ext_req)
    db.commit()
    db.refresh(ext_req)

    log = AuditLog(
        user_id=current_user.id,
        action="extension_request_create",
        target=f"Student {current_user.username} requested deadline extension for Lab ID {lab.id}",
        ip_address=get_client_ip(request)
    )
    db.add(log)
    db.commit()

    return {"success": True, "message": "Đã gửi yêu cầu gia hạn nộp bài thành công tới giảng viên"}

@router.get("/{lab_id}/extension-requests", response_model=List[ExtensionRequestOut])
def get_lab_extension_requests(
    lab_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_user)
):
    """API Lấy danh sách yêu cầu gia hạn (Giảng viên/Admin: toàn bộ của lab; Sinh viên: của chính mình)"""
    lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")

    if current_user.role == "student":
        return db.query(ExtensionRequest).options(joinedload(ExtensionRequest.student)).filter(
            ExtensionRequest.lab_id == lab_id,
            ExtensionRequest.student_id == current_user.id
        ).order_by(ExtensionRequest.created_at.desc()).all()

    if current_user.role == "lecturer":
        class_exists = db.query(Class).filter(Class.id == lab.class_id).first()
        if not class_exists or current_user not in class_exists.users:
            raise HTTPException(status_code=403, detail="Bạn không quản lý lớp chứa bài lab này")

    return db.query(ExtensionRequest).options(joinedload(ExtensionRequest.student)).filter(
        ExtensionRequest.lab_id == lab_id
    ).order_by(ExtensionRequest.created_at.desc()).all()

def _validate_granted_deadline(lab: Lab, granted_deadline: Optional[datetime]) -> datetime:
    """Hạn gia hạn, kể cả mặc định, phải ở tương lai và sau hạn gốc."""
    from datetime import timezone
    local_zone = timezone(timedelta(hours=7))
    base_deadline = lab.deadline
    if base_deadline.tzinfo is not None:
        base_deadline = base_deadline.astimezone(local_zone).replace(tzinfo=None)
    now = datetime.now()
    if granted_deadline is None:
        granted_deadline = max(now, base_deadline) + timedelta(days=1)
    elif granted_deadline.tzinfo is not None:
        granted_deadline = granted_deadline.astimezone(local_zone).replace(tzinfo=None)
    if granted_deadline <= now:
        raise HTTPException(status_code=400, detail="Hạn gia hạn phải là một thời điểm trong tương lai")
    if granted_deadline <= base_deadline:
        raise HTTPException(status_code=400, detail="Hạn gia hạn phải sau hạn nộp gốc của bài lab")
    return granted_deadline

@router.post("/extension-requests/{request_id}/respond", response_model=Dict[str, Any])
def respond_extension_request(
    request_id: int,
    payload: ExtensionRequestRespond,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer)
):
    """API Giảng viên/Admin phê duyệt hoặc từ chối yêu cầu gia hạn của sinh viên"""
    ext_req = db.query(ExtensionRequest).filter(ExtensionRequest.id == request_id).first()
    if not ext_req:
        raise HTTPException(status_code=404, detail="Không tìm thấy yêu cầu gia hạn")

    lab = db.query(Lab).filter(Lab.id == ext_req.lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")

    if current_user.role == "lecturer":
        class_exists = db.query(Class).filter(Class.id == lab.class_id).first()
        if not class_exists or current_user not in class_exists.users:
            raise HTTPException(status_code=403, detail="Bạn không quản lý lớp học chứa bài lab này")

    student = db.query(User).filter(User.id == ext_req.student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Không tìm thấy sinh viên của yêu cầu này")

    # Chỉ xử lý yêu cầu đang chờ duyệt; yêu cầu đã duyệt/từ chối không được xử lý lại
    if ext_req.status != "pending":
        raise HTTPException(status_code=400, detail="Yêu cầu gia hạn này đã được xử lý trước đó")

    granted_deadline = None
    if payload.status == "approved":
        granted_deadline = _validate_granted_deadline(lab, payload.granted_deadline)

    ext_req.status = payload.status
    ext_req.response_note = payload.response_note
    ext_req.responded_at = datetime.now()

    if payload.status == "approved":
        new_deadline = granted_deadline

        ext_req.granted_deadline = new_deadline
        
        # Cập nhật thẳng vào individual_extensions của Lab (lưu chuỗi ISO offset-naive)
        current_exts = dict(lab.individual_extensions or {})
        current_exts[student.username] = new_deadline.isoformat()
        lab.individual_extensions = current_exts
    else:
        ext_req.granted_deadline = None

    db.commit()
    db.refresh(ext_req)

    log = AuditLog(
        user_id=current_user.id,
        action=f"extension_request_{payload.status}",
        target=f"Responded {payload.status} to extension request #{ext_req.id} for {student.username} on Lab {lab.id}",
        ip_address=get_client_ip(request)
    )
    db.add(log)
    db.commit()

    return {
        "success": True, 
        "status": ext_req.status,
        "message": f"Successfully {'approved' if ext_req.status == 'approved' else 'rejected'} deadline extension request for {student.username}."
    }

@router.post("/{lab_id}/extension-requests/batch-respond", response_model=Dict[str, Any])
def batch_respond_extension_requests(
    lab_id: int,
    payload: ExtensionRequestBatchRespond,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer)
):
    """API Giảng viên/Admin phê duyệt hoặc từ chối hàng loạt yêu cầu gia hạn của bài lab"""
    lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Lab assignment not found")

    if current_user.role == "lecturer":
        class_exists = db.query(Class).filter(Class.id == lab.class_id).first()
        if not class_exists or current_user not in class_exists.users:
            raise HTTPException(status_code=403, detail="You do not manage the class containing this lab assignment")

    validated_deadline = None
    if payload.status == "approved":
        validated_deadline = _validate_granted_deadline(lab, payload.granted_deadline)

    # Tìm các requests cần xử lý
    query = db.query(ExtensionRequest).options(joinedload(ExtensionRequest.student)).filter(
        ExtensionRequest.lab_id == lab_id,
        ExtensionRequest.status == "pending"
    )
    if payload.request_ids:
        query = query.filter(ExtensionRequest.id.in_(payload.request_ids))
    
    requests_to_process = query.all()
    if not requests_to_process:
        return {
            "success": True,
            "processed_count": 0,
            "message": "No pending extension requests found to process."
        }

    now = datetime.now()
    new_deadline = validated_deadline
    current_exts = dict(lab.individual_extensions or {})
    processed_usernames = []

    for req_item in requests_to_process:
        req_item.status = payload.status
        req_item.response_note = payload.response_note
        req_item.responded_at = now

        if payload.status == "approved":
            req_item.granted_deadline = new_deadline
            if req_item.student and req_item.student.username:
                current_exts[req_item.student.username] = new_deadline.isoformat()
                processed_usernames.append(req_item.student.username)
        else:
            req_item.granted_deadline = None
            if req_item.student and req_item.student.username:
                processed_usernames.append(req_item.student.username)

    if payload.status == "approved":
        lab.individual_extensions = current_exts

    db.commit()

    log = AuditLog(
        user_id=current_user.id,
        action=f"extension_request_batch_{payload.status}",
        target=f"Batch {payload.status} {len(requests_to_process)} extension requests for Lab {lab.id} (Students: {', '.join(processed_usernames[:10])})",
        ip_address=get_client_ip(request)
    )
    db.add(log)
    db.commit()

    return {
        "success": True,
        "processed_count": len(requests_to_process),
        "status": payload.status,
        "message": f"Successfully {'approved' if payload.status == 'approved' else 'rejected'} {len(requests_to_process)} extension requests."
    }

# --- PROXMOX & GUACAMOLE VM ENDPOINTS ---

@router.get("/templates/proxmox", response_model=List[Dict[str, Any]])
def get_proxmox_templates(
    current_user: User = Depends(require_lecturer)
):
    """API Lấy danh sách VM Templates từ Proxmox VE (Giảng viên/Admin)"""
    from app.services.vm_service import get_available_templates
    return get_available_templates()

@router.get("/vm-tools/available-files", response_model=List[Dict[str, Any]])
def get_available_vm_tool_files(
    current_user: User = Depends(require_lecturer)
):
    """Liệt kê nguồn công cụ ISO trong phạm vi người gọi được phép sử dụng."""
    try:
        return IsoToolService.list_available_files_for(
            current_user.username, allow_all_private=current_user.role == "admin",
        )
    except Exception:
        logger.exception("get_available_vm_tool_files failed | ReqID: %s", current_request_id())
        raise HTTPException(status_code=500, detail="Không thể lấy danh sách tệp công cụ.")

@router.post("/{lab_id}/vm-lease")
def acquire_vm_lease(
    lab_id: int,
    current_session: UserSession = Depends(get_current_session),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_user)
):
    """Cấp quyền sử dụng VM cho phiên đăng nhập hiện tại."""
    from app.services.session_service import acquire_lease
    return acquire_lease(db, current_user, current_session.id, lab_id)


@router.post("/{lab_id}/vm-heartbeat")
def vm_heartbeat(
    lab_id: int,
    payload: VMLeasePayload,
    current_session: UserSession = Depends(get_current_session),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_user)
):
    """Gia hạn quyền VM thêm 90 giây khi nhận heartbeat hợp lệ."""
    from app.services.session_service import heartbeat
    return heartbeat(db, current_user, current_session.id, lab_id, payload.generation)


@router.post("/{lab_id}/vm-lease/release")
def release_vm_lease(
    lab_id: int,
    payload: VMLeasePayload,
    current_session: UserSession = Depends(get_current_session),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_user)
):
    """Giải phóng quyền VM, dùng khi khởi tạo workspace thất bại."""
    from app.services.session_service import release_lease, require_lease
    require_lease(db, current_user, current_session.id, lab_id, payload.generation)
    release_lease(db, current_user.id, current_session.id, payload.generation)
    return {"released": True}


def require_vm_access(
    lab_id: int,
    current_session: UserSession = Depends(get_current_session),
    x_vm_lease: str = Header(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_user)
) -> UserSession:
    from app.services.session_service import require_lease
    return require_lease(db, current_user, current_session.id, lab_id, x_vm_lease)


@router.post("/{lab_id}/vm-session")
def get_or_create_vm_session(
    lab_id: int,
    current_session: UserSession = Depends(require_vm_access),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_user)
):
    """API Sinh máy ảo cho sinh viên và trả về URL nhúng Apache Guacamole (HMAC)"""
    lease_generation = current_session.vm_generation
    from app.services.vm_service import VMProvisionError, provision_student_vm, generate_guacamole_auth_json_urls
    lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")

    if current_user.role == "student":
        belongs = db.query(Class).filter(
            Class.id == lab.class_id,
            Class.users.any(id=current_user.id),
        ).first()
        if not belongs:
            raise HTTPException(status_code=403, detail="Bạn không thuộc lớp học phần chứa bài lab này")
        if belongs.is_blocked:
            raise HTTPException(status_code=403, detail="Lớp học phần chứa bài lab này đang bị chặn")

    if not lab.enable_vm:
        raise HTTPException(status_code=400, detail="Bài lab này không yêu cầu máy ảo thực hành")
    definitions = sorted(lab.vms, key=lambda item: item.id)
    if not definitions:
        raise HTTPException(status_code=400, detail="Lab chưa cấu hình máy ảo")
    vm_configs = []
    for configuration in definitions:
        if configuration.vm_protocol in {"rdp", "ssh"} and not configuration.vm_username:
            raise HTTPException(status_code=400, detail="Lab chưa cấu hình tên đăng nhập VM")
        if not configuration.vm_password:
            raise HTTPException(status_code=400, detail="Lab chưa cấu hình mật khẩu VM")
        iso_filename = None
        if configuration.vm_drive_mode == "custom" and configuration.vm_drive_files:
            from app.services.iso_tool_service import IsoToolService
            iso_filename = IsoToolService.get_lab_iso_basename(lab.id, configuration.id)
        vm_configs.append(dict(
            lab_vm_id=configuration.id, template_vmid=configuration.template_vmid,
            protocol=configuration.vm_protocol, port=configuration.vm_port,
            is_linked_clone=configuration.is_linked_clone, iso_filename=iso_filename,
            cpu_cores=configuration.cpu_cores, ram_mb=configuration.ram_mb,
            is_exam_submission_vm=configuration.is_exam_submission_vm))
    try:
        provisioned = provision_student_vm(
            student_username=current_user.username, lab_id=lab.id,
            vm_configs=vm_configs, is_exam_mode=getattr(lab, "is_exam_mode", False))
    except VMProvisionError as exc:
        from app.services.session_service import release_lease
        release_lease(db, current_user.id, current_session.id, lease_generation)
        logger.exception("get_or_create_vm_session failed | ReqID: %s", current_request_id())
        raise HTTPException(status_code=502, detail="Không thể khởi tạo phiên máy ảo. Vui lòng thử lại.") from exc
    sessions = []
    for configuration, config, (ip_address, vmid) in zip(definitions, vm_configs, provisioned):
        print(f"[VM-SESSION] user={current_user.username} lab={lab_id} vmid={vmid} ip={ip_address} "
              f"iso={config['iso_filename'] or 'default'}", flush=True)
        sessions.append({
            "lab_vm_id": configuration.id, "vmid": vmid, "ip_address": ip_address,
            "template_vmid": configuration.template_vmid,
            "protocol": configuration.vm_protocol, "port": configuration.vm_port})
    urls = generate_guacamole_auth_json_urls(
        student_username=current_user.username,
        vms=[dict(session, username=configuration.vm_username, password=configuration.vm_password)
             for configuration, session in zip(definitions, sessions)],
        disable_vm_copy=getattr(lab, "disable_vm_copy", False),
        disable_vm_paste=getattr(lab, "disable_vm_paste", False),
        is_exam_mode=getattr(lab, "is_exam_mode", False))
    from app.services.session_service import bind_guacamole, release_lease
    try:
        auth, public_urls = bind_guacamole(db, current_user, current_session.id, lab_id, lease_generation, urls)
    except Exception:
        db.rollback()
        release_lease(db, current_user.id, current_session.id, lease_generation)
        raise
    for session in sessions:
        session["guacamole_url"] = public_urls[session["lab_vm_id"]]
        session["guacamole_auth"] = auth
    result = {"status": "ready", "vms": sessions}
    return result

def _require_student_lab_membership(db: Session, lab: Lab, current_user: User) -> None:
    if current_user.role != "student":
        return

    belongs = db.query(Class).filter(
        Class.id == lab.class_id,
        Class.users.any(id=current_user.id),
    ).first()
    if belongs is None:
        raise HTTPException(
            status_code=403,
            detail="Bạn không thuộc lớp học phần chứa bài lab này",
        )


@router.post("/{lab_id}/vm-rollback")
def rollback_vm_session(
    lab_id: int,
    current_session: UserSession = Depends(require_vm_access),
    lab_vm_id: int = Query(..., gt=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_user)
):
    """API Khôi phục máy ảo về trạng thái sạch ban đầu cho sinh viên"""
    lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")
    _require_student_lab_membership(db, lab, current_user)

    configuration = next((item for item in lab.vms if item.id == lab_vm_id), None)
    if configuration is None:
        raise HTTPException(status_code=404, detail="Cấu hình máy không thuộc bài lab")

    from app.services.vm_service import VMProvisionError, WorkspaceArchiveMismatch, rollback_student_vm
    try:
        success = rollback_student_vm(
            student_username=current_user.username,
            lab_id=lab.id,
            lab_vm_id=lab_vm_id,
            is_exam_mode=bool(lab.is_exam_mode and configuration.is_exam_submission_vm),
        )
    except WorkspaceArchiveMismatch as exc:
        logger.exception("rollback_vm_session failed | ReqID: %s", current_request_id())
        raise HTTPException(status_code=409, detail="Dữ liệu Workspace không khớp cấu hình máy ảo. Vui lòng thử lại.") from exc
    except VMProvisionError as exc:
        logger.exception("rollback_vm_session failed | ReqID: %s", current_request_id())
        raise HTTPException(status_code=502, detail="Không thể khôi phục máy ảo. Vui lòng thử lại.") from exc
    return {"message": "Đã gửi yêu cầu khôi phục máy ảo về bản sạch thành công", "success": success}

@router.post("/{lab_id}/vm-screenshot")
def take_vm_screenshot(
    lab_id: int,
    current_session: UserSession = Depends(require_vm_access),
    lab_vm_id: int = Query(..., gt=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_user)
):
    """
    API Chụp ảnh màn hình máy ảo và lưu trực tiếp vào Desktop bên trong máy ảo.
    - Không tải file ra ngoài máy thật.
    - Nếu lab cấu hình disable_vm_copy (chặn copy), ảnh được bảo toàn lưu trữ an toàn trong VM.
    """
    lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")
    _require_student_lab_membership(db, lab, current_user)

    if not lab.enable_vm:
        raise HTTPException(status_code=400, detail="Bài lab này không kích hoạt máy ảo")

    configuration = next((item for item in lab.vms if item.id == lab_vm_id), None)
    if configuration is None:
        raise HTTPException(status_code=404, detail="Cấu hình máy không thuộc bài lab")

    from app.services.vm_service import get_pve_client, _find_student_vm, save_vm_screenshot_to_desktop
    proxmox = get_pve_client()
    if not proxmox:
        raise HTTPException(status_code=503, detail="Không thể kết nối máy chủ Proxmox VE")

    try:
        resources = proxmox.cluster.resources.get(type="vm")
    except Exception as exc:
        logger.exception("take_vm_screenshot failed | ReqID: %s", current_request_id())
        raise HTTPException(status_code=502, detail="Không thể chụp ảnh màn hình máy ảo. Vui lòng thử lại.")

    existing_vm = _find_student_vm(resources, current_user.username, lab.id, lab_vm_id)
    if not existing_vm or existing_vm.get("status") != "running":
        raise HTTPException(status_code=400, detail="Máy ảo của bạn chưa được khởi động hoặc đang tắt")

    vmid = int(existing_vm["vmid"])
    is_windows = (configuration.vm_protocol == "rdp")

    try:
        result = save_vm_screenshot_to_desktop(vmid=vmid, is_windows=is_windows)
        return result
    except Exception as exc:
        logger.exception("take_vm_screenshot failed | ReqID: %s", current_request_id())
        raise HTTPException(status_code=500, detail="Không thể chụp ảnh màn hình máy ảo. Vui lòng thử lại.")

@router.post("/{lab_id}/vm-exam-submit")
def submit_exam_from_vm(
    lab_id: int,
    current_session: UserSession = Depends(require_vm_access),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student)
):
    """
    API Nộp bài kiểm tra trực tiếp từ Workspace bên trong VM:
    1. Kiểm tra VM của sinh viên đang chạy trên Proxmox.
    2. Thu gom toàn bộ tài liệu/báo cáo từ C:\\Users\\<Student>\\Desktop\\Exam_Workspace.
    3. Đóng gói thành file zip lưu vào storage hệ thống MalSec.
    4. Tạo hoặc cập nhật bản ghi Submission (status = 'submitted', submitted_at = now).
    """
    lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")
    _require_student_lab_membership(db, lab, current_user)

    if not lab.enable_vm:
        raise HTTPException(status_code=400, detail="This lab does not have a virtual machine enabled")

    if not lab.is_exam_mode:
        raise HTTPException(status_code=400, detail="Bài lab chưa bật Exam Mode")
    submission_vms = [item for item in lab.vms if item.is_exam_submission_vm]
    if len(submission_vms) != 1:
        raise HTTPException(status_code=400, detail="Bài lab cần chọn đúng một máy nộp bài")
    lab_vm_id = submission_vms[0].id

    from app.services.vm_service import get_pve_client, _find_student_vm, backup_vm_workspace
    from app.models import Submission
    from app.routers.submissions import _get_student_lab_deadline

    submission = db.query(Submission).filter(
        Submission.lab_id == lab.id, Submission.student_id == current_user.id
    ).first()
    if submission and submission.status == "graded":
        raise HTTPException(status_code=400, detail="Bài làm đã được chấm điểm, chưa được phép nộp lại")
    if datetime.now() > _get_student_lab_deadline(lab, current_user.username):
        raise HTTPException(status_code=400, detail="Bài lab/bài thi đã hết hạn nộp")

    proxmox = get_pve_client()
    if not proxmox:
        raise HTTPException(status_code=503, detail="Cannot connect to Proxmox VE hypervisor")
    try:
        resources = proxmox.cluster.resources.get(type="vm")
    except Exception:
        logger.exception("[EXAM_SUBMIT] Failed checking Proxmox virtual machines")
        raise HTTPException(status_code=502, detail="Không thể kiểm tra máy ảo phục vụ nộp bài")
    existing_vm = _find_student_vm(resources, current_user.username, lab.id, lab_vm_id)
    if not existing_vm or existing_vm.get("status") != "running":
        raise HTTPException(status_code=400, detail="Your virtual machine is not running or is powered off. Please launch your VM before submitting.")
    try:
        backup_file = backup_vm_workspace(int(existing_vm["vmid"]), current_user.username, lab.id)
    except Exception:
        logger.exception("[EXAM_SUBMIT] Failed collecting Workspace")
        raise HTTPException(status_code=502, detail="Không thể thu thập Workspace để nộp bài")
    if not backup_file or not os.path.isfile(backup_file):
        raise HTTPException(status_code=400, detail="Exam_Workspace trống. Vui lòng lưu báo cáo và tài liệu trước khi nộp bài.")
    backup_file = FileService.resolve_upload_path(backup_file)

    # Backup có thể kéo dài: đọc lại điều kiện trước khi sửa bài và tạo tệp nộp mới.
    db.refresh(lab)
    submission = db.query(Submission).filter(
        Submission.lab_id == lab.id, Submission.student_id == current_user.id
    ).populate_existing().with_for_update().first()
    if submission and submission.status == "graded":
        raise HTTPException(status_code=400, detail="Bài làm đã được chấm điểm, chưa được phép nộp lại")
    if not lab.is_active or datetime.now() > _get_student_lab_deadline(lab, current_user.username):
        raise HTTPException(status_code=400, detail="Bài lab/bài thi đã đóng hoặc hết hạn nộp")

    sub_dir = FileService.resolve_upload_path(os.path.join(settings.UPLOAD_DIR, "submissions", f"lab_{lab.id}"))
    os.makedirs(sub_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    safe_username = re.sub(r'[^A-Za-z0-9_-]', '_', current_user.username)
    official_filename = f"Exam_Submission_{safe_username}_{ts}.zip"
    official_filepath = FileService.resolve_upload_path(os.path.join(sub_dir, official_filename))
    created_files = []
    new_attachments = []
    docx_found = None
    try:
        created_files.append(official_filepath)
        shutil.copy2(backup_file, official_filepath)
        try:
            with zipfile.ZipFile(backup_file, 'r') as zf:
                docx_candidates = [f for f in zf.namelist() if f.lower().endswith('.docx') and not f.replace("\\", "/").rsplit("/", 1)[-1].startswith('~$')]
                if docx_candidates:
                    target_docx = docx_candidates[0]
                    docx_name = target_docx.replace("\\", "/").rsplit("/", 1)[-1]
                    extracted_docx_name = f"Report_{safe_username}_{ts}_{docx_name}"
                    extracted_docx_path = FileService.resolve_upload_path(os.path.join(sub_dir, extracted_docx_name))
                    created_files.append(extracted_docx_path)
                    with zf.open(target_docx) as source, open(extracted_docx_path, "wb") as target:
                        shutil.copyfileobj(source, target)
                    docx_found = {
                        "field_id": "exam_report_docx", "original_filename": docx_name,
                        "saved_filename": extracted_docx_name, "filepath": extracted_docx_path,
                        "uploaded_at": datetime.now().isoformat()
                    }
                    new_attachments.append(docx_found)
        except (zipfile.BadZipFile, RuntimeError):
            logger.exception("[EXAM_SUBMIT] Failed extracting DOCX from Workspace")
            raise HTTPException(status_code=400, detail="Không thể đọc báo cáo từ Workspace")

        new_attachments.append({
            "field_id": "exam_workspace", "original_filename": official_filename,
            "saved_filename": official_filename, "filepath": official_filepath,
            "uploaded_at": datetime.now().isoformat()
        })
        db.refresh(lab)
        now = datetime.now()
        if not lab.is_active or now > _get_student_lab_deadline(lab, current_user.username):
            raise HTTPException(status_code=400, detail="Bài lab/bài thi đã đóng hoặc hết hạn nộp")
        report_desc = f"Word Report: {docx_found['original_filename']}" if docx_found else "Submitted directly from VM Exam Workspace"
        if not submission:
            submission = Submission(lab_id=lab.id, student_id=current_user.id, answers={}, file_attachments=[])
            db.add(submission)
        current_attachments = submission.file_attachments or []
        submission.file_attachments = new_attachments + [a for a in current_attachments if a.get("field_id") not in ("exam_report_docx", "exam_workspace")]
        current_answers = dict(submission.answers) if isinstance(submission.answers, dict) else {}
        current_answers["exam_workspace"] = report_desc
        submission.answers = current_answers
        submission.status = "submitted"
        submission.submitted_at = now
        submission.updated_at = now
        db.commit()
    except Exception:
        db.rollback()
        for path in created_files:
            try:
                os.remove(path)
            except OSError:
                logger.warning("[EXAM_SUBMIT] Could not remove rejected submission file", exc_info=True)
        raise
    db.refresh(submission)
    db.add(AuditLog(
        user_id=current_user.id, action="EXAM_SUBMIT",
        target=f"Submitted exam report from VM for lab '{lab.title}' (ID {lab.id})"
    ))
    db.commit()
    return {
        "success": True, "status": submission.status,
        "message": f"Exam report submitted successfully from VM! ({docx_found['original_filename'] if docx_found else official_filename})",
        "filename": docx_found["original_filename"] if docx_found else official_filename,
        "file_attachments": submission.file_attachments, "submission_id": submission.id,
        "submitted_at": now.isoformat()
    }


@router.get("/{lab_id}/vms")
def get_lab_student_vms(
    lab_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer)
):
    """API Lấy danh sách máy ảo sinh viên thuộc bài lab (Giảng viên/Admin)"""
    lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")

    if current_user.role == "lecturer" and current_user not in lab.class_.users:
        raise HTTPException(status_code=403, detail="Bạn không quản lý bài lab này")

    class_students = [u for u in lab.class_.users if u.role == "student"]
    from app.services.vm_service import list_lab_vms
    return list_lab_vms(lab_id, class_students)

@router.post("/{lab_id}/vms/{vmid}/control")
def control_lab_vm(
    lab_id: int,
    vmid: int,
    payload: Dict[str, str], # {"action": "start"|"stop"|"purge"}
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer)
):
    """API Điều khiển / Bật / Tắt / Xóa sạch máy ảo sinh viên (Giảng viên/Admin)"""
    lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài lab")

    if current_user.role == "lecturer" and current_user not in lab.class_.users:
        raise HTTPException(status_code=403, detail="Bạn không quản lý bài lab này")

    action = payload.get("action")
    if not action:
        raise HTTPException(status_code=400, detail="Thiếu thuộc tính action")

    if not (settings.STUDENT_VMID_MIN <= vmid <= settings.STUDENT_VMID_MAX):
        raise HTTPException(
            status_code=400, 
            detail=(
                f"BẢO VỆ AN TOÀN HỆ THỐNG: Hệ thống từ chối thao tác/xóa "
                f"VMID {vmid} do nằm ngoài dải máy ảo sinh viên quy hoạch "
                f"({settings.STUDENT_VMID_MIN} - {settings.STUDENT_VMID_MAX})!"
            )
        )

    from app.services.vm_service import control_lab_student_vm

    result = control_lab_student_vm(
        vmid,
        action,
        lab_id=lab.id,
        lab_vm_ids=[configuration.id for configuration in lab.vms],
        student_usernames=[user.username for user in lab.class_.users if user.role == "student"],
    )
    if not result["success"]:
        raise HTTPException(status_code=result.get("status_code", 500), detail=result["message"])

    # Audit log
    log = AuditLog(
        user_id=current_user.id,
        action=f"vm_{action}",
        target=f"VM {action.upper()} executed on VMID {vmid} (Lab: {lab.title})",
        ip_address=get_client_ip(request)
    )
    db.add(log)
    db.commit()

    return result

@router.post("/{lab_id}/vms/batch-control")
def batch_control_lab_vms(
    lab_id: int,
    payload: Dict[str, str], # {"action": "stop_all" | "purge_all"}
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer)
):
    """Batch VM management: stop all or purge all student VMs for a lab"""
    lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if not lab:
        raise HTTPException(status_code=404, detail="Lab not found")

    if current_user.role == "lecturer" and current_user not in lab.class_.users:
        raise HTTPException(status_code=403, detail="You do not manage this lab")

    action = payload.get("action")
    if action not in ["stop_all", "purge_all"]:
        raise HTTPException(status_code=400, detail="Invalid batch action")

    class_students = [u for u in lab.class_.users if u.role == "student"]
    from app.services.vm_service import list_lab_vms, control_student_vm

    vms = list_lab_vms(lab_id, class_students)
    affected_count = 0

    for vm in vms:
        vmid = vm["vmid"]
        status = vm["status"]
        if action == "stop_all" and status == "running":
            result = control_student_vm(vmid, "stop")
            if not result["success"]:
                logger.error("Batch stop failed | ReqID: %s | %s", current_request_id(), result)
                raise HTTPException(status_code=502, detail="Không thể dừng tất cả máy ảo. Một số thao tác có thể đã hoàn tất.")
            affected_count += 1
        elif action == "purge_all" and status != "not_created":
            result = control_student_vm(vmid, "purge")
            if not result["success"]:
                logger.error("Batch purge failed | ReqID: %s | %s", current_request_id(), result)
                raise HTTPException(status_code=502, detail="Không thể xóa tất cả máy ảo. Một số thao tác có thể đã hoàn tất.")
            affected_count += 1

    action_text = "stop all" if action == "stop_all" else "purge all"
    msg = f"Sent {action_text} command ({affected_count} VMs) for Lab {lab.title}"

    log = AuditLog(
        user_id=current_user.id,
        action=f"vm_batch_{action}",
        target=msg,
        ip_address=get_client_ip(request)
    )
    db.add(log)
    db.commit()

    return {"success": True, "message": msg, "affected_count": affected_count}


@router.post("/upload-attachment")
def upload_lab_attachment(
    file: UploadFile = File(...),
    current_user: User = Depends(require_lecturer)
):
    """API tải tệp tài liệu đính kèm cho bài lab (Giảng viên/Admin)"""
    is_image = file.filename.split('.')[-1].lower() in {'png', 'jpg', 'jpeg'}
    saved_file_info = FileService.save_uploaded_file(
        file, is_image=is_image, subdirectory=f"lab_attachments/user_{current_user.id}")
    
    return {
        "filename": saved_file_info["saved_filename"],
        "original_filename": saved_file_info["original_filename"],
        "filepath": saved_file_info["filepath"],
        "size_bytes": saved_file_info.get("size_bytes", 0),
        "sha256": saved_file_info.get("sha256", "N/A"),
        "uploaded_at": saved_file_info.get("uploaded_at")
    }


@router.get("/vm-tools/my-files", response_model=List[Dict[str, Any]])
def list_my_vm_tool_files(
    scope: str = Query("private", description="'private' for lecturer private drive, 'common' for global drive D:"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer)
):
    """API Liệt kê danh sách các file trong không gian riêng hoặc không gian chung của Giảng viên (kèm thông tin người sở hữu)"""
    from app.services.iso_tool_service import IsoToolService
    try:
        resolved_scope = "common" if scope == "common" else f"lecturer_{current_user.username}"
        files = IsoToolService.list_files(scope=resolved_scope)
        
        # Lấy thông tin owner từ CSDL
        records = db.query(VmToolFile).filter(VmToolFile.scope == resolved_scope).all()
        owner_map = {}
        for rec in records:
            owner_map[rec.filename] = {
                "owner_id": rec.uploaded_by_id,
                "owner_username": rec.uploaded_by.username if rec.uploaded_by else "admin",
                "owner_name": rec.uploaded_by.full_name if rec.uploaded_by else "Administrator",
                "sha256": rec.sha256,
                "approved_sha256": rec.approved_sha256,
                "approved_version": rec.approved_version,
            }

        enriched_files = []
        for f in files:
            fname = f["filename"]
            info = owner_map.get(fname)
            if info:
                f.update(info)
            else:
                # Nếu file có sẵn từ trước hoặc do admin đặt trực tiếp trên host
                f["owner_id"] = None
                f["owner_username"] = "system"
                f["owner_name"] = "System / Admin"
                f["sha256"] = f["approved_sha256"] = f["approved_version"] = None
            
            # Giảng viên chỉ có quyền xóa nếu là Admin hoặc là chính chủ nhân upload file
            can_delete = (current_user.role == "admin") or (resolved_scope != "common") or (f["owner_username"] == current_user.username)
            f["can_delete"] = can_delete
            enriched_files.append(f)

        return enriched_files
    except Exception:
        logger.exception("list_my_vm_tool_files failed | ReqID: %s", current_request_id())
        raise HTTPException(status_code=500, detail="Không thể lấy danh sách tệp công cụ.")


@router.post("/vm-tools/my-files")
def upload_my_vm_tool_file(
    request: Request,
    file: UploadFile = File(...),
    scope: str = Form("private"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer)
):
    """API Upload file vào không gian riêng hoặc không gian chung của Giảng viên"""
    from app.services.iso_tool_service import IsoToolService
    try:
        resolved_scope = IsoToolService._sanitize_scope(
            "common" if scope == "common" else f"lecturer_{current_user.username}"
        )
        filename = IsoToolService.normalize_upload_filename(file.filename)
        IsoToolService.lock_file(db, resolved_scope, filename)
        existing_rec = IsoToolService.get_file_record(db, resolved_scope, filename)
        if resolved_scope == "common" and current_user.role != "admin":
            if existing_rec is not None and existing_rec.uploaded_by_id != current_user.id:
                raise HTTPException(status_code=403, detail="Bạn không có quyền ghi đè tệp này trong kho chung.")
            if existing_rec is None and IsoToolService.file_exists(filename, scope=resolved_scope):
                raise HTTPException(status_code=403, detail="Tệp trong kho chung chưa có chủ sở hữu được xác nhận.")

        result = IsoToolService.upload_file(
            file, scope=resolved_scope, approved_sha256=existing_rec.approved_sha256 if existing_rec else None,
        )

        if existing_rec:
            existing_rec.uploaded_by_id = current_user.id
            existing_rec.size_bytes = result['size_bytes']
            existing_rec.sha256 = result["sha256"]
        else:
            new_rec = VmToolFile(
                filename=result['filename'],
                scope=resolved_scope,
                uploaded_by_id=current_user.id,
                size_bytes=result['size_bytes'],
                sha256=result["sha256"],
            )
            db.add(new_rec)
        
        target_desc = f"Common Drive D: (Global)" if resolved_scope == "common" else f"Private Drive D: [{resolved_scope}]"
        log = AuditLog(
            user_id=current_user.id,
            action="lecturer_vm_tool_upload",
            target=f"Uploaded {result['filename']} ({result['size_bytes']} bytes) to {target_desc}",
            ip_address=get_client_ip(request)
        )
        db.add(log)
        db.commit()
        return result
    except HTTPException:
        raise
    except Exception:
        logger.exception("upload_my_vm_tool_file failed | ReqID: %s", current_request_id())
        raise HTTPException(status_code=500, detail="Không thể tải tệp lên kho công cụ.")


@router.delete("/vm-tools/my-files/{filename}")
def delete_my_vm_tool_file(
    filename: str,
    request: Request,
    scope: str = Query("private"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer)
):
    """API Xóa file khỏi không gian riêng hoặc không gian chung (chỉ chủ sở hữu hoặc admin mới được xóa)"""
    from app.services.iso_tool_service import IsoToolService
    try:
        resolved_scope = IsoToolService._sanitize_scope(
            "common" if scope == "common" else f"lecturer_{current_user.username}"
        )
        filename = IsoToolService.normalize_delete_filename(filename)
        IsoToolService.lock_file(db, resolved_scope, filename)
        rec = IsoToolService.get_file_record(db, resolved_scope, filename)
        
        # Kiểm tra quyền: nếu là không gian chung và user không phải admin
        if resolved_scope == "common" and current_user.role != "admin":
            if not rec or rec.uploaded_by_id != current_user.id:
                raise HTTPException(
                    status_code=403, 
                    detail="Permission denied: You can only delete files that you uploaded in Common Drive D:. Other instructors' or system files can only be deleted by an Administrator."
                )

        if resolved_scope == "common" and rec and rec.approved_sha256:
            IsoToolService.rebuild_iso(db, exclude_filename=filename)
        IsoToolService.delete_file(filename, scope=resolved_scope)
        
        # Xóa record CSDL nếu có
        db.query(VmToolFile).filter(
            VmToolFile.filename == filename,
            VmToolFile.scope == resolved_scope
        ).delete(synchronize_session=False)

        target_desc = f"Common Drive D: (Global)" if resolved_scope == "common" else f"Private Drive D: [{resolved_scope}]"
        log = AuditLog(
            user_id=current_user.id,
            action="lecturer_vm_tool_delete",
            target=f"Deleted {filename} from {target_desc}",
            ip_address=get_client_ip(request)
        )
        db.add(log)
        db.commit()
        return {"success": True, "message": f"Successfully deleted {filename} from {target_desc}"}
    except HTTPException:
        raise
    except Exception:
        logger.exception("delete_my_vm_tool_file failed | ReqID: %s", current_request_id())
        raise HTTPException(status_code=500, detail="Không thể xóa tệp khỏi kho công cụ.")



