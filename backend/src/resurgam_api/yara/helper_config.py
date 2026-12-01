"""What a YARA scan helper VM is configured with (ADR 0036 §1).

The helper is a clone of the Disk Mounts share helper template. Its cloud-init
user data installs two scripts and starts the scan as a transient systemd unit
(`systemd-run`), so cloud-init finishes and the guest agent answers while the
scan runs:

- the share helper (`disk_mounts/share_helper_guest.py`) as the Python module
  `/usr/local/lib/resurgam/resurgam_share_helper.py` -- its read-only mount code;
- `yara/scan_guest.py` as `/usr/local/sbin/resurgam-yara-scan`.

No secret and no rule goes through cloud-init: the job, the engine and the rules
arrive on the read-only input disk.
"""

import base64
import json
from pathlib import Path

from resurgam_api.disk_mounts.helper_config import GUEST_SCRIPT_PATH as SHARE_HELPER_SCRIPT_PATH

SCAN_SCRIPT_PATH = Path(__file__).with_name("scan_guest.py")
SHARE_MODULE_INSTALL_PATH = "/usr/local/lib/resurgam/resurgam_share_helper.py"
SCAN_SCRIPT_INSTALL_PATH = "/usr/local/sbin/resurgam-yara-scan"
SCAN_CONFIG_PATH = "/etc/resurgam-yara/config.json"
PROGRESS_PATH = "/run/resurgam-yara/progress.json"
INPUT_SERIAL = "rsgmyin"
OUTPUT_SERIAL = "rsgmyout"
# The backup's disks keep the Disk Mounts serials (`rsgm1`, ...) in slots
# scsi1..; the input and output disks sit at the end of the SCSI range.
INPUT_SLOT = "scsi29"
OUTPUT_SLOT = "scsi30"
MAX_DISKS = 16


def helper_name(scan_id: str) -> str:
    return f"rsgm-yara-{scan_id[:8]}"


def snippet_filename(scan_id: str) -> str:
    return f"resurgam-yara-{scan_id}.yaml"


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def render_user_data(scan_id: str, *, hostname: str) -> str:
    config = json.dumps({"scan_id": scan_id}, indent=2)
    share_module = SHARE_HELPER_SCRIPT_PATH.read_text(encoding="utf-8")
    scan_script = "#!/usr/bin/python3\n" + SCAN_SCRIPT_PATH.read_text(encoding="utf-8")
    return (
        "#cloud-config\n"
        "# RESURGAM YARA scan helper (ADR 0036). Contains no credentials and no rules.\n"
        f"hostname: {hostname}\n"
        "ssh_pwauth: false\n"
        "write_files:\n"
        f"  - path: {SCAN_CONFIG_PATH}\n"
        "    permissions: '0600'\n"
        "    encoding: b64\n"
        f"    content: {_b64(config)}\n"
        f"  - path: {SHARE_MODULE_INSTALL_PATH}\n"
        "    permissions: '0644'\n"
        "    encoding: b64\n"
        f"    content: {_b64(share_module)}\n"
        f"  - path: {SCAN_SCRIPT_INSTALL_PATH}\n"
        "    permissions: '0755'\n"
        "    encoding: b64\n"
        f"    content: {_b64(scan_script)}\n"
        "runcmd:\n"
        "  - [systemd-run, --unit=resurgam-yara-scan, --collect, /usr/bin/python3, "
        f"{SCAN_SCRIPT_INSTALL_PATH}, run, {SCAN_CONFIG_PATH}]\n"
    )
