from app.config import settings


def pve_ssh_host_key_options() -> list[str]:
    """Require a pre-approved Proxmox host key for SSH and SCP."""
    return [
        "-o", "StrictHostKeyChecking=yes",
        "-o", f'UserKnownHostsFile="{settings.PVE_SSH_KNOWN_HOSTS}"',
        "-o", "GlobalKnownHostsFile=none",
        "-o", "UpdateHostKeys=no",
        "-o", "BatchMode=yes",
    ]
