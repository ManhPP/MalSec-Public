import hashlib
import os
import subprocess
import json
import re
import shlex
import uuid
from tempfile import NamedTemporaryFile
from typing import List, Dict, Any
from fastapi import UploadFile, HTTPException
from sqlalchemy import text, tuple_
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import MultipleResultsFound
from app.config import settings
from app.logging_config import logger
from app.models import VmToolFile
from app.services.pve_ssh import pve_ssh_host_key_options
from app.services.vm_service import get_pve_client

PVE_SSH_HOST = getattr(settings, "PVE_SSH_HOST", settings.PVE_API_HOST)
PVE_SSH_USER = getattr(settings, "PVE_SSH_USER", "root")
PVE_SSH_KEY = getattr(settings, "PVE_SSH_KEY", "/root/.ssh/id_pve_sync")
PVE_TOOLS_DIR = getattr(settings, "PVE_TOOLS_DIR", "/var/lib/vz/template/iso/tools-content")
PVE_ISO_PATH = getattr(settings, "PVE_ISO_PATH", "/var/lib/vz/template/iso/tools-1001.iso")

class IsoToolService:
    @staticmethod
    def _run_pve_ssh_command(cmd: str) -> str:
        """Thực thi câu lệnh SSH trên Proxmox node pve-node từ backend container"""
        ssh_cmd = [
            "ssh",
            "-i", PVE_SSH_KEY,
            *pve_ssh_host_key_options(),
            "-o", "ConnectTimeout=10",
            f"{PVE_SSH_USER}@{PVE_SSH_HOST}",
            cmd
        ]
        try:
            res = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=90)
            if res.returncode != 0:
                logger.error(f"[ISO_SERVICE] SSH command failed: {cmd} | Stderr: {res.stderr}")
                raise RuntimeError(f"Proxmox command failed: {res.stderr or res.stdout}")
            return res.stdout
        except subprocess.TimeoutExpired:
            logger.error(f"[ISO_SERVICE] SSH command timed out: {cmd}")
            raise RuntimeError("Proxmox command timed out after 90 seconds")
        except Exception as e:
            logger.error(f"[ISO_SERVICE] SSH execution error: {e}")
            raise RuntimeError(f"SSH execution error: {str(e)}")

    @staticmethod
    def _sanitize_scope(scope: str | None) -> str:
        """Kiểm tra và chuẩn hóa phạm vi lưu trữ: 'common' hoặc 'lecturer_<username>'"""
        if not scope or scope == "common":
            return "common"
        # Validate lecturer scope format
        safe = re.sub(r'[^A-Za-z0-9_.-]', '', scope)
        if safe.startswith("lecturer_"):
            return safe
        return "common"

    @staticmethod
    def get_target_dir(scope: str | None = "common") -> str:
        safe_scope = IsoToolService._sanitize_scope(scope)
        if safe_scope == "common":
            return PVE_TOOLS_DIR
        lecturer_name = safe_scope.replace("lecturer_", "", 1)
        return f"{PVE_TOOLS_DIR}/lecturers/{lecturer_name}"

    @staticmethod
    def normalize_upload_filename(filename: str | None) -> str:
        safe_name = re.sub(r'[^A-Za-z0-9_.-]', '_', os.path.basename(filename or ""))
        if not safe_name or safe_name.startswith('.'):
            raise HTTPException(status_code=400, detail="Invalid filename")
        return safe_name

    @staticmethod
    def normalize_delete_filename(filename: str) -> str:
        safe_name = re.sub(r'[^A-Za-z0-9_.-]', '', filename)
        if not safe_name or ".." in safe_name:
            raise HTTPException(status_code=400, detail="Invalid filename")
        return safe_name

    @staticmethod
    def lock_file(db: Session, scope: str, filename: str) -> None:
        """Serialize file mutations until the caller commits or rolls back."""
        safe_scope = IsoToolService._sanitize_scope(scope)
        digest = hashlib.sha256(f"vm_tool_files:{safe_scope}:{filename}".encode("utf-8")).digest()
        lock_key = int.from_bytes(digest[:8], "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(CAST(:key AS BIGINT))"), {"key": lock_key})

    @staticmethod
    def get_file_record(db: Session, scope: str, filename: str) -> VmToolFile | None:
        try:
            return db.query(VmToolFile).filter_by(scope=scope, filename=filename).one_or_none()
        except MultipleResultsFound as exc:
            raise HTTPException(status_code=409, detail="Thông tin phiên bản của tệp không rõ ràng.") from exc

    @staticmethod
    def file_exists(filename: str, scope: str) -> bool:
        """Check the target without changing the remote directory."""
        filename = IsoToolService.normalize_upload_filename(filename)
        path = shlex.quote(f"{IsoToolService.get_target_dir(scope)}/{filename}")
        result = IsoToolService._run_pve_ssh_command(
            f"if [ -e {path} ] || [ -L {path} ]; then printf present; else printf missing; fi"
        ).strip()
        if result not in {"present", "missing"}:
            raise RuntimeError("Unexpected response checking the target tool file")
        return result == "present"

    @staticmethod
    def list_files(scope: str | None = "common") -> List[Dict[str, Any]]:
        """Lấy danh sách các file trong thư mục tools-content (chung hoặc của giảng viên) trên Proxmox"""
        target_dir = IsoToolService.get_target_dir(scope)
        safe_scope = IsoToolService._sanitize_scope(scope)
        cmd = f"mkdir -p '{target_dir}' && ls -la --time-style=full-iso '{target_dir}'"
        raw_output = IsoToolService._run_pve_ssh_command(cmd)
        
        files = []
        for line in raw_output.splitlines():
            line = line.strip()
            if not line or line.startswith("total"):
                continue
            parts = line.split(maxsplit=8)
            if len(parts) >= 9:
                perms, _, owner, group, size_str, date_str, time_str, tz_str, fname = parts
                # Bỏ qua directory và thư mục con lecturers nếu đang ở root
                if fname in (".", "..", "lecturers") or fname.startswith(".vm-tool-") or perms.startswith("d"):
                    continue
                try:
                    size_bytes = int(size_str)
                except ValueError:
                    size_bytes = 0
                
                # Format friendly date
                full_dt = f"{date_str} {time_str[:8]}"
                files.append({
                    "filename": fname,
                    "size_bytes": size_bytes,
                    "updated_at": full_dt,
                    "scope": safe_scope
                })
        return sorted(files, key=lambda x: x["filename"].lower())

    @staticmethod
    def _iso_source_scope(path: str) -> str:
        parts = path.split("/")
        if any(part in {"", ".", ".."} or not re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in parts):
            raise HTTPException(status_code=422, detail="Đường dẫn nguồn ISO không hợp lệ.")
        if parts[-1].startswith(".vm-tool-"):
            raise HTTPException(status_code=422, detail="Đường dẫn nguồn ISO không hợp lệ.")
        if parts[0] != "lecturers":
            return "common"
        if len(parts) < 3:
            raise HTTPException(status_code=422, detail="Đường dẫn nguồn ISO không hợp lệ.")
        return f"lecturer_{parts[1]}"

    @staticmethod
    def list_available_files_for(username: str, *, allow_all_private: bool = False) -> List[Dict[str, Any]]:
        """List common files and only the private files the caller can select."""
        root = shlex.quote(PVE_TOOLS_DIR)
        private_root = shlex.quote(f"{PVE_TOOLS_DIR}/lecturers")
        fmt = "%P\t%s\t%TY-%Tm-%Td %TH:%TM:%TS\n"
        if allow_all_private:
            scan = f"find {root} -maxdepth 3 -type f -printf {shlex.quote(fmt)}"
        else:
            scan = (
                f"find {root} -maxdepth 3 -path {private_root} -prune "
                f"-o -type f -printf {shlex.quote(fmt)}"
            )
            # An account name must identify its own directory without normalization.
            if re.fullmatch(r"[A-Za-z0-9_.-]+", username) and username not in {".", ".."}:
                own_dir = shlex.quote(f"{PVE_TOOLS_DIR}/lecturers/{username}")
                own_fmt = shlex.quote(f"lecturers/{username}/{fmt}")
                scan += (
                    f" && if [ -d {own_dir} ] && [ ! -L {private_root} ]; then "
                    f"find {own_dir} -maxdepth 1 -type f -printf {own_fmt}; fi"
                )
        cmd = f"if [ -d {root} ]; then {scan}; fi"
        raw_output = IsoToolService._run_pve_ssh_command(cmd)
        files = []
        for line in raw_output.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split("\t")
            if len(parts) >= 3:
                rel_path = parts[0]
                size_str = parts[1]
                dt_str = parts[2][:19]
                try:
                    size_bytes = int(size_str)
                except ValueError:
                    size_bytes = 0

                try:
                    scope = IsoToolService._iso_source_scope(rel_path)
                except HTTPException:
                    continue
                if scope not in {"common", f"lecturer_{username}"} and not allow_all_private:
                    continue
                filename = rel_path if scope == "common" else rel_path.split("/", 2)[2]
                
                files.append({
                    "filename": filename,
                    "rel_path": rel_path,
                    "size_bytes": size_bytes,
                    "updated_at": dt_str,
                    "scope": scope
                })
        return sorted(files, key=lambda x: (x["scope"], x["filename"].lower()))

    @staticmethod
    def _checked_iso_paths(
        selected_files: List[str], username: str, *, allow_all_private: bool
    ) -> List[str]:
        paths = list(dict.fromkeys(selected_files))
        basenames = set()
        for path in paths:
            scope = IsoToolService._iso_source_scope(path)
            if scope not in {"common", f"lecturer_{username}"} and not allow_all_private:
                raise HTTPException(status_code=403, detail="Bạn không có quyền dùng tệp riêng của giảng viên khác.")
            basename = path.rsplit("/", 1)[-1]
            if basename in basenames:
                raise HTTPException(status_code=422, detail="Các tệp đã chọn có tên trùng trong ISO.")
            basenames.add(basename)
        return paths

    @staticmethod
    def validate_iso_selection(
        selected_files: List[str], username: str, *, db: Session, allow_all_private: bool = False
    ) -> None:
        paths = IsoToolService._checked_iso_paths(selected_files, username, allow_all_private=allow_all_private)
        if paths:
            IsoToolService._approved_iso_hashes(db, paths)
            available = IsoToolService.list_available_files_for(username, allow_all_private=allow_all_private)
            if not set(paths).issubset({item["rel_path"] for item in available}):
                raise HTTPException(status_code=422, detail="Một hoặc nhiều tệp đã chọn không có trong kho công cụ.")

    @staticmethod
    def _approved_iso_hashes(db: Session, paths: List[str]) -> Dict[str, str]:
        identities = {}
        for path in paths:
            scope = IsoToolService._iso_source_scope(path)
            filename = path if scope == "common" else path.split("/", 2)[2]
            identities[(scope, filename)] = path
        if not identities:
            return {}
        rows = db.query(VmToolFile).filter(tuple_(VmToolFile.scope, VmToolFile.filename).in_(list(identities))).all()
        approved = {}
        for row in rows:
            path = identities[(row.scope, row.filename)]
            if path in approved or not row.approved_version or not re.fullmatch(r"[0-9a-f]{64}", row.approved_sha256 or ""):
                raise HTTPException(status_code=409, detail="Phiên bản nguồn ISO chưa được xác nhận phê duyệt.")
            approved[path] = row.approved_sha256
        if len(approved) != len(paths):
            raise HTTPException(status_code=409, detail="Một hoặc nhiều tệp nguồn ISO chưa được phê duyệt.")
        return approved

    @staticmethod
    def rebuild_iso(db: Session, *, exclude_filename: str | None = None) -> None:
        """Rebuild the shared ISO from approved common files only."""
        IsoToolService.lock_file(db, "common", "")
        rows = db.query(VmToolFile.filename).filter(
            VmToolFile.scope == "common", VmToolFile.approved_sha256.isnot(None),
        ).order_by(VmToolFile.filename).all()
        paths = IsoToolService._checked_iso_paths(
            [row.filename for row in rows if row.filename != exclude_filename], "", allow_all_private=False,
        )
        IsoToolService._build_verified_iso(
            PVE_ISO_PATH, "LAB_TOOLS", IsoToolService._approved_iso_hashes(db, paths),
        )

    @staticmethod
    def read_file_sha256(filename: str, scope: str) -> str:
        safe_scope = IsoToolService._sanitize_scope(scope)
        filename = IsoToolService.normalize_upload_filename(filename)
        relative = filename if safe_scope == "common" else f"lecturers/{safe_scope.removeprefix('lecturer_')}/{filename}"
        IsoToolService._iso_source_scope(relative)
        result = IsoToolService._run_pve_ssh_command(
            f"""set -eu
root=$(realpath -e -- {shlex.quote(PVE_TOOLS_DIR)})
source="$root"/{shlex.quote(relative)}
[ "$(realpath -e -- "$source")" = "$source" ] && [ -f "$source" ] || exit 1
sha256sum -- "$source"
"""
        )
        digest = result.partition(" ")[0]
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise RuntimeError("Unexpected SHA-256 output for a tool file")
        return digest

    @staticmethod
    def upload_file(
        upload_file: UploadFile, scope: str | None = "common", *, approved_sha256: str | None = None,
    ) -> Dict[str, Any]:
        """Tải file từ Admin/Lecturer lên thư mục chung hoặc thư mục riêng của giảng viên trên Proxmox"""
        safe_name = IsoToolService.normalize_upload_filename(upload_file.filename)
        target_dir = IsoToolService.get_target_dir(scope)
        safe_scope = IsoToolService._sanitize_scope(scope)

        temp_local_path = None
        remote_temp = None
        digest = hashlib.sha256()
        try:
            with NamedTemporaryFile(prefix="vm-tool-", delete=False) as f:
                temp_local_path = f.name
                while chunk := upload_file.file.read(1024 * 1024):
                    f.write(chunk)
                    digest.update(chunk)

            incoming_sha256 = digest.hexdigest()
            if approved_sha256 is not None and incoming_sha256 != approved_sha256:
                raise HTTPException(status_code=409, detail="Nội dung mới khác phiên bản đã duyệt.")
            file_size = os.path.getsize(temp_local_path)

            IsoToolService._run_pve_ssh_command(f"mkdir -p -- {shlex.quote(target_dir)}")
            remote_temp = f"{target_dir}/.vm-tool-{uuid.uuid4().hex}"

            # Copy file sang Proxmox node qua SCP
            scp_cmd = [
                "scp",
                "-i", PVE_SSH_KEY,
                *pve_ssh_host_key_options(),
                "-o", "ConnectTimeout=10",
                temp_local_path,
                f"{PVE_SSH_USER}@{PVE_SSH_HOST}:{remote_temp}"
            ]
            res = subprocess.run(scp_cmd, capture_output=True, text=True, timeout=120)
            if res.returncode != 0:
                raise RuntimeError(f"SCP upload failed: {res.stderr}")

            staged = shlex.quote(remote_temp)
            target = shlex.quote(f"{target_dir}/{safe_name}")
            IsoToolService._run_pve_ssh_command(
                f"""set -eu
digest=$(sha256sum -- {staged})
[ "${{digest%% *}}" = '{incoming_sha256}' ] || exit 1
mv -fT -- {staged} {target}
"""
            )
            remote_temp = None
            
            return {
                "filename": safe_name, 
                "scope": safe_scope, 
                "size_bytes": file_size, 
                "sha256": incoming_sha256,
                "message": f"Successfully uploaded {safe_name} to {safe_scope} workspace"
            }
        finally:
            if remote_temp is not None:
                try:
                    IsoToolService._run_pve_ssh_command(f"rm -f -- {shlex.quote(remote_temp)}")
                except Exception:
                    logger.warning("[ISO_SERVICE] Could not clean up staged upload", exc_info=True)
            if temp_local_path is not None:
                os.remove(temp_local_path)

    @staticmethod
    def delete_file(filename: str, scope: str | None = "common") -> None:
        """Xóa file khỏi kho chung hoặc kho riêng giảng viên"""
        safe_name = IsoToolService.normalize_delete_filename(filename)

        target_dir = IsoToolService.get_target_dir(scope)
        cmd = f"rm -f '{target_dir}/{safe_name}'"
        IsoToolService._run_pve_ssh_command(cmd)

    @staticmethod
    def get_lab_iso_basename(lab_id: int, lab_vm_id: int) -> str:
        """Trả về tên ISO riêng của một cấu hình máy trong bài lab."""
        return f"lab-{lab_id}-vm-{lab_vm_id}.iso"

    @staticmethod
    def build_lab_iso(
        lab_id: int, lab_vm_id: int, selected_files: List[str], *,
        db: Session | None = None, username: str = "", allow_all_private: bool = False,
    ) -> str:
        """Build a custom ISO from in-scope regular files, or delete an empty selection."""
        lab_iso_dir = f"/var/lib/vz/template/iso/labs/lab-{lab_id}-vm-{lab_vm_id}"
        iso_basename = IsoToolService.get_lab_iso_basename(lab_id, lab_vm_id)
        lab_iso_path = f"/var/lib/vz/template/iso/{iso_basename}"
        
        paths = IsoToolService._checked_iso_paths(selected_files, username, allow_all_private=allow_all_private)
        if not paths:
            cleanup_cmd = f"rm -rf '{lab_iso_dir}' '{lab_iso_path}'"
            IsoToolService._run_pve_ssh_command(cleanup_cmd)
            return ""
        if db is None:
            raise ValueError("An approval database session is required to build an ISO")
        manifest = IsoToolService._approved_iso_hashes(db, paths)
        IsoToolService._build_verified_iso(lab_iso_path, f"LAB_{lab_id}_TOOLS", manifest)
        return lab_iso_path

    @staticmethod
    def _build_verified_iso(iso_path: str, volume: str, manifest: Dict[str, str]) -> None:
        # Copy checked files into an isolated directory and only replace the ISO after a successful build.
        root = shlex.quote(PVE_TOOLS_DIR)
        stage_pattern = shlex.quote(f"{os.path.dirname(iso_path)}/.vm-tools-iso.XXXXXX")
        sources = " ".join(shlex.quote(f"{path}={digest}") for path, digest in manifest.items())
        build_cmd = f"""set -eu
root=$(realpath -e -- {root})
stage=$(mktemp -d -- {stage_pattern})
trap 'rm -rf -- "$stage"' 0
mkdir -- "$stage/files"
for entry in {sources}; do
    relative="${{entry%=*}}"
    expected="${{entry##*=}}"
    source="$root/$relative"
    resolved=$(realpath -e -- "$source")
    if [ "$resolved" != "$source" ] || [ ! -f "$source" ]; then
        printf '%s\\n' 'ISO source is not a regular file in its approved location' >&2
        exit 1
    fi
    destination="$stage/files/${{relative##*/}}"
    cp -P -- "$source" "$destination"
    if [ -L "$destination" ] || [ ! -f "$destination" ]; then
        exit 1
    fi
    digest=$(sha256sum -- "$destination")
    if [ "${{digest%% *}}" != "$expected" ]; then
        printf '%s\\n' 'ISO source SHA-256 differs from the approved version' >&2
        exit 1
    fi
done
genisoimage -J -r -V {shlex.quote(volume)} -o "$stage/output.iso" "$stage/files"
mv -fT -- "$stage/output.iso" {shlex.quote(iso_path)}
"""
        logger.info("[ISO_SERVICE] Building %s with %d approved files", iso_path, len(manifest))
        IsoToolService._run_pve_ssh_command(build_cmd)

    @staticmethod
    def sync_to_running_vms(lab_id: int | None = None, iso_name: str | None = None,
                            *, lab_vm_id: int | None = None) -> Dict[str, Any]:
        """
        Remount ổ đĩa ide2 cho các máy ảo sinh viên đang chạy để nhận ngay file mới.
        Nếu lọc một cấu hình, cần cả lab_id và lab_vm_id. Không truyền bộ lọc
        thì giữ hành vi sync ISO chung của API quản trị hiện tại.
        """
        if (lab_id is None) != (lab_vm_id is None):
            raise ValueError("A machine-specific ISO sync requires lab_id and lab_vm_id")
        proxmox = get_pve_client()
        if not proxmox:
            raise RuntimeError("Cannot connect to Proxmox API")

        resources = proxmox.cluster.resources.get(type="vm")
        synced_count = 0
        target_iso = iso_name or os.path.basename(PVE_ISO_PATH)

        for vm in resources:
            vmid = int(vm.get("vmid", -1))
            status = vm.get("status")
            name = vm.get("name", "")
            # Chỉ áp dụng cho máy ảo sinh viên trong dải STUDENT_VMID
            if settings.STUDENT_VMID_MIN <= vmid <= settings.STUDENT_VMID_MAX and status == "running":
                # Nếu lọc theo lab_id
                if lab_id is not None and not name.startswith(f"lab-{lab_id}-vm-{lab_vm_id}-"):
                    continue
                try:
                    node = vm["node"]
                    # Remount ide2
                    proxmox.nodes(node).qemu(vmid).config.post(
                        ide2=f"local:iso/{target_iso},media=cdrom"
                    )
                    synced_count += 1
                except Exception as e:
                    logger.warning(f"[ISO_SERVICE] Failed to remount CD-ROM on VM {vmid}: {e}")

        return {"synced_count": synced_count, "message": f"Synced Drive D: ({target_iso}) to {synced_count} active VMs"}
