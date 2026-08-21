from collections import namedtuple

from app.storage_dashboard import (
    StorageDashboard,
    _apply_smart_fallback,
    _match_crystaldiskinfo_record,
    _parse_smartctl_payload,
    _read_crystaldiskinfo_records,
    build_storage_snapshot,
    volume_root,
)


Usage = namedtuple("Usage", "total used free")


def test_volume_root_supports_drive_letters_and_unc_paths() -> None:
    assert volume_root(r"c:\Users\Owner\Documents") == "C:\\"
    assert volume_root("D:\\") == "D:\\"
    assert volume_root(r"\\server\share\backups\daily") == "\\\\server\\share\\"


def test_snapshot_groups_referenced_volumes_by_physical_disk() -> None:
    groups = [
        {
            "id": 1,
            "name": "Projects",
            "paths_a": [r"C:\Projects"],
            "paths_b": [r"D:\Backups\Projects"],
        },
        {
            "id": 2,
            "name": "Media",
            "paths_a": [r"C:\Media"],
            "paths_b": [r"C:\Media-copy"],
        },
    ]
    telemetry = {
        "c:": {
            "root": "C:\\",
            "disk_number": 0,
            "disk_size_bytes": 500,
            "name": "Example NVMe",
            "media_type": "SSD",
            "bus_type": "NVMe",
            "health_status": "Healthy",
            "operational_status": "Online",
            "temperature_c": 42,
            "wear_percent": 7,
            "power_on_hours": 1200,
            "read_errors_total": 0,
            "write_errors_total": 0,
            "filesystem": "NTFS",
            "label": "System",
        },
        "d:": {
            "root": "D:\\",
            "disk_number": 0,
            "disk_size_bytes": 500,
            "name": "Example NVMe",
            "media_type": "SSD",
            "bus_type": "NVMe",
            "health_status": "Healthy",
            "operational_status": "Online",
            "filesystem": "NTFS",
            "label": "Data",
        },
    }
    capacities = {
        "C:\\": Usage(total=100, used=60, free=40),
        "D:\\": Usage(total=200, used=50, free=150),
    }

    snapshot = build_storage_snapshot(
        groups,
        telemetry,
        disk_usage=lambda root: capacities[root],
        generated_at=123.0,
    )

    assert snapshot["generated_at"] == 123.0
    assert snapshot["summary"]["device_count"] == 1
    assert snapshot["summary"]["total_bytes"] == 300
    assert snapshot["summary"]["free_bytes"] == 190
    device = snapshot["devices"][0]
    assert device["roots"] == ["C:\\", "D:\\"]
    assert device["temperature_c"] == 42
    assert device["path_count"] == 4
    assert [group["name"] for group in device["groups"]] == ["Media", "Projects"]
    assert device["groups"][0]["path_count"] == 2


def test_snapshot_keeps_unavailable_drive_visible() -> None:
    groups = [{"id": 3, "name": "Offline", "paths_a": [r"E:\Data"], "paths_b": []}]

    def unavailable(_root: str):
        raise OSError("The device is not ready")

    snapshot = build_storage_snapshot(groups, {}, disk_usage=unavailable)

    assert snapshot["summary"]["unavailable_devices"] == 1
    assert snapshot["devices"][0]["available"] is False
    assert "not ready" in snapshot["devices"][0]["volumes"][0]["error"]


def test_refs_mirror_exposes_each_physical_member_separately() -> None:
    groups = [
        {"id": 4, "name": "Mirror backup", "paths_a": [r"D:\Backups"], "paths_b": []}
    ]
    telemetry = {
        "d:": {
            "root": "D:\\",
            "storage_id": "space-1",
            "is_virtual": True,
            "storage_layout": "Mirror",
            "provisioning_type": "Fixed",
            "name": "Backup mirror",
            "health_status": "Healthy",
            "operational_status": "OK",
            "filesystem": "ReFS",
            "physical_disks": [
                {
                    "id": "disk-a",
                    "device_id": "2",
                    "name": "Example HDD",
                    "serial": "SERIAL-A",
                    "size_bytes": 8_000,
                    "media_type": "HDD",
                    "bus_type": "SATA",
                    "health_status": "Healthy",
                    "operational_status": "OK",
                    "temperature_c": 34,
                    "power_on_hours": 1000,
                    "power_cycle_count": 90,
                    "read_errors_total": 0,
                    "write_errors_total": 0,
                },
                {
                    "id": "disk-b",
                    "device_id": "3",
                    "name": "Example HDD",
                    "serial": "SERIAL-B",
                    "size_bytes": 8_000,
                    "media_type": "HDD",
                    "bus_type": "SATA",
                    "health_status": "Healthy",
                    "operational_status": "OK",
                    "temperature_c": 38,
                    "power_on_hours": 1100,
                    "power_cycle_count": 91,
                    "read_errors_total": 0,
                    "write_errors_total": 0,
                },
            ],
        }
    }

    snapshot = build_storage_snapshot(
        groups,
        telemetry,
        disk_usage=lambda _root: Usage(total=8_000, used=3_000, free=5_000),
    )

    device = snapshot["devices"][0]
    assert device["is_redundant"] is True
    assert device["storage_layout"] == "Mirror"
    assert device["physical_disk_count"] == 2
    assert [member["serial"] for member in device["physical_disks"]] == ["SERIAL-A", "SERIAL-B"]
    assert device["temperature_c"] == 38
    assert device["power_cycle_count"] == 91
    assert device["total_bytes"] == 8_000  # usable mirror capacity, not 16,000 raw bytes
    assert device["usable_capacity_bytes"] == 8_000
    assert device["raw_capacity_bytes"] == 16_000
    assert device["redundancy_overhead_bytes"] == 8_000
    assert snapshot["summary"]["device_count"] == 1
    assert snapshot["summary"]["physical_device_count"] == 2
    assert snapshot["summary"]["temperatures_reported"] == 2


