import json
import time
import hmac
import hashlib
import base64
import io
import os
import subprocess
from contextlib import nullcontext
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile
from zipfile import ZipFile
import urllib.parse
import ipaddress
import socket
import secrets
import re
import threading
from collections import defaultdict
from typing import Tuple, Dict, Any, List, Optional, TypedDict, TYPE_CHECKING
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives import padding
from app.config import settings
from app.logging_config import logger
from app.services.pve_ssh import pve_ssh_host_key_options

if TYPE_CHECKING:
    from proxmoxer import ProxmoxAPI


class VMConfiguration(TypedDict):
    """The old per-VM provision arguments, identified by a saved lab_vms record."""
    lab_vm_id: int
    is_exam_submission_vm: bool
    template_vmid: int
    protocol: str
    port: int
    is_linked_clone: bool
    iso_filename: str | None
    cpu_cores: int | None
    ram_mb: int | None

_provision_locks = defaultdict(threading.Lock)
_provision_global_lock = threading.Lock()


def _get_provision_lock(student_username: str, lab_id: int) -> threading.Lock:
    """Serialize provisioning of the whole student's lab, including one-machine groups."""
    with _provision_global_lock:
        return _provision_locks[(student_username, lab_id)]


def get_pve_client(timeout: int = 60) -> Optional['ProxmoxAPI']:
    """Khởi tạo kết nối Proxmox API qua thư viện proxmoxer"""
    try:
        from proxmoxer import ProxmoxAPI
        client = ProxmoxAPI(
            settings.PVE_API_HOST,
            port=settings.PVE_API_PORT,
            user=settings.PVE_API_USER,
            token_name=settings.PVE_TOKEN_NAME,
            token_value=settings.PVE_TOKEN_VALUE,
            verify_ssl=False,
            timeout=timeout,
        )
        # proxmoxer hardcode https, chỉ cần đổi tiền tố sang http là chạy được với Gateway
        client._store["base_url"] = client._store["base_url"].replace("https://", "http://", 1)
        return client
    except Exception as e:
        print(f"[!] Warning: Could not initialize ProxmoxAPI client: {e}")
    return None


class VMProvisionError(RuntimeError):
    """Raised when Proxmox creates no usable student VM."""


class WorkspaceArchiveMismatch(VMProvisionError):
    """Raised when a rollback archive has the wrong source or SHA-256."""


class WorkspaceManifest(TypedDict):
    student_username: str
    lab_id: int
    lab_vm_id: int
    sha256: str


def _workspace_archive(student_username: str, lab_id: int) -> Path:
    if any(char in student_username for char in ("/", "\\", ":", "\0")):
        raise VMProvisionError("Invalid username for Exam_Workspace storage")
    return Path(settings.UPLOAD_DIR) / "exam_workspaces" / f"lab_{lab_id}" / f"student_{student_username}_workspace.zip"


def _workspace_pending(path: Path, lab_vm_id: int | None = None) -> tuple[str | None, WorkspaceManifest | None]:
    try:
        marker, _, manifest = path.read_text(encoding="ascii").partition("\n")
    except FileNotFoundError:
        return None, None
    machine_id, _, phase_marker = marker.partition(":")
    phase, _, version = phase_marker.partition(":")
    if (not machine_id.isdecimal() or phase not in {"deleting", "restore", "initialize"}
            or version not in {"", "2"}):
        raise VMProvisionError("Exam_Workspace recovery does not match this VM configuration")
    if lab_vm_id is not None and machine_id != str(lab_vm_id):
        raise WorkspaceArchiveMismatch("Exam_Workspace recovery belongs to another VM configuration")
    # TC-071 markers already on disk have no version or manifest.
    if not version:
        return phase, None
    data = json.loads(manifest) if manifest else None
    if not isinstance(data, dict):
        raise WorkspaceArchiveMismatch("Exam_Workspace archive manifest is missing")
    return phase, data


def _save_workspace_pending(
    path: Path, lab_vm_id: int, phase: str, manifest: WorkspaceManifest
) -> None:
    _save_workspace_file(path, f"{lab_vm_id}:{phase}:2\n{json.dumps(manifest)}".encode("ascii"))


def _workspace_snapshot(archive: Path, manifest: WorkspaceManifest) -> Path:
    digest = manifest.get("sha256") if isinstance(manifest, dict) else None
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise WorkspaceArchiveMismatch("Invalid Exam_Workspace archive SHA-256")
    return archive.with_suffix(f".{digest}.rollback.zip")


def _verify_workspace_archive(
    zip_bytes: bytes, manifest: WorkspaceManifest, student_username: str, lab_id: int, lab_vm_id: int
) -> None:
    if not isinstance(manifest, dict) or (
        manifest.get("student_username"), manifest.get("lab_id"), manifest.get("lab_vm_id")
    ) != (student_username, lab_id, lab_vm_id):
        raise WorkspaceArchiveMismatch("Exam_Workspace archive belongs to another workspace")
    if hashlib.sha256(zip_bytes).hexdigest() != manifest.get("sha256"):
        raise WorkspaceArchiveMismatch("Exam_Workspace archive SHA-256 does not match")


def _remove_workspace_snapshot(archive: Path, manifest: WorkspaceManifest, *, keep: Path | None = None) -> None:
    try:
        snapshot = _workspace_snapshot(archive, manifest)
        if snapshot != keep:
            snapshot.unlink(missing_ok=True)
    except (OSError, WorkspaceArchiveMismatch):
        logger.warning("[EXAM_WORKSPACE] Could not remove rollback snapshot for %s", archive)


