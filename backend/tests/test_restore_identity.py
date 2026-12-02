"""PVE 9.3 guest identity for restores over an existing VMID (restore/identity.py)."""

import pytest

from resurgam_api.restore.identity import check_guest_identity, config_uid, supports_identity_option

# The shape of a real `pvesm extractconfig` result on PVE 9.3.1 (2026-12-01), shortened, ids replaced.
VM_CONFIG = """#qmdump#map:scsi0:drive-scsi0:local-lvm:raw:
boot: order=scsi0
meta: creation-qemu=11.0.3,ctime=1795268840,rtime=1795832241459,uid=u1examplebackupid001
name: vm-web
"""
CT_CONFIG = "hostname: ct-web\nmeta: rtime=1795829849902,uid=u1examplectid0000001\n"


def test_config_uid_reads_vm_and_ct_configs():
    assert config_uid(VM_CONFIG) == "u1examplebackupid001"
    assert config_uid(CT_CONFIG) == "u1examplectid0000001"


def test_config_uid_none_without_uid_or_meta():
    assert config_uid("meta: creation-qemu=6.2.0,ctime=1658868026\nname: old\n") is None
    assert config_uid("name: old\n") is None
    assert config_uid("") is None


def test_config_uid_ignores_snapshot_sections():
    assert config_uid("name: x\n\n[before-upgrade]\nmeta: uid=snapshotuid\n") is None


def test_config_uid_rejects_malformed_values():
    assert config_uid("meta: uid=BAD uid!\n") is None


@pytest.mark.parametrize(
    ("version", "expected"),
    [("9.3.1", True), ("9.3", True), ("9.4.0", True), ("10.0.1", True), ("9.2.4", False), ("8.4.1", False)],
)
def test_supports_identity_option(version, expected):
    assert supports_identity_option(version) is expected


def test_supports_identity_option_unknown_version_is_false():
    assert supports_identity_option(None) is False
    assert supports_identity_option("garbage") is False


def _check(**overrides):
    args = {
        "target_vmid": 120,
        "target_uid": "targetuid",
        "backup_uid": "backupuid",
        "backup_error": None,
        "allow_mismatch": False,
    }
    args.update(overrides)
    return check_guest_identity(**args)


def test_mismatch_without_opt_in_fails_and_says_how_to_override():
    entry = _check()
    assert entry["check"] == "guest_identity"
    assert entry["status"] == "fail"
    assert "Overwrite a different guest" in entry["message"]


def test_mismatch_with_opt_in_warns():
    entry = _check(allow_mismatch=True)
    assert entry["status"] == "warn"
    assert "keeps its own uid" in entry["message"]


def test_same_guest_passes():
    assert _check(backup_uid="targetuid")["status"] == "pass"


def test_no_uid_on_either_side_passes():
    assert _check(target_uid=None)["status"] == "pass"
    assert _check(backup_uid=None)["status"] == "pass"


def test_target_without_uid_wins_over_a_read_error():
    assert _check(target_uid=None, backup_uid=None, backup_error="HTTP 403")["status"] == "pass"


def test_unreadable_backup_is_unknown():
    entry = _check(backup_uid=None, backup_error="HTTP 403: Permission check failed")
    assert entry["status"] == "unknown"
    assert "HTTP 403" in entry["message"]