def test_smartctl_nvme_payload_exposes_power_metrics() -> None:
    record = _parse_smartctl_payload(
        {
            "temperature": {"current": 48},
            "power_on_time": {"hours": 31_904},
            "power_cycle_count": 108,
            "nvme_smart_health_information_log": {"percentage_used": 0},
        }
    )

    assert record["power_on_hours"] == 31_904
    assert record["power_cycle_count"] == 108
    assert record["temperature_c"] == 48
    assert record["wear_percent"] == 0
    assert record["smart_source"] == "smartctl"


def test_crystaldiskinfo_history_fills_missing_nvme_metrics(tmp_path) -> None:
    identity = "SHGP31-1000GMKSB6N67941CB06Q4O"
    disk_directory = tmp_path / identity
    disk_directory.mkdir()
    (disk_directory / "Smart.ini").write_text(
        "\n".join(
            [
                "[PC]",
                'ComputerName="EXAMPLE"',
                f"[{identity}]",
                'Date="2026/08/21 00:06:22"',
                'Temperature="48"',
                'PowerOnHours="31904"',
                'PowerOnCount="108"',
                'Life="100"',
            ]
        ),
        encoding="utf-8",
    )

    records = _read_crystaldiskinfo_records([tmp_path])
    member = {
        "name": "SHGP31-1000GM",
        "serial": "FFFF_FFFF_FFFF_FFFF.",
        "temperature_c": 48,
        "wear_percent": 0,
        "power_on_hours": None,
        "power_cycle_count": None,
    }
    matched = _match_crystaldiskinfo_record(member, records)

    assert matched is not None
    assert _apply_smart_fallback(member, matched) is True
    assert member["power_on_hours"] == 31_904
    assert member["power_cycle_count"] == 108
    assert member["smart_source"] == "CrystalDiskInfo history"
    assert member["smart_updated_at"] == "2026/08/21 00:06:22"


def test_dynamic_disk_mirror_layout_is_inferred_from_member_capacity() -> None:
    groups = [{"id": 5, "name": "Data", "paths_a": [r"D:\Data"], "paths_b": []}]
    telemetry = {
        "d:": {
            "root": "D:\\",
            "storage_id": "dynamic-volume-d",
            "is_virtual": True,
            "name": "D: multi-disk volume",
            "filesystem": "ReFS",
            "volume_health_status": "Healthy",
            "physical_disks": [
                {"id": "0", "name": "HDD", "size_bytes": 8_000, "media_type": "HDD", "bus_type": "SATA"},
                {"id": "1", "name": "HDD", "size_bytes": 8_000, "media_type": "HDD", "bus_type": "SATA"},
            ],
        }
    }

    snapshot = build_storage_snapshot(
        groups,
        telemetry,
        disk_usage=lambda _root: Usage(total=8_000, used=1_000, free=7_000),
    )

    device = snapshot["devices"][0]
    assert device["storage_layout"] == "Mirror"
    assert device["name"] == "D: ReFS mirror"
    assert device["bus_type"] == "SATA"
    assert device["raw_capacity_bytes"] == 16_000
    assert device["usable_capacity_bytes"] == 8_000


def test_configurable_thresholds_return_exact_alert_reasons() -> None:
    groups = [{"id": 6, "name": "Hot disk", "paths_a": [r"E:\Data"], "paths_b": []}]
    telemetry = {
        "e:": {
            "root": "E:\\",
            "disk_number": 4,
            "name": "Example SSD",
            "health_status": "Healthy",
            "temperature_c": 58,
            "wear_percent": 12,
        }
    }
    snapshot = build_storage_snapshot(
        groups,
        telemetry,
        thresholds={
            "storage_temperature_warning_c": 50,
            "storage_temperature_critical_c": 60,
            "storage_wear_warning_percent": 80,
            "storage_wear_critical_percent": 95,
            "storage_used_warning_percent": 90,
            "storage_used_critical_percent": 97,
            "storage_error_warning_count": 1,
        },
        disk_usage=lambda _root: Usage(total=100, used=20, free=80),
    )

    device = snapshot["devices"][0]
    assert device["alert_level"] == "warning"
    assert device["alerts"][0]["code"] == "temperature"
    assert "50 °C" in device["alerts"][0]["message"]
    assert snapshot["summary"]["health_alerts"] == 1
    assert snapshot["summary"]["warning_alerts"] == 1


def test_dashboard_cache_expires_and_invalidates_when_group_paths_change() -> None:
    calls = 0

    def telemetry_loader():
        nonlocal calls
        calls += 1
        return {}, []

    dashboard = StorageDashboard(
        ttl_seconds=3600,
        telemetry_loader=telemetry_loader,
        disk_usage=lambda _root: Usage(total=10, used=2, free=8),
    )
    groups = [{"id": 1, "name": "One", "paths_a": [r"C:\One"], "paths_b": []}]
    first = dashboard.snapshot(groups)
    second = dashboard.snapshot(groups)
    changed = dashboard.snapshot(
        [{"id": 1, "name": "One", "paths_a": [r"D:\One"], "paths_b": []}]
    )

    assert first is second
    assert changed is not second
    assert calls == 2