def _save_workspace_file(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _workspace_zip_has_files(content: bytes) -> bool:
    with ZipFile(io.BytesIO(content)) as archive:
        for name in archive.namelist():
            path = PureWindowsPath(name)
            if path.anchor or ".." in path.parts or any(":" in part for part in path.parts):
                raise VMProvisionError("Exam_Workspace ZIP contains an invalid path")
        if archive.testzip() is not None:
            raise VMProvisionError("Exam_Workspace ZIP is damaged")
        return any(not entry.is_dir() for entry in archive.infolist())


def _student_resource_name(student_username: str, prefix: str) -> str:
    """Apply the existing username normalization/hash rules to a group or VM prefix."""
    normalized = re.sub(r"[^A-Za-z0-9-]", "-", student_username).strip("-")
    normalized = normalized or "student"
    plain_name = f"{prefix}{normalized}"
    if normalized == student_username and len(plain_name) <= 63:
        return plain_name

    digest = hashlib.sha256(student_username.encode("utf-8")).hexdigest()[:8]
    max_username_length = max(1, 63 - len(prefix) - len(digest) - 1)
    return f"{prefix}{normalized[:max_username_length]}-{digest}"


def _student_group_name(student_username: str, lab_id: int) -> str:
    """Name the student's lab environment: lab-{lab_id}-{username}."""
    return _student_resource_name(student_username, f"lab-{lab_id}-")


def _student_vm_name(student_username: str, lab_id: int, lab_vm_id: int) -> str:
    """Name one saved configuration: lab-{lab_id}-vm-{lab_vm_id}-{username}."""
    return _student_resource_name(student_username, f"lab-{lab_id}-vm-{lab_vm_id}-")


def _preferred_student_vmid(student_username: str, lab_id: int, lab_vm_id: int) -> int:
    """Return a stable VMID candidate without relying on digits in a username."""
    vmid_min = settings.STUDENT_VMID_MIN
    vmid_max = settings.STUDENT_VMID_MAX
    if vmid_min > vmid_max:
        raise VMProvisionError("Invalid student VMID range configuration")
    digest = hashlib.sha256(f"{student_username}\0{lab_id}\0{lab_vm_id}".encode("utf-8")).digest()
    return vmid_min + int.from_bytes(digest[:8], "big") % (vmid_max - vmid_min + 1)


def _find_all_student_vms(resources: List[Dict[str, Any]], student_username: str, lab_id: int) -> List[Dict[str, Any]]:
    """Find all VMs whose name proves they belong to this student and lab."""
    matches = []
    for item in resources:
        match = re.match(rf"^lab-{lab_id}-vm-(\d+)-", item.get("name") or "")
        if match and item["name"] == _student_vm_name(student_username, lab_id, int(match[1])):
            matches.append(item)
    return matches


def _find_student_vm(resources: List[Dict[str, Any]], student_username: str, lab_id: int,
                     lab_vm_id: int) -> Optional[Dict[str, Any]]:
    """Find the primary VM belonging to this student and lab without failing if duplicates exist."""
    matches = _find_all_student_vms(resources, student_username, lab_id)
    expected_name = _student_vm_name(student_username, lab_id, lab_vm_id)
    matches = [item for item in matches if item.get("name") == expected_name]
    if not matches:
        return None
    if len(matches) > 1:
        logger.warning(
            f"[VM_ORCHESTRATION] Multiple Proxmox VMs found with ownership name '{expected_name}': "
            f"{[m.get('vmid') for m in matches]}. Prioritizing running/first VM."
        )
        # Prioritize running VM if any, else pick the first
        running_vm = next((m for m in matches if m.get("status") == "running"), None)
        return running_vm if running_vm else matches[0]
    return matches[0]


def _is_vm_owned_by_student(vm_name: str, student_username: str) -> bool:
    """Check ownership of lab-{lab_id}-vm-{lab_vm_id}-{username}, including hashed names."""
    if not vm_name:
        return False
    normalized = re.sub(r"[^A-Za-z0-9-]", "-", student_username).strip("-") or "student"
    digest = hashlib.sha256(student_username.encode("utf-8")).hexdigest()[:8]
    # Keep the old direct-name/hash checks; only the structural prefix changes.
    if re.match(rf"^lab-\d+-vm-\d+-{re.escape(normalized)}$", vm_name):
        return True
    if re.match(rf"^lab-\d+-vm-\d+-.*-{re.escape(digest)}$", vm_name):
        return True
    return False


def _stop_other_running_student_vms(proxmox: 'ProxmoxAPI', resources: List[Dict[str, Any]], student_username: str,
                                   current_vmids: List[int]) -> None:
    """
    Giới hạn tài nguyên: Mỗi sinh viên chỉ chạy một group/bài lab tại một thời điểm.
    Tắt VM của bài lab khác, không tắt các VM thuộc current_vmids.
    """
    for res in resources:
        try:
            vmid = int(res.get("vmid", -1))
            status = res.get("status")
            name = res.get("name", "")
            # Chỉ xét trong dải VMID sinh viên và khác VM hiện tại
            if (
                settings.STUDENT_VMID_MIN <= vmid <= settings.STUDENT_VMID_MAX
                and vmid not in current_vmids
                and status == "running"
                and _is_vm_owned_by_student(name, student_username)
            ):
                logger.info(
                    f"[RESOURCE_QUOTA] Auto-stopping other running VM {vmid} ({name}) "
                    f"for student {student_username} to enforce 1-lab-per-student limit; current VMIDs: {current_vmids}"
                )
                print(
                    f"[+] [RESOURCE_QUOTA] Auto-stopping previous running VM {vmid} ({name}) "
                    f"for student {student_username}...",
                    flush=True
                )
                target_node = res.get("node")
                stop_upid = proxmox.nodes(target_node).qemu(vmid).status.stop.post()
                _wait_for_pve_task(proxmox, target_node, stop_upid, f"auto-stopping VM {vmid}")
        except Exception as exc:
            logger.warning(f"Could not auto-stop previous VM {res.get('vmid')} for {student_username}: {exc}")


def _allocate_student_vmid(resources: List[Dict[str, Any]], student_username: str,
                           lab_id: int, lab_vm_id: int) -> int:
    """Resolve hash collisions by walking the configured student VMID range."""
    vmid_min = settings.STUDENT_VMID_MIN
    vmid_max = settings.STUDENT_VMID_MAX
    used_vmids = {int(item.get("vmid", -1)) for item in resources}
    preferred = _preferred_student_vmid(student_username, lab_id, lab_vm_id)
    range_size = vmid_max - vmid_min + 1
    for offset in range(range_size):
        candidate = vmid_min + ((preferred - vmid_min + offset) % range_size)
        if candidate not in used_vmids:
            return candidate
    raise VMProvisionError("No free student VMID is available")


def _wait_for_pve_task(proxmox: 'ProxmoxAPI', node: str, upid: str, action: str) -> None:
    """Wait for an asynchronous Proxmox task and surface its exit status."""
    if not upid or not isinstance(upid, str):
        raise VMProvisionError(f"Proxmox did not return a task id for {action}")

    deadline = time.monotonic() + settings.VM_CLONE_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            task = proxmox.nodes(node).tasks(upid).status.get()
        except Exception as exc:
            raise VMProvisionError(f"Cannot read Proxmox task for {action}: {exc}") from exc

        if task.get("status") == "stopped":
            exit_status = task.get("exitstatus")
            if exit_status != "OK":
                raise VMProvisionError(
                    f"Proxmox task failed while {action}: {exit_status or 'unknown error'}"
                )
            return
        time.sleep(2)

    raise VMProvisionError(
        f"Timed out after {settings.VM_CLONE_TIMEOUT_SECONDS}s while {action}"
    )


def _get_guest_vlan_ip(proxmox: 'ProxmoxAPI', node: str, vmid: int) -> str | None:
    """Return a VLAN 30 IPv4 address when QEMU Guest Agent is available."""
    try:
        interfaces = (
            proxmox.nodes(node)
            .qemu(vmid)
            .agent("network-get-interfaces")
            .get()
        )
    except Exception:
        return None

    for interface in interfaces.get("result", []):
        if interface.get("name") == "lo":
            continue
        for ip_info in interface.get("ip-addresses", []):
            ip = ip_info.get("ip-address")
            if not ip:
                continue
            try:
                candidate = ipaddress.ip_address(ip)
            except ValueError:
                continue
            if candidate in settings.LAB_NETWORK:
                return str(candidate)
    return None


def _get_guest_fallback_ipv4(
    proxmox: 'ProxmoxAPI', node: str, vmid: int
) -> str | None:
    """Return a non-loopback IPv4 used only to locate the guest interface."""
    try:
        interfaces = (
            proxmox.nodes(node)
            .qemu(vmid)
            .agent("network-get-interfaces")
            .get()
        )
    except Exception:
        return None

    fallback = None
    for interface in interfaces.get("result", []):
        if interface.get("name") == "lo":
            continue
        for ip_info in interface.get("ip-addresses", []):
            ip = ip_info.get("ip-address")
            try:
                candidate = ipaddress.ip_address(ip)
            except (TypeError, ValueError):
                continue
            if candidate.version != 4 or candidate.is_loopback or candidate.is_unspecified:
                continue
            if candidate.is_link_local:
                return str(candidate)
            fallback = fallback or str(candidate)
    return fallback


def _wait_for_guest_vlan_ip(proxmox: 'ProxmoxAPI', node: str, vmid: int) -> str:
    """Wait for QEMU Guest Agent to report the VM's unique VLAN 30 address."""
    deadline = time.monotonic() + settings.VM_AGENT_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        ip_address = _get_guest_vlan_ip(proxmox, node, vmid)
        if ip_address:
            return ip_address
        time.sleep(3)
    raise VMProvisionError(
        f"VM {vmid} did not report a VLAN 30 IP through QEMU Guest Agent "
        f"within {settings.VM_AGENT_TIMEOUT_SECONDS}s"
    )


def _get_or_create_vm_ip_binding(
    vmid: int, student_username: str, lab_id: int, lab_vm_id: int, detected_ip: str
) -> str:
    """Persist the first trusted IP and return the stable IP for later sessions."""
    from app.database import SessionLocal
    from app.models import StudentVMIP, User

    with SessionLocal() as db:
        student = db.query(User).filter(User.username == student_username).first()
        if student is None:
            raise VMProvisionError("Student account does not exist for VM IP binding")

        binding = db.query(StudentVMIP).filter(StudentVMIP.vmid == vmid).first()
        if binding is None:
            binding = db.query(StudentVMIP).filter(
                StudentVMIP.student_id == student.id,
                StudentVMIP.lab_id == lab_id,
                StudentVMIP.lab_vm_id == lab_vm_id,
            ).first()

        if binding is None:
            binding = StudentVMIP(
                vmid=vmid,
                student_id=student.id,
                lab_id=lab_id,
                lab_vm_id=lab_vm_id,
                ip_address=detected_ip,
            )
            db.add(binding)
            db.commit()
            logger.info(
                "[VM_IP_BINDING] CREATED | User: %s | LabID: %s | LabVMID: %s | VMID: %s | IP: %s",
                student_username, lab_id, lab_vm_id, vmid, detected_ip,
            )
            return detected_ip

        if (
            binding.vmid != vmid
            or binding.student_id != student.id
            or binding.lab_id != lab_id
            or binding.lab_vm_id != lab_vm_id
        ):
            raise VMProvisionError("VM IP binding does not match the VM owner")
        return binding.ip_address


def _get_vm_ip_binding(
    vmid: int, student_username: str, lab_id: int, lab_vm_id: int
) -> str | None:
    """Return the persisted address after verifying that it belongs to this VM owner."""
    from app.database import SessionLocal
    from app.models import StudentVMIP, User

    with SessionLocal() as db:
        student = db.query(User).filter(User.username == student_username).first()
        if student is None:
            raise VMProvisionError("Student account does not exist for VM IP binding")

        binding = db.query(StudentVMIP).filter(StudentVMIP.vmid == vmid).first()
        if binding is None:
            return None
        if (
            binding.student_id != student.id
            or binding.lab_id != lab_id
            or binding.lab_vm_id != lab_vm_id
        ):
            raise VMProvisionError("VM IP binding does not match the VM owner")
        return binding.ip_address


def _restore_guest_ip(
    proxmox: 'ProxmoxAPI', node: str, vmid: int, current_ip: str,
    expected_ip: str, protocol: str,
) -> None:
    """Ask QEMU Guest Agent to restore the address while preserving interface settings."""
    if ipaddress.ip_address(expected_ip) not in settings.LAB_NETWORK:
        raise VMProvisionError("Stored VM IP is outside the lab network")

    if protocol.lower() == "rdp":
        prefix = settings.LAB_NETWORK.prefixlen
        default_gateway = str(next(settings.LAB_NETWORK.hosts()))
        ps_script = f"""
$ErrorActionPreference = 'Stop'
$current = Get-NetIPAddress -AddressFamily IPv4 | Where-Object {{ $_.IPAddress -eq '{current_ip}' }} | Select-Object -First 1
if (-not $current) {{ throw 'Current guest address was not found' }}
$ifIndex = $current.InterfaceIndex
$gateway = Get-NetRoute -InterfaceIndex $ifIndex -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | Sort-Object RouteMetric | Select-Object -First 1 -ExpandProperty NextHop
if (-not $gateway) {{ $gateway = '{default_gateway}' }}
Get-NetRoute -InterfaceIndex $ifIndex -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | Remove-NetRoute -Confirm:$false -ErrorAction SilentlyContinue
Get-NetIPAddress -InterfaceIndex $ifIndex -AddressFamily IPv4 | Where-Object {{ $_.IPAddress -ne '127.0.0.1' }} | Remove-NetIPAddress -Confirm:$false
if ($gateway) {{
    New-NetIPAddress -InterfaceIndex $ifIndex -IPAddress '{expected_ip}' -PrefixLength {prefix} -DefaultGateway $gateway | Out-Null
}} else {{
    New-NetIPAddress -InterfaceIndex $ifIndex -IPAddress '{expected_ip}' -PrefixLength {prefix} | Out-Null
}}
"""
        encoded = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
        command = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded]
    elif protocol.lower() == "ssh":
        prefix = settings.LAB_NETWORK.prefixlen
        script = (
            f"iface=$(ip -o -4 addr show | awk '$4 ~ /^{re.escape(current_ip)}\\// {{print $2; exit}}'); "
            "[ -n \"$iface\" ] || exit 1; "
            "ip -4 addr flush dev \"$iface\" scope global; "
            f"ip -4 addr add {expected_ip}/{prefix} dev \"$iface\""
        )
        command = ["sh", "-c", script]
    else:
        raise VMProvisionError(f"Cannot restore IP automatically for protocol {protocol}")

    try:
        proxmox.nodes(node).qemu(vmid).agent("exec").post(command=command)
    except Exception as exc:
        raise VMProvisionError(f"Could not request IP restore for VM {vmid}: {exc}") from exc


def _wait_for_expected_guest_ip(
    proxmox: 'ProxmoxAPI', node: str, vmid: int, expected_ip: str
) -> str:
    deadline = time.monotonic() + settings.VM_AGENT_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if _get_guest_vlan_ip(proxmox, node, vmid) == expected_ip:
            return expected_ip
        time.sleep(2)
    raise VMProvisionError(f"VM {vmid} did not restore its assigned IP within the timeout")


def _delete_vm_ip_bindings(vmids: List[int]) -> None:
    """Delete mappings only after Proxmox confirms that the VMs are gone."""
    if not vmids:
        return
    from app.database import SessionLocal
    from app.models import StudentVMIP

    with SessionLocal() as db:
        db.query(StudentVMIP).filter(StudentVMIP.vmid.in_(set(vmids))).delete(
            synchronize_session=False
        )
        db.commit()


def _net0_with_unique_mac(source_net0: str) -> str:
    """Preserve model/bridge/VLAN settings while assigning a unique local MAC."""
    parts = source_net0.split(",")
    model = parts[0].split("=", 1)[0]
    mac_bytes = bytes([0x02]) + secrets.token_bytes(5)
    mac_address = ":".join(f"{byte:02X}" for byte in mac_bytes)
    parts[0] = f"{model}={mac_address}"
    return ",".join(parts)


def _ensure_fakenet_rdp_whitelist(proxmox: 'ProxmoxAPI', node: str, vmid: int) -> None:
    """
    Tự động chuẩn hóa file cấu hình FakeNet-NG (default.ini) trên VM Windows:
    - Loại trừ port 3389, 22, 139 (BlackListPortsTCP)
    - Loại trừ Guacamole IP và Gateway (HostBlackList)
    - Loại trừ svchost.exe khỏi Diverter (ProcessBlackList) để không can thiệp luồng RDP
    - Tắt FixGateway và FixDNS tránh làm hỏng định tuyến mạng VLAN 30 của VM
    - Fix lỗi dính dòng ncat.exeHostBlackList
    Đảm bảo sinh viên mở FakeNet và tab qua tab khác không bao giờ bị nghẽn gói tin làm treo máy ảo.
    """
    try:
        import base64
        ps_script = (
            "Stop-Process -Name fakenet -Force -ErrorAction SilentlyContinue;\n"
            "$p = 'C:\\Tools\\fakenet\\fakenet3.5\\configs\\default.ini';\n"
            "if (Test-Path $p) {\n"
            "    $c = Get-Content $p -Raw;\n"
            "    $c = $c.TrimStart([char]0xFEFF);\n"
            "    $c = $c -replace '(?im)^\\s*DumpPackets\\s*:\\s*Yes', 'DumpPackets:           No';\n"
            "    $c = $c -replace '(?im)^\\s*StopDNSService\\s*:\\s*Yes', 'StopDNSService:        No';\n"
            "    $c = $c -replace '(?im)^\\s*ModifyLocalDNS\\s*:\\s*Yes', 'ModifyLocalDNS:        No';\n"
            "    $c = $c -replace '(?im)^\\s*FixGateway\\s*:\\s*Yes', 'FixGateway:            No';\n"
            "    $c = $c -replace '(?im)^\\s*FixDNS\\s*:\\s*Yes', 'FixDNS:                No';\n"
            "    $c = $c -replace '(?im)^\\s*#?\\s*BlackListPortsTCP:.*', 'BlackListPortsTCP: 139, 3389, 22';\n"
            "    $c = $c -replace '(?im)^\\s*#?\\s*HostBlackList:.*', 'HostBlackList: 10.30.0.50';\n"
            "    $procs = 'ProcessBlackList: dmclient.exe, OneDrive.exe, backgroundTaskHost.exe, GoogleUpdate.exe, chrome.exe, Procmon.exe, Procmon64.exe, procexp.exe, procexp64.exe, Wireshark.exe, dumpcap.exe';\n"
            "    $c = $c -replace '(?im)^\\s*ProcessBlackList:.*', $procs;\n"
            "    [System.IO.File]::WriteAllText($p, $c, [System.Text.Encoding]::ASCII);\n"
            "}\n"
            "$regPath = 'HKLM:\\SOFTWARE\\Policies\\Microsoft\\Windows NT\\Terminal Services';\n"
            "if (-not (Test-Path $regPath)) { New-Item $regPath -Force | Out-Null };\n"
            "Set-ItemProperty -Path $regPath -Name 'SelectTransport' -Value 1 -Type DWord -Force;\n"
        )
        encoded_cmd = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        proxmox.nodes(node).qemu(vmid).agent("exec").post(
            command=["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded_cmd]
        )
    except Exception as e:
        logger.warning(f"Could not check/patch FakeNet RDP whitelist on VM {vmid}: {e}")


def _wait_for_connection(
    ip_address: str, vmid: int, protocol: str, port: int
) -> None:
    """Do not advertise a Guacamole session until the configured service is ready."""
    deadline = time.monotonic() + settings.VM_CONNECTION_TIMEOUT_SECONDS
    last_error = "not ready"
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((ip_address, port), timeout=3):
                return
        except OSError as exc:
            last_error = str(exc)
            time.sleep(3)

    raise VMProvisionError(
        f"VM {vmid} is running, but {protocol.upper()} {ip_address}:{port} "
        f"did not become ready within {settings.VM_CONNECTION_TIMEOUT_SECONDS}s "
        f"({last_error})"
    )


def _find_student_group(student_username: str, lab_id: int) -> Optional[Dict[str, Any]]:
    """Find a student's existing gateway group by its stable ownership name."""
    proxmox = get_pve_client()
    if not proxmox:
        raise VMProvisionError("Cannot connect to the Proxmox API")
    expected = _student_group_name(student_username, lab_id)
    return next((group for group in proxmox.cluster.qemu.groups.get()
                 if group.get("name") == expected), None)


def _delete_student_group(group: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Validate all members before recursive deletion; wait for gateway cleanup."""
    proxmox = get_pve_client()
    if not proxmox:
        raise VMProvisionError("Cannot connect to the Proxmox API")
    detail = proxmox.cluster.qemu.groups(group["id"]).get()
    members = detail.get("members", [])
    resources = proxmox.cluster.resources.get(type="vm")
    lab_match = re.match(r"^lab-(\d+)-", group["name"])
    if not lab_match:
        raise VMProvisionError("Group does not use the Malsec ownership convention")
    for member in members:
        vmid = int(member["vmid"])
        resource = next((vm for vm in resources if int(vm.get("vmid", -1)) == vmid), None)
        # A recursive request must never bypass a guard by deleting a skipped member.
        if not settings.STUDENT_VMID_MIN <= vmid <= settings.STUDENT_VMID_MAX:
            logger.warning(f"[SECURITY BLOCKED] Group deletion denied: VMID {vmid} outside student boundary")
            raise VMProvisionError(f"Group contains VMID {vmid} outside student boundary")
        if resource is None or not re.match(rf"^lab-{lab_match[1]}-vm-\d+-", resource.get("name", "")):
            raise VMProvisionError(f"Group member {vmid} does not match its lab ownership")
    task = proxmox.cluster.qemu.groups(group["id"]).delete(recursive=1)
    _wait_for_pve_task(proxmox, "gateway", task, f"deleting group {group['name']}")
    _delete_vm_ip_bindings([int(member["vmid"]) for member in members])
    return members


def provision_student_vm(
    student_username: str,
    lab_id: int,
    vm_configs: List[VMConfiguration],
    is_exam_mode: bool = False,
) -> List[Tuple[str, int]]:
    """
    Reuse/create the student's group, then apply the old provision flow per VM.
    Return (IP, VMID) pairs in configuration order, including one-machine groups.
    """
    proxmox = get_pve_client(timeout=settings.VM_CLONE_TIMEOUT_SECONDS)
    if not proxmox:
        raise VMProvisionError("Cannot connect to the Proxmox API")
    results: List[Tuple[str, int]] = []
    new_vmid = None
    lock = _get_provision_lock(student_username, lab_id)
    with lock:
        try:
            resources = proxmox.cluster.resources.get(type="vm")
            exam_vm_id = next(
                (config["lab_vm_id"] for config in vm_configs if is_exam_mode and config["is_exam_submission_vm"]),
                None,
            )
            archive = _workspace_archive(student_username, lab_id) if exam_vm_id is not None else None
            pending = archive.with_suffix(".pending") if archive is not None else None
            phase, manifest = _workspace_pending(pending, exam_vm_id) if pending is not None else (None, None)
            if phase == "deleting":
                # The old VM must be gone before any replacement can be created.
                if _find_student_vm(resources, student_username, lab_id, exam_vm_id):
                    raise VMProvisionError("Exam VM rollback is incomplete. Retry the rollback first.")
                phase = "restore"
                if manifest is None:
                    _save_workspace_file(pending, f"{exam_vm_id}:{phase}".encode("ascii"))
                else:
                    _save_workspace_pending(pending, exam_vm_id, phase, manifest)
            missing = []
            allocation_resources = list(resources)
            for config in vm_configs:
                lab_vm_id = config["lab_vm_id"]
                if _find_student_vm(resources, student_username, lab_id, lab_vm_id):
                    continue
                template_vmid = config["template_vmid"]
                source = next((item for item in resources
                               if int(item.get("vmid", -1)) == template_vmid), None)
                if not source:
                    raise VMProvisionError(f"Source VM {template_vmid} does not exist")
                if source.get("status") == "running":
                    raise VMProvisionError(f"Source VM {template_vmid} is running; stop it before cloning")
                source_config = proxmox.nodes(source["node"]).qemu(template_vmid).config.get()
                if not source_config.get("net0"):
                    raise VMProvisionError(f"Source VM {template_vmid} has no net0 adapter")
                new_vmid = _allocate_student_vmid(allocation_resources, student_username, lab_id, lab_vm_id)
                allocation_resources.append({"vmid": new_vmid})
                missing.append((config, source["node"], new_vmid))

            new_vmids = {vmid for _, _, vmid in missing}
            if missing:
                group = _find_student_group(student_username, lab_id)
                if group is None:
                    group = proxmox.cluster.qemu.groups.post(name=_student_group_name(student_username, lab_id))
                payload = {
                    "quantity": len(missing),
                    "node": ",".join(node for _, node, _ in missing),
                    "vmid": ",".join(str(config["template_vmid"]) for config, _, _ in missing),
                    "newid": ",".join(str(vmid) for _, _, vmid in missing),
                    "name": ",".join(_student_vm_name(student_username, lab_id, config["lab_vm_id"])
                                     for config, _, _ in missing),
                    "full": ",".join("0" if config["is_linked_clone"] else "1" for config, _, _ in missing),
                    "target": ",".join("" for _ in missing),
                }
                clone_start = time.perf_counter()
                print(f"[+] Cloning {len(missing)} VM(s) for {student_username} on Lab {lab_id}...", flush=True)
                try:
                    clone_upid = proxmox.cluster.qemu.groups(group["id"]).clone.post(**payload)
                    _wait_for_pve_task(proxmox, "gateway", clone_upid, f"cloning group for Lab {lab_id}")
                except Exception as clone_err:
                    err_msg = str(clone_err)
                    linked_error = "Linked clone feature is not supported" in err_msg or "efidisk" in err_msg
                    if not linked_error or not any(config["is_linked_clone"] for config, _, _ in missing):
                        raise
                    # Retry only a completed, failed task whose batch rollback is visible.
                    # Transport failures/timeouts do not establish that submission failed.
                    if "Proxmox task failed while" not in err_msg:
                        raise
                    detail = proxmox.cluster.qemu.groups(group["id"]).get()
                    observed = proxmox.cluster.resources.get(type="vm")
                    retained = {int(member["vmid"]) for member in detail.get("members", [])}
                    if (detail.get("state") != "ready" or detail.get("active_task")
                            or retained & new_vmids
                            or any(int(vm.get("vmid", -1)) in new_vmids for vm in observed)):
                        raise
                    logger.warning(f"[VM_ORCHESTRATION] Linked clone unsupported; gateway rollback complete. "
                                   f"Falling back to Full Clone (full=1)... Error: {err_msg}")
                    payload["full"] = ",".join("1" for _ in missing)
                    clone_upid = proxmox.cluster.qemu.groups(group["id"]).clone.post(**payload)
                    _wait_for_pve_task(proxmox, "gateway", clone_upid,
                                       f"cloning group for Lab {lab_id} (fallback full clone)")
                logger.info(f"[VM_ORCHESTRATION] CLONE_COMPLETE | User: {student_username} | "
                            f"LabID: {lab_id} | VMIDs: {sorted(new_vmids)} | "
                            f"Duration: {time.perf_counter() - clone_start:.1f}s")
                resources = proxmox.cluster.resources.get(type="vm")

            current_vms = []
            for config in vm_configs:
                vm = _find_student_vm(resources, student_username, lab_id, config["lab_vm_id"])
                if not vm:
                    raise VMProvisionError(f"Cloned VM for configuration {config['lab_vm_id']} does not exist")
                current_vms.append(vm)
            _stop_other_running_student_vms(proxmox, resources, student_username,
                                           [int(vm["vmid"]) for vm in current_vms])

            for config, vm in zip(vm_configs, current_vms):
                new_vmid, node = int(vm["vmid"]), vm["node"]
                protocol, port = config["protocol"], config["port"]
                iso_filename = config["iso_filename"]
                cpu_cores, ram_mb = config["cpu_cores"], config["ram_mb"]
                if new_vmid in new_vmids:
                    # Use the clone's NIC, never the template's: preserve gateway firewall settings.
                    cloned_config = proxmox.nodes(node).qemu(new_vmid).config.get()
                    post_config = {"agent": "enabled=1",
                                   "net0": _net0_with_unique_mac(cloned_config["net0"])}
                    if iso_filename:
                        post_config["ide2"] = f"local:iso/{iso_filename},media=cdrom"
                    if cpu_cores and cpu_cores > 0:
                        post_config["cores"] = cpu_cores
                    if ram_mb and ram_mb >= 512:
                        post_config["memory"] = ram_mb
                    proxmox.nodes(node).qemu(new_vmid).config.post(**post_config)
                elif iso_filename:
                    try:
                        current_cfg = proxmox.nodes(node).qemu(new_vmid).config.get()
                        expected_ide2 = f"local:iso/{iso_filename},media=cdrom"
                        if current_cfg.get("ide2") != expected_ide2:
                            proxmox.nodes(node).qemu(new_vmid).config.post(ide2=expected_ide2)
                    except Exception as e:
                        logger.warning(f"[VM_ORCHESTRATION] Failed to update ide2 on existing VM {new_vmid}: {e}")

                status = proxmox.nodes(node).qemu(new_vmid).status.current.get()
                boot_start = time.perf_counter()
                is_already_running = status.get("status") == "running"
                restore_workspace = pending is not None and config["lab_vm_id"] == exam_vm_id
                if restore_workspace and phase is None and not is_already_running:
                    # Persist the pending restore before boot so a warm retry cannot skip it.
                    phase = "initialize"
                    _save_workspace_file(pending, f"{exam_vm_id}:{phase}".encode("ascii"))
                if not is_already_running:
                    hw_updates = {}
                    if cpu_cores and cpu_cores > 0:
                        hw_updates["cores"] = cpu_cores
                    if ram_mb and ram_mb >= 512:
                        hw_updates["memory"] = ram_mb
                    if hw_updates:
                        try:
                            proxmox.nodes(node).qemu(new_vmid).config.post(**hw_updates)
                        except Exception as hw_e:
                            logger.warning(f"Could not apply hardware updates to VM {new_vmid}: {hw_e}")
                    print(f"[+] Starting VM {new_vmid}...", flush=True)
                    start_upid = proxmox.nodes(node).qemu(new_vmid).status.start.post()
                    _wait_for_pve_task(proxmox, node, start_upid, f"starting VM {new_vmid}")
                assigned_ip = _get_vm_ip_binding(
                    new_vmid, student_username, lab_id, config["lab_vm_id"]
                )
                if assigned_ip is None:
                    detected_ip = _wait_for_guest_vlan_ip(proxmox, node, new_vmid)
                    assigned_ip = _get_or_create_vm_ip_binding(
                        new_vmid, student_username, lab_id, config["lab_vm_id"], detected_ip
                    )
                else:
                    detected_ip = _get_guest_vlan_ip(proxmox, node, new_vmid)
                if detected_ip != assigned_ip:
                    current_ip = detected_ip or _get_guest_fallback_ipv4(
                        proxmox, node, new_vmid
                    )
                    if current_ip is None:
                        raise VMProvisionError(
                            f"VM {new_vmid} did not report an IPv4 address for IP restore"
                        )
                    logger.warning(
                        "[VM_IP_BINDING] MISMATCH | User: %s | VMID: %s | Current: %s | Expected: %s",
                        student_username, new_vmid, current_ip, assigned_ip,
                    )
                    _restore_guest_ip(
                        proxmox, node, new_vmid, current_ip, assigned_ip, protocol
                    )
                    ip_address = _wait_for_expected_guest_ip(
                        proxmox, node, new_vmid, assigned_ip
                    )
                else:
                    ip_address = assigned_ip
                if not is_already_running:
                    if settings.VM_VERIFY_CONNECTION:
                        _wait_for_connection(ip_address, new_vmid, protocol, port)
                    else:
                        print(f"[+] Waiting {settings.VM_BOOT_WAIT_SECONDS}s for guest VM {new_vmid} "
                              "to finish booting...", flush=True)
                        time.sleep(settings.VM_BOOT_WAIT_SECONDS)
                if restore_workspace and phase is not None:
                    if not restore_vm_workspace(
                        new_vmid, student_username, lab_id, backup_required=phase == "restore",
                        lab_vm_id=exam_vm_id, manifest=manifest,
                    ):
                        raise VMProvisionError("Could not restore Exam_Workspace. Retry connecting to the VM.")
                    pending.unlink()
                    if manifest is not None:
                        _remove_workspace_snapshot(archive, manifest)
                if protocol.lower() == "rdp" or port == 3389:
                    _ensure_fakenet_rdp_whitelist(proxmox, node, new_vmid)
                logger.info(f"[VM_ORCHESTRATION] VM_ONLINE | User: {student_username} | VMID: {new_vmid} | "
                            f"IP: {ip_address} | {protocol.upper()}:{port} | "
                            f"Status: {'warm_hit' if is_already_running else 'cold_boot'} | "
                            f"Duration: {time.perf_counter() - boot_start:.1f}s")
                print(f"[VM-SESSION] Provisioned VM vmid={new_vmid} ip={ip_address} guest=started", flush=True)
                results.append((ip_address, new_vmid))
        except VMProvisionError:
            raise
        except Exception as exc:
            logger.error(f"[VM_ORCHESTRATION] FAILED on VMID {new_vmid} for User {student_username}: {exc}",
                         exc_info=True)
            raise VMProvisionError(f"Proxmox operation failed for VM {new_vmid}: {exc}") from exc
    return results




def get_guacamole_secret_bytes(secret_str: str) -> bytes:

    """
    Khớp chính xác với cách Guacamole Java (Crypto.java) giải mã json-secret-key:
    Nếu secret_str là chuỗi Hex 32 ký tự (128-bit) hoặc 64 ký tự (256-bit),
    Guacamole giải mã chuỗi hex ra byte nhị phân trực tiếp (Hex.decodeHex).
    Nếu không phải hex, Guacamole mã hóa UTF-8 bytes.
    """
    secret_str = secret_str.strip()
    if len(secret_str) in (32, 64):
        try:
            return bytes.fromhex(secret_str)
        except ValueError:
            pass
    return secret_str.encode('utf-8')

def _guacamole_connection(
    ip_address: str,
    protocol: str,
    port: int,
    username: str | None,
    password: str | None,
    disable_vm_copy: bool,
    disable_vm_paste: bool,
    is_exam_mode: bool,
) -> Dict[str, Any]:
    """Giữ cấu hình giao thức/clipboard hiện có cho từng connection Guacamole."""
    protocol = protocol.lower()
    if protocol not in {"rdp", "vnc", "ssh"}:
        raise ValueError(f"Unsupported Guacamole protocol: {protocol}")
    parameters = {"hostname": ip_address, "port": str(port)}
    if username:
        parameters["username"] = username
    if password:
        parameters["password"] = password
    if protocol == "rdp":
        parameters.update({
            "ignore-cert": str(settings.GUAC_RDP_IGNORE_CERT).lower(),
            "security": settings.GUAC_RDP_SECURITY,
            "server-layout": settings.GUAC_RDP_SERVER_LAYOUT,
            "enable-wallpaper": str(settings.GUAC_RDP_ENABLE_WALLPAPER).lower(),
            "enable-theming": str(settings.GUAC_RDP_ENABLE_THEMING).lower(),
            "enable-font-smoothing": str(settings.GUAC_RDP_ENABLE_FONT_SMOOTHING).lower(),
            "enable-full-window-drag": str(settings.GUAC_RDP_ENABLE_FULL_WINDOW_DRAG).lower(),
            "enable-menu-animations": str(settings.GUAC_RDP_ENABLE_MENU_ANIMATIONS).lower(),
            "enable-desktop-composition": str(settings.GUAC_RDP_ENABLE_DESKTOP_COMPOSITION).lower(),
            "disable-copy": "true" if disable_vm_copy or is_exam_mode else "false",
            "disable-paste": "true" if disable_vm_paste or is_exam_mode else "false",
            "server-keepalive": "10",
        })
    elif protocol == "ssh":
        parameters["ignore-host-key"] = str(settings.GUAC_SSH_IGNORE_HOST_KEY).lower()
    return {"protocol": protocol, "parameters": parameters}


def generate_guacamole_auth_json_url(
    ip_address: str, 
    student_username: str,
    lab_vm_id: int,
    protocol: str,
    port: int,
    username: str | None = None,
    password: str | None = None,
    disable_vm_copy: bool = False,
    disable_vm_paste: bool = False,
    is_exam_mode: bool = False,
    *,
    connections: Optional[Dict[str, Any]] = None,
    session_ts: Optional[int] = None,
) -> str:
    """
    Sinh URL kết nối Apache Guacamole mã hóa theo chuẩn guacamole-auth-json (Encrypted JSON Authentication v1.6.0).
    Thuật toán chuẩn xác từ Bytecode Guacamole 1.6.0:
    1. json_bytes = JSON payload
    2. signature = HMAC-SHA256(key, json_bytes) (32 bytes)
    3. raw_payload = signature (32B) + json_bytes
    4. ciphertext = AES-CBC-Encrypt(key, NULL_IV, PKCS7(raw_payload))
    5. URL dùng identifier Base64URL(name + NUL + c + NUL + json) của Guacamole.
    """
    secret_str = settings.GUAC_JSON_SECRET.strip()
    key = get_guacamole_secret_bytes(secret_str)
    if len(key) not in (16, 24, 32):
        key = hashlib.sha256(key).digest()
    
    expires_ms = int((time.time() + settings.GUAC_SESSION_TTL_SECONDS) * 1000)
    session_ts = int(time.time()) if session_ts is None else session_ts
    connection_name = f"Lab-VM-{student_username}-{lab_vm_id}-{session_ts}"
    

    connection = _guacamole_connection(ip_address, protocol, port, username, password,
                                      disable_vm_copy, disable_vm_paste, is_exam_mode)

    payload = {
        "username": student_username,
        "expires": expires_ms,
        "connections": connections if connections is not None else {connection_name: connection}
    }
    
    json_bytes = json.dumps(payload).encode('utf-8')
    
    # 1. Chữ ký HMAC-SHA256 (32 bytes) tính TRÊN THÔ NỘI DUNG JSON
    hmac_obj = hmac.new(key, json_bytes, hashlib.sha256)
    signature = hmac_obj.digest()
    
    # 2. Ghép Signature (32 bytes) + Nội dung JSON
    raw_payload = signature + json_bytes
    
    # 3. PKCS7 padding (block size 128 bits = 16 bytes)
    padder = padding.PKCS7(128).padder()
    padded_data = padder.update(raw_payload) + padder.finalize()
    
    # 4. Mã hóa AES-CBC với NULL_IV (16 byte 0x00)
    iv = bytes(16)
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    ciphertext = encryptor.update(padded_data) + encryptor.finalize()

    # 5. Base64 & URL Encode
    data_b64 = base64.b64encode(ciphertext).decode('utf-8')
    quoted_data = urllib.parse.quote(data_b64, safe='')
    
    base_url = settings.GUAC_BASE_URL.rstrip('/')
    identifier = base64.urlsafe_b64encode(f"{connection_name}\0c\0json".encode("utf-8")).decode("ascii").rstrip("=")
    url = f"{base_url}/#/client/{identifier}?data={quoted_data}"
    logger.info(f"[VDI] SESSION_ISSUED | User: {student_username} | Target: {ip_address}:{port} ({protocol.upper()}) | TTL: {settings.GUAC_SESSION_TTL_SECONDS}s")
    return url

def generate_guacamole_auth_json_urls(
    student_username: str,
    vms: List[Dict[str, Any]],
    disable_vm_copy: bool = False,
    disable_vm_paste: bool = False,
    is_exam_mode: bool = False,
) -> Dict[int, str]:
    """Sinh URL riêng từng máy, dùng chung một payload auth chứa mọi máy trong lab."""
    if not vms:
        return {}
    session_ts = int(time.time())
    names = {vm["lab_vm_id"]: f"Lab-VM-{student_username}-{vm['lab_vm_id']}-{session_ts}" for vm in vms}
    connections = {
        names[vm["lab_vm_id"]]: _guacamole_connection(
            vm["ip_address"], vm["protocol"], vm["port"], vm.get("username"), vm.get("password"),
            disable_vm_copy, disable_vm_paste, is_exam_mode)
        for vm in vms
    }
    first = vms[0]
    url = generate_guacamole_auth_json_url(
        ip_address=first["ip_address"], student_username=student_username, lab_vm_id=first["lab_vm_id"],
        protocol=first["protocol"], port=first["port"], username=first.get("username"), password=first.get("password"),
        disable_vm_copy=disable_vm_copy, disable_vm_paste=disable_vm_paste, is_exam_mode=is_exam_mode,
        connections=connections, session_ts=session_ts)
    prefix, data = url.split("/#/client/", 1)
    encrypted = data.split("?data=", 1)[1]
    urls = {}
    for vm_id, name in names.items():
        identifier = base64.urlsafe_b64encode(f"{name}\0c\0json".encode("utf-8")).decode("ascii").rstrip("=")
        urls[vm_id] = f"{prefix}/#/client/{identifier}?data={encrypted}"
    return urls

def rollback_student_vm(student_username: str, lab_id: int, lab_vm_id: int, is_exam_mode: bool = False) -> bool:
    """Tắt và xoá các bản VM của đúng cấu hình lab_vm_id; giữ group và máy khác."""
    proxmox = get_pve_client()
    if not proxmox:
        raise VMProvisionError("Cannot connect to the Proxmox API")

    try:
        with (_get_provision_lock(student_username, lab_id) if is_exam_mode else nullcontext()):
            resources = proxmox.cluster.resources.get(type="vm")
            matching_vms = _find_all_student_vms(resources, student_username, lab_id)
            expected_name = _student_vm_name(student_username, lab_id, lab_vm_id)
            matching_vms = [vm for vm in matching_vms if vm.get("name") == expected_name]
            if is_exam_mode and len(matching_vms) > 1:
                raise VMProvisionError("Multiple exam VMs match this configuration")

            for vm in matching_vms:
                target_vmid = int(vm["vmid"])
                # Security guard: never operate outside student VMID boundary
                if not (settings.STUDENT_VMID_MIN <= target_vmid <= settings.STUDENT_VMID_MAX):
                    if is_exam_mode:
                        raise VMProvisionError("Exam VM is outside the student VMID range")
                    logger.error(
                        f"[SECURITY_ALERT] Target VMID {target_vmid} ({vm.get('name')}) is OUTSIDE "
                        f"student boundary [{settings.STUDENT_VMID_MIN}, {settings.STUDENT_VMID_MAX}]. Skipped."
                    )
                    continue

                try:
                    node = vm["node"]
                    target = proxmox.nodes(node).qemu(target_vmid)
                    status = target.status.current.get().get("status")
                    if is_exam_mode:
                        archive = _workspace_archive(student_username, lab_id)
                        pending = archive.with_suffix(".pending")
                        phase, manifest = _workspace_pending(pending, lab_vm_id)
                        if phase in {"restore", "initialize"}:
                            raise VMProvisionError("Finish Exam_Workspace recovery before rolling back again")
                        if status == "running":
                            backup_vm_workspace(target_vmid, student_username, lab_id, rollback_lab_vm_id=lab_vm_id)
                        elif status == "stopped" and phase == "deleting":
                            # A previous attempt stopped this VM after saving its backup.
                            if manifest is None:
                                zip_bytes = archive.read_bytes()
                            else:
                                zip_bytes = _workspace_snapshot(archive, manifest).read_bytes()
                                _verify_workspace_archive(zip_bytes, manifest, student_username, lab_id, lab_vm_id)
                            _workspace_zip_has_files(zip_bytes)
                        else:
                            raise VMProvisionError("Cannot verify an Exam_Workspace backup for this VM")

                    if status == "running":
                        print(f"[+] Stopping VM {target_vmid} for rollback...", flush=True)
                        stop_upid = target.status.stop.post()
                        _wait_for_pve_task(proxmox, node, stop_upid, f"stopping VM {target_vmid}")

                    print(f"[+] Destroying VM {target_vmid} for rollback...", flush=True)
                    destroy_upid = target.delete(purge=1)
                    _wait_for_pve_task(proxmox, node, destroy_upid, f"destroying VM {target_vmid}")
                    _delete_vm_ip_bindings([target_vmid])
                    logger.info(f"[VM_ORCHESTRATION] ROLLBACK | User: {student_username} | LabID: {lab_id} | Purged VMID: {target_vmid}")
                    print(f"[+] VM {target_vmid} purged successfully from Proxmox!", flush=True)
                except Exception as single_err:
                    if is_exam_mode:
                        raise
                    logger.warning(f"Could not purge VM {target_vmid} during rollback: {single_err}")
        return True
    except VMProvisionError:
        raise
    except Exception as exc:
        logger.error(f"[VM_ORCHESTRATION] ROLLBACK_FAILED for User {student_username} on Lab {lab_id}: {exc}", exc_info=True)
        raise VMProvisionError(f"Rollback failed: {exc}") from exc


def get_available_templates() -> List[Dict[str, Any]]:
    """Lấy danh sách VM nguồn trong dải VMID template đã cấu hình."""
    proxmox = get_pve_client()
    templates = []
    min_vmid = settings.TEMPLATE_VMID_MIN
    max_vmid = settings.TEMPLATE_VMID_MAX

    if proxmox:
        try:
            resources = proxmox.cluster.resources.get(type="vm")
            for res in resources:
                vmid = int(res.get("vmid"))
                name = res.get("name", f"VM {vmid}")
                is_template = res.get("template") in [1, True, "1"]

                if min_vmid <= vmid <= max_vmid:
                    templates.append({
                        "vmid": vmid,
                        "name": f"{name} ({'Template' if is_template else 'Base VM'})",
                        "status": "template" if is_template else res.get("status")
                    })
        except Exception as e:
            print(f"[!] Error fetching PVE templates: {e}")
            
    return sorted(templates, key=lambda item: item["vmid"])




def list_lab_vms(lab_id: int, students: List[Any]) -> List[Dict[str, Any]]:
    """Lấy thông tin và trạng thái thực tế của tất cả máy ảo sinh viên thuộc về bài lab này"""
    proxmox = get_pve_client()
    vm_list = []
    resources = []
    if proxmox:
        try:
            resources = proxmox.cluster.resources.get(type="vm")
        except Exception as exc:
            print(f"[!] Error fetching student VMs from Proxmox: {exc}")

    # Keep the public (lab_id, students) contract; close the DB read before HTTP calls.
    from app.database import SessionLocal
    from app.models import LabVM
    with SessionLocal() as db:
        lab_vm_ids = [row.id for row in db.query(LabVM).filter(LabVM.lab_id == lab_id).order_by(LabVM.id).all()]

    for student in students:
        for lab_vm_id in lab_vm_ids:
            student_username = student.username
            existing_vm = _find_student_vm(resources, student_username, lab_id, lab_vm_id)
            vmid = (
                int(existing_vm["vmid"])
                if existing_vm
                else _preferred_student_vmid(student_username, lab_id, lab_vm_id)
            )


            vm_item = {
                "lab_vm_id": lab_vm_id,
                "student_id": student.id,
                "student_username": student_username,
                "student_full_name": student.full_name,
                "vmid": vmid,
                "ip_address": None,
                "status": "not_created",
                "name": _student_vm_name(student_username, lab_id, lab_vm_id),
                "cpu": 0,
                "mem": 0,
                "maxmem": 0,
                "uptime": 0
            }

            if proxmox and existing_vm:
                try:
                    node = existing_vm["node"]
                    st = proxmox.nodes(node).qemu(vmid).status.current.get()
                    vm_item["status"] = st.get("status", "stopped")
                    vm_item["cpu"] = round(st.get("cpu", 0) * 100, 1)
                    vm_item["mem"] = round(st.get("mem", 0) / (1024 * 1024), 0)
                    vm_item["maxmem"] = round(st.get("maxmem", 0) / (1024 * 1024), 0)
                    vm_item["uptime"] = st.get("uptime", 0)
                    if st.get("status") == "running":
                        ip_address = _get_guest_vlan_ip(proxmox, node, vmid)
                        if ip_address:
                            vm_item["ip_address"] = ip_address
                except Exception:
                    vm_item["status"] = "not_created"

            vm_list.append(vm_item)

    return vm_list

def control_lab_student_vm(
    vmid: int,
    action: str,
    *,
    lab_id: int,
    lab_vm_ids: list[int],
    student_usernames: list[str],
) -> Dict[str, Any]:
    """Limit VM control to the lab configurations and students in its class."""
    allowed_vm_names = {
        _student_vm_name(username, lab_id, lab_vm_id)
        for username in student_usernames
        for lab_vm_id in lab_vm_ids
    }
    return control_student_vm(vmid, action, allowed_vm_names=allowed_vm_names)


def control_student_vm(
    vmid: int, action: str, *, allowed_vm_names: set[str] | None = None
) -> Dict[str, Any]:
    """Bật / Tắt / Xóa sạch máy ảo sinh viên trên Proxmox"""
    # Chỉ cho phép thao tác trong dải VMID dành riêng cho sinh viên.
    if not (settings.STUDENT_VMID_MIN <= vmid <= settings.STUDENT_VMID_MAX):
        logger.warning(
            f"[SECURITY BLOCKED] Operation denied on VMID {vmid} outside allowed student range "
            f"({settings.STUDENT_VMID_MIN} - {settings.STUDENT_VMID_MAX})!"
        )
        return {
            "success": False, 
            "message": (
                f"SECURITY GUARD: Operation denied on VMID {vmid} outside student boundary "
                f"({settings.STUDENT_VMID_MIN} - {settings.STUDENT_VMID_MAX})!"
            )
        }

    proxmox = get_pve_client()
    if not proxmox:
        return {"success": False, "message": "Không thể kết nối Proxmox VE API"}

    try:
        if action not in {"start", "stop", "purge", "delete"}:
            return {"success": False, "message": "Hành động không hợp lệ"}
        resources = proxmox.cluster.resources.get(type="vm")
        vm = next((item for item in resources if int(item.get("vmid", -1)) == vmid), None)
        if allowed_vm_names is not None and (
            vm is None or vm.get("name") not in allowed_vm_names
        ):
            return {
                "success": False,
                "status_code": 404,
                "message": "Không tìm thấy máy ảo thuộc bài lab này",
            }
        if vm is None:
            logger.warning(f"[VM_ORCHESTRATION] VM {vmid} not found for action {action}")
            return {"success": False, "message": f"Không tìm thấy máy ảo sinh viên {vmid}"}
        node = vm["node"]
        if action == "start":
            start_upid = proxmox.nodes(node).qemu(vmid).status.start.post()
            _wait_for_pve_task(proxmox, node, start_upid, f"starting VM {vmid}")
            msg = f"Đã gửi lệnh bật máy ảo sinh viên {vmid}"
            logger.info(f"[VM_ORCHESTRATION] CONTROL | Action: START | VMID: {vmid}")
            return {"success": True, "message": msg}
        elif action == "stop":
            stop_upid = proxmox.nodes(node).qemu(vmid).status.stop.post()
            _wait_for_pve_task(proxmox, node, stop_upid, f"stopping VM {vmid}")
            msg = f"Đã gửi lệnh tắt máy ảo sinh viên {vmid}"
            logger.info(f"[VM_ORCHESTRATION] CONTROL | Action: STOP | VMID: {vmid}")
            return {"success": True, "message": msg}
        elif action in ["purge", "delete"]:
            try:
                vm_stat = proxmox.nodes(node).qemu(vmid).status.current.get()
                if vm_stat.get("status") == "running":
                    logger.info(f"[VM_ORCHESTRATION] VM {vmid} is running, stopping before purge...")
                    stop_upid = proxmox.nodes(node).qemu(vmid).status.stop.post()
                    try:
                        _wait_for_pve_task(proxmox, node, stop_upid, f"stopping VM {vmid} for purge")
                    except Exception as stop_err:
                        logger.warning(f"Could not cleanly wait for stop on VM {vmid}: {stop_err}")
                        time.sleep(3)
            except Exception as stat_err:
                logger.warning(f"Failed to check status before purge on VM {vmid}: {stat_err}")
                try:
                    proxmox.nodes(node).qemu(vmid).status.stop.post()
                    time.sleep(2)
                except Exception:
                    pass

            destroy_upid = proxmox.nodes(node).qemu(vmid).delete(purge=1)
            _wait_for_pve_task(proxmox, node, destroy_upid, f"purging VM {vmid}")
            _delete_vm_ip_bindings([vmid])

            msg = f"Đã xóa hoàn toàn máy ảo sinh viên {vmid} khỏi Proxmox cluster"
            logger.info(f"[VM_ORCHESTRATION] CONTROL | Action: PURGE | VMID: {vmid}")
            return {"success": True, "message": msg}
        else:
            return {"success": False, "message": "Hành động không hợp lệ"}
    except Exception as e:
        logger.error(f"[VM_ORCHESTRATION] CONTROL_ERROR on VMID {vmid} ({action}): {e}", exc_info=True)
        return {"success": False, "message": f"Không thực hiện được thao tác trên máy ảo {vmid}. Xem log hệ thống."}


def stop_scoped_student_vms(student_usernames: set[str], *, lab_ids: set[int] | None) -> int:
    """Stop running VMs owned by the students. None means an account-wide stop."""
    if not student_usernames or lab_ids == set():
        return 0

    proxmox = get_pve_client()
    if not proxmox:
        logger.error("[VM_RECLAIM] Proxmox client unavailable")
        raise VMProvisionError("Không thể kết nối Proxmox để kiểm tra máy ảo cần dừng.")
    try:
        resources = proxmox.cluster.resources.get(type="vm")
    except Exception as exc:
        logger.error("[VM_RECLAIM] Failed to list Proxmox VMs", exc_info=True)
        raise VMProvisionError("Không thể đọc danh sách máy ảo cần dừng.") from exc

    stopped_count = 0
    failed_vmids = []
    for vm in resources:
        if vm.get("status") != "running":
            continue
        name = vm.get("name") or ""
        match = re.match(r"^lab-(\d+)-vm-(\d+)-", name)
        if not match:
            continue
        lab_id, lab_vm_id = map(int, match.groups())
        if lab_ids is not None and lab_id not in lab_ids:
            continue
        if not any(name == _student_vm_name(student, lab_id, lab_vm_id) for student in student_usernames):
            continue

        vmid = int(vm["vmid"])
        result = control_student_vm(vmid, "stop", allowed_vm_names={name})
        if result["success"]:
            stopped_count += 1
        else:
            failed_vmids.append(vmid)
            logger.warning("[VM_RECLAIM] Stop failed for VM %s: %s", vmid, result.get("message"))

    if failed_vmids:
        raise VMProvisionError(
            f"Đã dừng {stopped_count} VM. Chưa dừng được {len(failed_vmids)} VM. Vui lòng thử lại."
        )
    return stopped_count


def clean_orphaned_student_vms(active_lab_ids: List[int]) -> Dict[str, Any]:
    """Clean orphaned Malsec groups (including empty ones); report VM counts as before."""
    proxmox = get_pve_client()
    if not proxmox:
        return {"success": False, "message": "Không thể kết nối Proxmox VE API", "purged_count": 0, "details": []}
    purged, failed = [], []
    try:
        resources = proxmox.cluster.resources.get(type="vm")
        active_set = set(active_lab_ids)
        for group in proxmox.cluster.qemu.groups.get():
            match = re.match(r"^lab-(\d+)-", group.get("name", ""))
            if not match or int(match[1]) in active_set:
                continue
            lab_id = int(match[1])
            try:
                logger.info(f"[ORPHAN_CLEANUP] Found orphaned group {group['name']} for non-existent Lab {lab_id}. Purging...")
                members = _delete_student_group(group)
                for member in members:
                    vmid = int(member["vmid"])
                    name = next((vm.get("name", "") for vm in resources if int(vm.get("vmid", -1)) == vmid), "")
                    purged.append({"vmid": vmid, "name": name, "lab_id": lab_id})
            except Exception as exc:
                logger.error(f"[ORPHAN_CLEANUP] Failed deleting group {group['id']}: {exc}", exc_info=True)
                failed.append({"group_id": group["id"], "name": group["name"], "error": "Không xóa được group, xem log hệ thống"})
        return {
            "success": True,
            "message": f"Đã dọn dẹp thành công {len(purged)} máy ảo mồ côi." if purged else "Không phát hiện máy ảo mồ côi nào cần dọn dẹp.",
            "purged_count": len(purged), "purged": purged, "failed": failed,
        }
    except Exception as e:
        logger.error(f"[ORPHAN_CLEANUP] Failed to scan or clean orphaned VMs: {e}", exc_info=True)
        return {"success": False, "message": "Không quét được máy ảo mồ côi. Xem log hệ thống.", "purged_count": 0, "details": []}


def delete_lab_groups(lab_id: int) -> None:
    """Complete gateway group cleanup before a lab/class deletes its definitions."""
    proxmox = get_pve_client()
    if not proxmox:
        raise VMProvisionError("Cannot connect to the Proxmox API")
    for group in proxmox.cluster.qemu.groups.get():
        if re.match(rf"^lab-{lab_id}-", group.get("name", "")):
            _delete_student_group(group)


def _vm_ssh_host(vmid: int) -> str:
    """Locate the native node, not the HTTP gateway, for existing SSH VM operations."""
    proxmox = get_pve_client()
    if not proxmox:
        raise VMProvisionError("Cannot connect to the Proxmox API")
    resources = proxmox.cluster.resources.get(type="vm")
    node = next(vm["node"] for vm in resources if int(vm.get("vmid", -1)) == vmid)
    nodes = proxmox.cluster.status.get()
    return next((item["ip"] for item in nodes if item.get("name") == node and item.get("ip")), node)


def capture_vm_screenshot(vmid: int) -> bytes:
    """
    Chụp ảnh màn hình máy ảo (QEMU screendump) trực tiếp từ Proxmox node và nén thành JPEG.
    """
    import subprocess
    import io
    from PIL import Image

    # Validate VMID boundary
    if not ((settings.STUDENT_VMID_MIN <= vmid <= settings.STUDENT_VMID_MAX) or (settings.TEMPLATE_VMID_MIN <= vmid <= settings.TEMPLATE_VMID_MAX) or (2100 <= vmid <= 2199)):
        raise ValueError(f"VMID {vmid} is outside allowed screenshot range")

    pve_cmd = f"TMP=$(mktemp /tmp/sc_XXXXXX.ppm); echo screendump $TMP | qm monitor {vmid} >/dev/null 2>&1; cat $TMP; rm -f $TMP"
    try:
        node_ip = _vm_ssh_host(vmid)
        ssh_cmd = [
            "ssh", "-i", getattr(settings, "PVE_SSH_KEY", "/root/.ssh/id_pve_sync"),
            *pve_ssh_host_key_options(),
            "-o", "ConnectTimeout=10",
            f"root@{node_ip}",
            pve_cmd
        ]
        res = subprocess.run(ssh_cmd, capture_output=True, timeout=15)
        raw = res.stdout
        ppm_idx = raw.find(b"P6")
        if ppm_idx == -1:
            err_msg = res.stderr.decode("utf-8", errors="ignore")
            logger.error(f"[SCREENSHOT] PPM magic P6 not found for VM {vmid}. Stderr: {err_msg}")
            raise RuntimeError("Máy ảo chưa khởi động hoặc không thể chụp ảnh màn hình từ Proxmox.")
        
        ppm_data = raw[ppm_idx:]
        img = Image.open(io.BytesIO(ppm_data))
        out_buf = io.BytesIO()
        img.save(out_buf, format="JPEG", quality=88)
        return out_buf.getvalue()
    except subprocess.TimeoutExpired:
        raise RuntimeError("Yêu cầu chụp ảnh màn hình máy ảo quá thời gian chờ (15s)")
    except Exception as exc:
        logger.error(f"[SCREENSHOT] Error capturing screenshot for VM {vmid}: {exc}")
        raise RuntimeError(f"Lỗi chụp ảnh màn hình máy ảo: {str(exc)}")


def save_vm_screenshot_to_desktop(vmid: int, is_windows: bool = True) -> Dict[str, Any]:
    """
    Chụp ảnh màn hình máy ảo và lưu trực tiếp file ảnh vào Desktop bên trong máy ảo.
    - Không tải file ra ngoài máy thật.
    - Giữ trọn vẹn an toàn sandbox khi chế độ chặn copy (disable_vm_copy) được bật.
    """
    import subprocess
    import base64
    import time

    jpg_bytes = capture_vm_screenshot(vmid)
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    filename = f"Screenshot_{timestamp}.jpg"
    b64_str = base64.b64encode(jpg_bytes).decode("ascii")

    if is_windows:
        # Lưu vào Desktop của user đang đăng nhập (hoặc C:\Users\admin\Desktop)
        ps_script = f"""
$u = (Get-Process explorer -IncludeUserName -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty UserName)
if ($u -and $u -match '\\\\(.+)') {{ $name = $matches[1] }} else {{ $name = 'admin' }}
$desk = Join-Path 'C:\\Users' (Join-Path $name 'Desktop')
if (-not (Test-Path -LiteralPath $desk)) {{ $desk = 'C:\\Users\\admin\\Desktop' }}
$dest = Join-Path $desk '{filename}'
[System.IO.File]::WriteAllBytes($dest, [System.Convert]::FromBase64String([Console]::In.ReadToEnd()))
"""
        ps_b64 = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
        pve_exec_cmd = f"qm guest exec {vmid} --pass-stdin 1 powershell -- -NoProfile -EncodedCommand {ps_b64}"
    else:
        # Lưu vào Desktop Linux (/home/*/Desktop hoặc /root/Desktop)
        sh_cmd = f"cat - | base64 -d > ~/Desktop/{filename} 2>/dev/null || cat - | base64 -d > /tmp/{filename}"
        pve_exec_cmd = f"qm guest exec {vmid} --pass-stdin 1 -- sh -c \"{sh_cmd}\""
    try:
        node_ip = _vm_ssh_host(vmid)
        remote_ssh = [
            "ssh", "-i", getattr(settings, "PVE_SSH_KEY", "/root/.ssh/id_pve_sync"),
            *pve_ssh_host_key_options(),
            "-o", "ConnectTimeout=10",
            f"root@{node_ip}",
            pve_exec_cmd
        ]
        res = subprocess.run(remote_ssh, input=b64_str, capture_output=True, text=True, timeout=20)
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or "SSH screenshot save failed")
        logger.info(f"[SCREENSHOT] Saved {filename} to VM {vmid} Desktop. Output: {res.stdout.strip()}")
        return {
            "success": True,
            "filename": filename,
            "saved_location": f"Desktop\\{filename}",
            "size_bytes": len(jpg_bytes),
            "message": f"Đã chụp và lưu ảnh vào Desktop của máy ảo ({filename})"
        }
    except Exception as exc:
        logger.error(f"[SCREENSHOT] Failed to save screenshot into VM {vmid}: {exc}")
        raise RuntimeError(f"Lỗi ghi ảnh vào máy ảo: {str(exc)}")


def _run_workspace_script(vmid: int, script: str, script_input: str = "") -> str:
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    command = [
        "ssh", "-i", getattr(settings, "PVE_SSH_KEY", "/root/.ssh/id_pve_sync"),
        *pve_ssh_host_key_options(),
        "-o", "ConnectTimeout=10",
        f"root@{_vm_ssh_host(vmid)}",
        f"qm guest exec {vmid} --pass-stdin 1 powershell -- -NoProfile -EncodedCommand {encoded}",
    ]
    result = subprocess.run(command, input=script_input, capture_output=True, text=True, timeout=40, check=True)
    data = json.loads(result.stdout)
    if data.get("exited") != 1 or data.get("exitcode") != 0 or data.get("out-truncated"):
        raise VMProvisionError(f"Guest workspace command failed on VM {vmid}")
    return data.get("out-data", "").strip()


_WORKSPACE_PS = r"""
$ErrorActionPreference = 'Stop'
$u = (Get-Process explorer -IncludeUserName -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty UserName)
if ($u -and $u -match '\\(.+)') { $name = $matches[1] } else { $name = 'admin' }
$desk = Join-Path 'C:\Users' (Join-Path $name 'Desktop')
if (-not (Test-Path -LiteralPath $desk)) { $desk = 'C:\Users\admin\Desktop' }
$ws = Join-Path $desk 'Exam_Workspace'
"""


def backup_vm_workspace(
    vmid: int, student_username: str, lab_id: int, *, rollback_lab_vm_id: int | None = None
) -> Optional[str]:
    """Save the exam workspace ZIP. Rollback requires a verified backup, even when empty."""
    ps_script = _WORKSPACE_PS + r"""
$backupSource = [Console]::In.ReadToEnd()
if (-not (Test-Path -LiteralPath $ws -PathType Container)) {
    if (-not $backupSource) { New-Item -ItemType Directory -Path $ws -Force | Out-Null }
    Write-Output "NO_WORKSPACE"
    exit
}
$entries = Get-ChildItem -LiteralPath $ws -Force -Recurse
if (((Get-Item -LiteralPath $ws -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) -or
    ($entries | Where-Object { $_.Attributes -band [IO.FileAttributes]::ReparsePoint })) {
    throw 'Exam_Workspace contains a link or junction'
}
$files = $entries | Where-Object {
    -not $_.PSIsContainer -and
    ($_.DirectoryName -ne $ws -or $_.Name -notin @('Instructions.txt', 'HuongDan_NopBai.txt'))
}
if (-not $files -and -not $backupSource) {
    Write-Output "EMPTY_WORKSPACE"
    exit
}
$zipPath = "C:\Windows\Temp\ws_backup_$((Get-Date).Ticks).zip"
try {
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    if ($files) {
        [IO.Compression.ZipFile]::CreateFromDirectory($ws, $zipPath)
    } else {
        $emptyZip = [IO.Compression.ZipFile]::Open($zipPath, [IO.Compression.ZipArchiveMode]::Create)
        $emptyZip.Dispose()
    }
    if ($backupSource) {
        $manifest = ConvertFrom-Json -InputObject $backupSource
        $hasher = [Security.Cryptography.SHA256]::Create()
        $zipStream = [IO.File]::OpenRead($zipPath)
        try {
            $sha256 = [BitConverter]::ToString($hasher.ComputeHash($zipStream)).Replace('-', '').ToLowerInvariant()
        } finally {
            $zipStream.Dispose()
            $hasher.Dispose()
        }
        $manifest | Add-Member -NotePropertyName sha256 -NotePropertyValue $sha256
        @{
            manifest = $manifest
            archive = [Convert]::ToBase64String([IO.File]::ReadAllBytes($zipPath))
        } | ConvertTo-Json -Depth 3 -Compress
    } else {
        [Convert]::ToBase64String([IO.File]::ReadAllBytes($zipPath))
    }
} finally {
    if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
}
"""
    for_rollback = rollback_lab_vm_id is not None
    # Rollback already holds the lock. Submission must not replace a backup awaiting restore.
    lock = nullcontext() if for_rollback else _get_provision_lock(student_username, lab_id)
    try:
        with lock:
            path = _workspace_archive(student_username, lab_id)
            pending = path.with_suffix(".pending")
            phase, previous_manifest = _workspace_pending(pending, rollback_lab_vm_id)
            if not for_rollback and phase is not None:
                raise VMProvisionError("Exam_Workspace recovery is pending")
            source = {
                "student_username": student_username, "lab_id": lab_id, "lab_vm_id": rollback_lab_vm_id,
            }
            output = _run_workspace_script(vmid, ps_script, json.dumps(source) if for_rollback else "")
            if for_rollback:
                if output == "NO_WORKSPACE":
                    raise VMProvisionError("Exam_Workspace directory was not found in the guest")
                receipt = json.loads(output)
                manifest = receipt.get("manifest")
                zip_bytes = base64.b64decode(receipt["archive"], validate=True)
                _verify_workspace_archive(zip_bytes, manifest, student_username, lab_id, rollback_lab_vm_id)
                _workspace_zip_has_files(zip_bytes)
                # Keep the previous backup until the verified snapshot is restored.
                snapshot = _workspace_snapshot(path, manifest)
                _save_workspace_file(snapshot, zip_bytes)
                _save_workspace_pending(pending, rollback_lab_vm_id, "deleting", manifest)
                if previous_manifest is not None:
                    _remove_workspace_snapshot(path, previous_manifest, keep=snapshot)
                path = snapshot
            else:
                if output in {"EMPTY_WORKSPACE", "NO_WORKSPACE"}:
                    return None
                zip_bytes = base64.b64decode(output, validate=True)
                if not _workspace_zip_has_files(zip_bytes):
                    raise VMProvisionError("Guest did not produce an Exam_Workspace backup")
                _save_workspace_file(path, zip_bytes)
            logger.info(f"[EXAM_WORKSPACE] Saved {len(zip_bytes)} bytes from VM {vmid} to {path}")
            return str(path)
    except WorkspaceArchiveMismatch:
        if for_rollback:
            raise
        return None
    except Exception as e:
        logger.error(f"[EXAM_WORKSPACE] Error backing up workspace from VM {vmid}: {e}")
        if for_rollback:
            raise VMProvisionError("Could not back up Exam_Workspace. The VM was kept.") from e
        return None


def restore_vm_workspace(
    vmid: int, student_username: str, lab_id: int, *, backup_required: bool = False,
    lab_vm_id: int | None = None, manifest: WorkspaceManifest | None = None,
) -> bool:
    """Restore the saved ZIP, or initialize the workspace if this is an ordinary first boot."""
    ps_script = _WORKSPACE_PS + r"""
$b64 = [Console]::In.ReadToEnd().Trim()
if (-not (Test-Path -LiteralPath $ws)) { New-Item -ItemType Directory -Path $ws -Force | Out-Null }

if ($b64) {
    $tempZip = "C:\Windows\Temp\ws_restore_$((Get-Date).Ticks).zip"
    try {
        [System.IO.File]::WriteAllBytes($tempZip, [System.Convert]::FromBase64String($b64))
        Expand-Archive -LiteralPath $tempZip -DestinationPath $ws -Force
    } finally {
        if (Test-Path -LiteralPath $tempZip) { Remove-Item -LiteralPath $tempZip -Force }
    }
}

$hdPath = Join-Path $ws 'Instructions.txt'
if (-not (Test-Path -LiteralPath $hdPath)) {
    $guide = @"
MALSEC EXAM WORKSPACE
===============================================================
Please save your exam report (.docx) and any practical analysis
files directly inside this directory (Exam_Workspace).

IMPORTANT NOTES:
- You may click "Rollback Clean VM" on the MalSec toolbar anytime.
  The system will automatically backup this folder and restore it
  intact when the clean VM starts.
- When finished, click the green "Submit Exam Report" icon on the
  MalSec toolbar to submit your Word report to your instructor.
===============================================================
"@
    Set-Content -LiteralPath $hdPath -Value $guide -Encoding UTF8
}
if ($b64) { Write-Output "RESTORED_OK" } else { Write-Output "INITIALIZED_DIR" }
"""
    try:
        path = _workspace_archive(student_username, lab_id)
        source = _workspace_snapshot(path, manifest) if manifest is not None else path
        try:
            backup = source.read_bytes()
        except FileNotFoundError:
            if backup_required or manifest is not None:
                raise VMProvisionError("Exam_Workspace backup is missing")
            backup = None
        if manifest is not None:
            _verify_workspace_archive(backup, manifest, student_username, lab_id, lab_vm_id)
        zip_b64 = ""
        if backup is not None and _workspace_zip_has_files(backup):
            zip_b64 = base64.b64encode(backup).decode("ascii")
        expected = "RESTORED_OK" if zip_b64 else "INITIALIZED_DIR"
        if _run_workspace_script(vmid, ps_script, zip_b64) != expected:
            raise VMProvisionError(f"Guest did not confirm {expected}")
        if manifest is not None:
            _save_workspace_file(path, backup)
        logger.info(f"[EXAM_WORKSPACE] {expected} for {student_username} on VM {vmid}")
        return True
    except Exception as e:
        logger.error(f"[EXAM_WORKSPACE] Error restoring workspace into VM {vmid}: {e}")
        return False





