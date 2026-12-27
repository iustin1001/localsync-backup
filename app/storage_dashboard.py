"""Storage telemetry for volumes referenced by synchronization groups."""

from __future__ import annotations

from collections.abc import Callable
import configparser
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import threading
import time
from typing import Any

from .windows_shell import powershell_path


DEFAULT_STORAGE_THRESHOLDS = {
    "storage_temperature_warning_c": 55,
    "storage_temperature_critical_c": 65,
    "storage_temperature_ssd_warning_c": 55,
    "storage_temperature_ssd_critical_c": 65,
    "storage_temperature_hdd_warning_c": 55,
    "storage_temperature_hdd_critical_c": 65,
    "storage_wear_warning_percent": 80,
    "storage_wear_critical_percent": 95,
    "storage_used_warning_percent": 90,
    "storage_used_critical_percent": 97,
    "storage_error_warning_count": 1,
}
_SEVERITY_RANK = {"healthy": 0, "warning": 1, "critical": 2}
_SMART_METRIC_FIELDS = (
    "power_on_hours",
    "power_cycle_count",
    "temperature_c",
    "wear_percent",
    "disk_errors_total",
    "read_errors_total",
    "write_errors_total",
)
# ATA attributes whose raw values are useful health/error counters.  Raw read
# and seek error rates (IDs 1 and 7) are deliberately excluded because some
# vendors encode large, non-error metadata in those fields.
_ATA_ERROR_ATTRIBUTE_IDS = {5, 10, 184, 187, 188, 196, 197, 198, 199}


POWERSHELL_STORAGE_QUERY = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$physicalDisks = @()
$virtualDisks = @()
$partitions = @()
$volumes = @()
$logicalLinks = @()
$physicalError = $null
$virtualError = $null
$partitionError = $null
$volumeError = $null
$associationError = $null
try { $physicalDisks = @(Get-PhysicalDisk) } catch { $physicalError = $_.Exception.Message }
try { $virtualDisks = @(Get-VirtualDisk) } catch { $virtualError = $_.Exception.Message }
try { $partitions = @(Get-Partition | Where-Object { $_.DriveLetter }) } catch { $partitionError = $_.Exception.Message }
try { $volumes = @(Get-Volume | Where-Object { $_.DriveLetter }) } catch { $volumeError = $_.Exception.Message }
try { $logicalLinks = @(Get-CimInstance Win32_LogicalDiskToPartition) } catch { $associationError = $_.Exception.Message }

function Get-PhysicalDiskRecord {
    param($PhysicalDisk)
    $reliability = $null
    $reliabilityError = $null
    try { $reliability = Get-StorageReliabilityCounter -PhysicalDisk $PhysicalDisk } catch { $reliabilityError = $_.Exception.Message }
    $hasReliabilityData = $reliability -and @(
        $reliability.Temperature,
        $reliability.Wear,
        $reliability.PowerOnHours,
        $reliability.ReadErrorsTotal,
        $reliability.WriteErrorsTotal,
        $reliability.StartStopCycleCount
    ).Where({ $null -ne $_ }).Count -gt 0
    return [ordered]@{
        id = if ($PhysicalDisk.UniqueId) { [string]$PhysicalDisk.UniqueId } else { [string]$PhysicalDisk.DeviceId }
        device_id = [string]$PhysicalDisk.DeviceId
        name = [string]$PhysicalDisk.FriendlyName
        serial = ([string]$PhysicalDisk.SerialNumber).Trim()
        size_bytes = if ($null -ne $PhysicalDisk.Size) { [int64]$PhysicalDisk.Size } else { $null }
        media_type = [string]$PhysicalDisk.MediaType
        bus_type = [string]$PhysicalDisk.BusType
        health_status = [string]$PhysicalDisk.HealthStatus
        operational_status = [string]($PhysicalDisk.OperationalStatus -join ', ')
        usage = [string]$PhysicalDisk.Usage
        firmware_version = ([string]$PhysicalDisk.FirmwareVersion).Trim()
        physical_location = [string]$PhysicalDisk.PhysicalLocation
        temperature_c = if ($reliability -and $null -ne $reliability.Temperature) { [int]$reliability.Temperature } else { $null }
        wear_percent = if ($reliability -and $null -ne $reliability.Wear) { [int]$reliability.Wear } else { $null }
        power_on_hours = if ($reliability -and $null -ne $reliability.PowerOnHours) { [int64]$reliability.PowerOnHours } else { $null }
        power_cycle_count = $null
        start_stop_cycle_count = if ($reliability -and $null -ne $reliability.StartStopCycleCount) { [int64]$reliability.StartStopCycleCount } else { $null }
        smart_source = if ($hasReliabilityData) { 'Windows storage' } else { $null }
        smart_updated_at = $null
        reliability_error = $reliabilityError
        disk_errors_total = $null
        read_errors_total = if ($reliability -and $null -ne $reliability.ReadErrorsTotal) { [int64]$reliability.ReadErrorsTotal } else { $null }
        write_errors_total = if ($reliability -and $null -ne $reliability.WriteErrorsTotal) { [int64]$reliability.WriteErrorsTotal } else { $null }
    }
}

$results = @()
foreach ($volume in $volumes) {
    $partition = $partitions | Where-Object { $_.DriveLetter -eq $volume.DriveLetter } | Select-Object -First 1
    $disk = $null
    $physical = $null
    $virtualDisk = $null
    $linkedDiskNumbers = @()
    $memberDisks = @()
    $memberRecords = @()
    if ($partition) {
        try { $disk = Get-Disk -Number $partition.DiskNumber } catch {}
    }
    $driveId = ([string]$volume.DriveLetter).ToUpperInvariant() + ':'
    foreach ($link in ($logicalLinks | Where-Object { $_.Dependent.DeviceID -eq $driveId })) {
        $partitionDevice = [string]$link.Antecedent.DeviceID
        if ($partitionDevice -match 'Disk #(\d+)') {
            $linkedDiskNumbers += [int]$Matches[1]
        }
    }
    $linkedDiskNumbers = @($linkedDiskNumbers | Select-Object -Unique)
    if ($disk) {
        foreach ($candidateVirtualDisk in $virtualDisks) {
            $associatedDisks = @()
            try { $associatedDisks = @($candidateVirtualDisk | Get-Disk) } catch {}
            if ($associatedDisks | Where-Object { $_.Number -eq $disk.Number }) {
                $virtualDisk = $candidateVirtualDisk
                break
            }
        }
    }
    if ($virtualDisk) {
        try { $memberDisks = @($virtualDisk | Get-PhysicalDisk) } catch {}
    } elseif ($linkedDiskNumbers.Count -gt 0) {
        $memberDisks = @(
            $physicalDisks | Where-Object {
                $linkedDiskNumbers -contains [int]$_.DeviceId
            }
        )
    } elseif ($disk) {
        $physical = $physicalDisks |
            Where-Object {
                ([string]$_.DeviceId -eq [string]$disk.Number) -or
                (($_.FriendlyName -eq $disk.FriendlyName) -and ($_.Size -eq $disk.Size))
            } |
            Select-Object -First 1
        if ($physical) { $memberDisks = @($physical) }
    }
    foreach ($memberDisk in $memberDisks) {
        $memberRecords += Get-PhysicalDiskRecord -PhysicalDisk $memberDisk
    }
    $isMultiDisk = [bool]$virtualDisk -or ($memberDisks.Count -gt 1)
    $storageId = if ($virtualDisk -and $virtualDisk.UniqueId) {
        [string]$virtualDisk.UniqueId
    } elseif ($isMultiDisk -and $volume.UniqueId) {
        [string]$volume.UniqueId
    } else {
        $null
    }
    $physical = $memberDisks | Select-Object -First 1
    $results += [ordered]@{
        root = ([string]$volume.DriveLetter).ToUpperInvariant() + ':\'
        storage_id = $storageId
        is_virtual = $isMultiDisk
        storage_layout = if ($virtualDisk) { [string]$virtualDisk.ResiliencySettingName } else { $null }
        provisioning_type = if ($virtualDisk) { [string]$virtualDisk.ProvisioningType } else { $null }
        number_of_columns = if ($virtualDisk -and $null -ne $virtualDisk.NumberOfColumns) { [int]$virtualDisk.NumberOfColumns } else { $null }
        interleave_bytes = if ($virtualDisk -and $null -ne $virtualDisk.Interleave) { [int64]$virtualDisk.Interleave } else { $null }
        disk_number = if (-not $isMultiDisk -and $disk) { [int]$disk.Number } elseif (-not $isMultiDisk -and $linkedDiskNumbers.Count -eq 1) { [int]$linkedDiskNumbers[0] } else { $null }
        disk_size_bytes = if ($virtualDisk) { [int64]$virtualDisk.Size } elseif ($volume) { [int64]$volume.Size } elseif ($disk) { [int64]$disk.Size } else { $null }
        name = if ($virtualDisk) { [string]$virtualDisk.FriendlyName } elseif ($isMultiDisk) { $driveId + ' multi-disk volume' } elseif ($disk) { [string]$disk.FriendlyName } elseif ($physical) { [string]$physical.FriendlyName } else { $null }
        serial = if (-not $isMultiDisk -and $disk) { ([string]$disk.SerialNumber).Trim() } elseif (-not $isMultiDisk -and $physical) { ([string]$physical.SerialNumber).Trim() } else { $null }
        media_type = if ($physical) { [string]$physical.MediaType } else { $null }
        bus_type = if (-not $isMultiDisk -and $disk) { [string]$disk.BusType } elseif (-not $isMultiDisk -and $physical) { [string]$physical.BusType } else { $null }
        health_status = if ($virtualDisk) { [string]$virtualDisk.HealthStatus } elseif ($isMultiDisk -and $volume) { [string]$volume.HealthStatus } elseif ($physical) { [string]$physical.HealthStatus } elseif ($disk) { [string]$disk.HealthStatus } else { $null }
        operational_status = if ($virtualDisk) { [string]($virtualDisk.OperationalStatus -join ', ') } elseif ($isMultiDisk -and $volume) { [string]$volume.HealthStatus } elseif ($disk) { [string]($disk.OperationalStatus -join ', ') } elseif ($physical) { [string]($physical.OperationalStatus -join ', ') } else { $null }
        filesystem = if ($volume) { [string]$volume.FileSystem } else { $null }
        label = if ($volume) { [string]$volume.FileSystemLabel } else { $null }
        volume_health_status = if ($volume) { [string]$volume.HealthStatus } else { $null }
        physical_disks = @($memberRecords)
    }
}
$response = [ordered]@{
    items = $results
    partition_error = $partitionError
    volume_error = $volumeError
    association_error = $associationError
    physical_error = $physicalError
    virtual_error = $virtualError
}
ConvertTo-Json -InputObject $response -Compress -Depth 7
"""


def _first_smart_number(containers: list[dict[str, Any]], *keys: str) -> int | None:
    for container in containers:
        for key in keys:
            value = container.get(key)
            if value is None or isinstance(value, (dict, list)):
                continue
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            if number >= 0:
                return number
    return None


def _nested_mapping(container: dict[str, Any], key: str) -> dict[str, Any]:
    value = container.get(key)
    return value if isinstance(value, dict) else {}


def _ata_attribute_raw_number(attribute: dict[str, Any]) -> int | None:
    raw = _nested_mapping(attribute, "raw")
    raw_text = str(raw.get("string") or "").strip()
    if raw_text:
        try:
            value = int(raw_text.split()[0], 0)
        except ValueError:
            pass
        else:
            return value if value >= 0 else None
    return _first_smart_number([raw], "value")


def _smartctl_error_metrics(payload: dict[str, Any]) -> dict[str, Any]:
    """Return comparable error totals while preserving protocol semantics."""

    nvme = _nested_mapping(payload, "nvme_smart_health_information_log")
    media_errors = _first_smart_number([nvme], "media_errors")
    if media_errors is not None:
        return {
            "disk_errors_total": media_errors,
            "read_errors_total": None,
            "write_errors_total": None,
            "disk_error_source": "NVMe media/data integrity errors",
        }

    scsi = _nested_mapping(payload, "scsi_error_counter_log")
    scsi_read = _first_smart_number(
        [_nested_mapping(scsi, "read")], "total_uncorrected_errors"
    )
    scsi_write = _first_smart_number(
        [_nested_mapping(scsi, "write")], "total_uncorrected_errors"
    )
    if scsi_read is not None or scsi_write is not None:
        return {
            "disk_errors_total": (scsi_read or 0) + (scsi_write or 0),
            "read_errors_total": scsi_read,
            "write_errors_total": scsi_write,
            "disk_error_source": "SCSI uncorrected errors",
        }

    ata_log = _nested_mapping(payload, "ata_smart_error_log")
    extended_count = _first_smart_number(
        [_nested_mapping(ata_log, "extended")], "count"
    )
    summary_count = _first_smart_number(
        [_nested_mapping(ata_log, "summary")], "count"
    )
    ata_error_count = extended_count if extended_count is not None else summary_count
    if ata_error_count is not None:
        return {
            "disk_errors_total": ata_error_count,
            "read_errors_total": None,
            "write_errors_total": None,
            "disk_error_source": "ATA SMART error log",
        }

    attributes = _nested_mapping(payload, "ata_smart_attributes").get("table")
    attributes = attributes if isinstance(attributes, list) else []
    health_counters: list[int] = []
    for attribute in attributes:
        if not isinstance(attribute, dict):
            continue
        try:
            attribute_id = int(attribute.get("id"))
        except (TypeError, ValueError):
            continue
        if attribute_id not in _ATA_ERROR_ATTRIBUTE_IDS:
            continue
        value = _ata_attribute_raw_number(attribute)
        if value is not None:
            health_counters.append(value)
    if health_counters:
        return {
            "disk_errors_total": sum(health_counters),
            "read_errors_total": None,
            "write_errors_total": None,
            "disk_error_source": "ATA SMART health counters",
        }

    return {
        "disk_errors_total": None,
        "read_errors_total": None,
        "write_errors_total": None,
        "disk_error_source": None,
    }


def _parse_smartctl_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize the useful ATA/NVMe fields from smartctl JSON output."""

    nvme = payload.get("nvme_smart_health_information_log")
    nvme = nvme if isinstance(nvme, dict) else {}
    containers = [payload, nvme]
    power_time = payload.get("power_on_time")
    power_time = power_time if isinstance(power_time, dict) else {}
    temperature = payload.get("temperature")
    temperature = temperature if isinstance(temperature, dict) else {}

    return {
        "power_on_hours": _first_smart_number(
            [power_time, *containers], "hours", "power_on_hours"
        ),
        "power_cycle_count": _first_smart_number(
            containers, "power_cycle_count", "power_cycles"
        ),
        "temperature_c": _first_smart_number(
            [temperature, *containers], "current", "temperature"
        ),
        "wear_percent": _first_smart_number(
            containers, "percentage_used", "percent_used"
        ),
        **_smartctl_error_metrics(payload),
        "smart_source": "smartctl",
        "smart_updated_at": None,
        "smart_model": str(payload.get("model_name") or "").strip() or None,
        "smart_serial": str(payload.get("serial_number") or "").strip() or None,
        "smart_device": str(_nested_mapping(payload, "device").get("name") or "").strip()
        or None,
    }


def _find_smartctl() -> str | None:
    configured = str(os.environ.get("LOCALSYNC_SMARTCTL_PATH") or "").strip().strip('"')
    if configured and Path(configured).is_file():
        return configured
    executable = shutil.which("smartctl.exe") or shutil.which("smartctl")
    if executable:
        return executable
    project_root = Path(__file__).resolve().parent.parent
    candidates: list[Path] = [project_root / "tools" / "smartctl.exe"]
    for variable in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(variable)
        if base:
            candidates.extend(
                [
                    Path(base) / "smartmontools" / "bin" / "smartctl.exe",
                    Path(base) / "smartmontools" / "smartctl.exe",
                ]
            )
    return next((str(path) for path in candidates if path.is_file()), None)


def _read_smartctl_record(executable: str, device_id: str) -> dict[str, Any] | None:
    if not device_id.isdigit():
        return None
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [executable, "--all", "--json", f"/dev/pd{device_id}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=False,
            creationflags=creation_flags,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    try:
        payload = json.loads(result.stdout.strip() or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or not payload:
        return None
    record = _parse_smartctl_payload(payload)
    return record if any(record.get(key) is not None for key in _SMART_METRIC_FIELDS) else None


def _crystaldiskinfo_install_locations() -> list[Path]:
    if os.name != "nt":
        return []
    locations: list[Path] = []
    try:
        import winreg

        registry_roots = [
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        ]
        for hive, key_name in registry_roots:
            try:
                with winreg.OpenKey(hive, key_name) as uninstall_key:
                    index = 0
                    while True:
                        try:
                            child_name = winreg.EnumKey(uninstall_key, index)
                        except OSError:
                            break
                        index += 1
                        try:
                            with winreg.OpenKey(uninstall_key, child_name) as child:
                                display_name = str(winreg.QueryValueEx(child, "DisplayName")[0])
                                if "crystaldiskinfo" not in display_name.casefold():
                                    continue
                                install_location = str(winreg.QueryValueEx(child, "InstallLocation")[0]).strip()
                                if install_location:
                                    locations.append(Path(install_location))
                        except OSError:
                            continue
            except OSError:
                continue
    except (ImportError, OSError):
        pass
    program_files = os.environ.get("ProgramFiles")
    if program_files:
        locations.append(Path(program_files) / "CrystalDiskInfo")
    unique: list[Path] = []
    for location in locations:
        if location not in unique:
            unique.append(location)
    return unique


def _unquote_ini_value(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().strip('"').strip()
    return cleaned or None


def _read_crystaldiskinfo_records(smart_roots: list[Path] | None = None) -> list[dict[str, Any]]:
    if smart_roots is None:
        smart_roots = [location / "Smart" for location in _crystaldiskinfo_install_locations()]
    records: list[dict[str, Any]] = []
    for smart_root in smart_roots:
        if not smart_root.is_dir():
            continue
        try:
            ini_paths = list(smart_root.glob("*/Smart.ini"))
        except OSError:
            continue
        for ini_path in ini_paths:
            parser = configparser.RawConfigParser(interpolation=None, strict=False)
            parser.optionxform = str
            try:
                content = ini_path.read_text(encoding="utf-8-sig", errors="replace")
                parser.read_string(content)
            except (OSError, configparser.Error):
                continue
            identity = ini_path.parent.name
            section_name = identity if parser.has_section(identity) else None
            if section_name is None:
                candidates = [
                    section
                    for section in parser.sections()
                    if section != "PC" and not section.endswith(("FIRST", "THRESHOLD"))
                ]
                if len(candidates) == 1:
                    section_name = candidates[0]
            if section_name is None:
                continue
            section = parser[section_name]

            def ini_number(key: str) -> int | None:
                value = _unquote_ini_value(section.get(key))
                try:
                    number = int(value) if value is not None else None
                except ValueError:
                    return None
                return number if number is not None and number >= 0 else None

            life_remaining = ini_number("Life")
            records.append(
                {
                    "identity": identity,
                    "power_on_hours": ini_number("PowerOnHours"),
                    "power_cycle_count": ini_number("PowerOnCount"),
                    "temperature_c": ini_number("Temperature"),
                    "wear_percent": 100 - life_remaining if life_remaining is not None else None,
                    "smart_source": "CrystalDiskInfo history",
                    "smart_updated_at": _unquote_ini_value(section.get("Date")),
                }
            )
    return records


def _identity_token(value: Any) -> str:
    return "".join(character for character in str(value or "").casefold() if character.isalnum())


def _usable_serial_token(value: Any) -> str:
    token = _identity_token(value)
    if len(token) < 4 or token in {"unknown", "none", "notreported"}:
        return ""
    if len(set(token)) == 1 or set(token) <= {"f", "0"}:
        return ""
    return token


def _match_crystaldiskinfo_record(
    member: dict[str, Any], records: list[dict[str, Any]]
) -> dict[str, Any] | None:
    model = _identity_token(member.get("name"))
    serial = _usable_serial_token(member.get("serial"))
    candidates = [record for record in records if _identity_token(record["identity"]).startswith(model)]
    if serial:
        serial_matches = [
            record for record in candidates if _identity_token(record["identity"]).endswith(serial)
        ]
        if len(serial_matches) == 1:
            return serial_matches[0]
    return candidates[0] if len(candidates) == 1 else None


def _apply_smart_fallback(member: dict[str, Any], record: dict[str, Any] | None) -> bool:
    if not record:
        return False
    changed = False
    for field in _SMART_METRIC_FIELDS:
        if member.get(field) is None and record.get(field) is not None:
            member[field] = record[field]
            changed = True
    if member.get("disk_error_source") is None and record.get("disk_error_source"):
        member["disk_error_source"] = record["disk_error_source"]
    if changed:
        member["smart_source"] = record.get("smart_source")
        member["smart_updated_at"] = record.get("smart_updated_at")
    return changed


def _smartctl_record_matches_member(
    member: dict[str, Any], record: dict[str, Any] | None
) -> bool:
    if not record:
        return False
    member_serial = _usable_serial_token(member.get("serial"))
    record_serial = _usable_serial_token(record.get("smart_serial"))
    if member_serial and record_serial and member_serial != record_serial:
        return False
    member_model = _identity_token(member.get("name"))
    record_model = _identity_token(record.get("smart_model"))
    if member_model and record_model and member_model != record_model:
        return False
    return bool(
        (member_serial and record_serial)
        or (member_model and record_model)
        or (not record_serial and not record_model)
    )


def _smart_metrics_complete(member: dict[str, Any]) -> bool:
    base_complete = all(
        member.get(field) is not None
        for field in ("power_on_hours", "power_cycle_count", "temperature_c")
    )
    errors_complete = member.get("disk_errors_total") is not None or any(
        member.get(field) is not None
        for field in ("read_errors_total", "write_errors_total")
    )
    wear_complete = (
        str(member.get("media_type") or "").upper() != "SSD"
        or member.get("wear_percent") is not None
    )
    return base_complete and errors_complete and wear_complete


def _enrich_smart_telemetry(telemetry: dict[str, dict[str, Any]]) -> None:
    members: list[dict[str, Any]] = []
    seen_objects: set[int] = set()
    for item in telemetry.values():
        for member in item.get("physical_disks") or []:
            if isinstance(member, dict) and id(member) not in seen_objects:
                seen_objects.add(id(member))
                members.append(member)

    smartctl = _find_smartctl()
    smartctl_cache: dict[str, dict[str, Any] | None] = {}
    unresolved: list[dict[str, Any]] = []
    for member in members:
        if _smart_metrics_complete(member):
            continue
        device_id = str(member.get("device_id") or "")
        if smartctl and device_id:
            if device_id not in smartctl_cache:
                smartctl_cache[device_id] = _read_smartctl_record(smartctl, device_id)
            record = smartctl_cache[device_id]
            if _smartctl_record_matches_member(member, record):
                _apply_smart_fallback(member, record)
        if not _smart_metrics_complete(member):
            unresolved.append(member)

    if unresolved:
        crystal_records = _read_crystaldiskinfo_records()
        for member in unresolved:
            _apply_smart_fallback(member, _match_crystaldiskinfo_record(member, crystal_records))


def describe_smart_provider() -> str:
    """Return a concise preflight description of the available SMART source."""

    smartctl = _find_smartctl()
    if smartctl:
        return f"direct smartctl telemetry is ready ({smartctl})"
    crystal_records = _read_crystaldiskinfo_records()
    if crystal_records:
        return (
            f"CrystalDiskInfo history fallback is ready for {len(crystal_records)} disk(s); "
            "install smartmontools for direct SMART reads"
        )
    return "Windows counters only; install smartmontools and add smartctl.exe to PATH for direct SMART reads"


def volume_root(path_text: str) -> str | None:
    """Return a stable drive or UNC root for an absolute group path."""

    value = path_text.strip()
    if not value:
        return None
    windows_anchor = PureWindowsPath(value).anchor
    if windows_anchor:
        if len(windows_anchor) >= 2 and windows_anchor[1] == ":":
            return f"{windows_anchor[0].upper()}:\\"
        return windows_anchor.rstrip("\\/") + "\\"
    anchor = Path(value).anchor
    return anchor or None


def _root_key(root: str) -> str:
    return root.replace("/", "\\").rstrip("\\").casefold()


def _load_windows_telemetry() -> tuple[dict[str, dict[str, Any]], list[str]]:
    if os.name != "nt":
        return {}, ["Physical disk health and temperature are available only on Windows."]
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [
                powershell_path(),
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                POWERSHELL_STORAGE_QUERY,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=12,
            check=False,
            creationflags=creation_flags,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {}, [f"Windows disk telemetry could not be read: {exc}"]
    if result.returncode != 0:
        message = result.stderr.strip() or "PowerShell returned an error."
        return {}, [f"Windows disk telemetry could not be read: {message}"]
    try:
        decoded = json.loads(result.stdout.strip() or "[]")
    except json.JSONDecodeError:
        return {}, ["Windows disk telemetry returned an unreadable response."]
    warnings: list[str] = []
    if isinstance(decoded, dict) and "items" in decoded:
        items = decoded.get("items") or []
        if decoded.get("partition_error"):
            message = str(decoded["partition_error"]).strip()
            warnings.append(
                "Windows denied access to volume-to-disk metadata."
                if "access denied" in message.casefold()
                else f"Windows volume-to-disk mapping is unavailable: {message}"
            )
        if decoded.get("volume_error"):
            message = str(decoded["volume_error"]).strip()
            warnings.append(
                "Windows denied access to volume metadata."
                if "access denied" in message.casefold()
                else f"Windows volume metadata is unavailable: {message}"
            )
        if decoded.get("association_error"):
            message = str(decoded["association_error"]).strip()
            warnings.append(
                "Windows denied access to dynamic-disk and mirror membership."
                if "access denied" in message.casefold()
                else f"Dynamic-disk and mirror membership is unavailable: {message}"
            )
        if decoded.get("physical_error"):
            message = str(decoded["physical_error"]).strip()
            warnings.append(
                "Windows denied access to physical health and temperature data."
                if "access denied" in message.casefold()
                else f"Physical health and temperature are unavailable: {message}"
            )
        if decoded.get("virtual_error"):
            message = str(decoded["virtual_error"]).strip()
            warning = (
                "Windows denied access to Storage Spaces and mirror topology."
                if "access denied" in message.casefold()
                else f"Storage Spaces and mirror topology are unavailable: {message}"
            )
            if warning not in warnings:
                warnings.append(warning)
    else:
        items = decoded if isinstance(decoded, list) else [decoded]
    telemetry: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict) or not item.get("root"):
            continue
        key = _root_key(str(item["root"]))
        raw_members = item.get("physical_disks") or []
        item["physical_disks"] = raw_members if isinstance(raw_members, list) else [raw_members]
        if key not in telemetry:
            telemetry[key] = item
            continue

        # Dynamic-disk mirrors can expose more than one partition record for
        # the same drive letter. Treat that as one logical multi-disk volume.
        existing = telemetry[key]
        existing["is_virtual"] = True
        existing["storage_id"] = existing.get("storage_id") or f"volume:{key}"
        existing["storage_layout"] = existing.get("storage_layout") or "Multi-disk volume"
        existing["disk_number"] = None
        known_member_ids = {
            str(member.get("id") or member.get("serial") or member.get("device_id"))
            for member in existing.get("physical_disks", [])
        }
        for member in item["physical_disks"]:
            member_id = str(member.get("id") or member.get("serial") or member.get("device_id"))
            if member_id not in known_member_ids:
                existing.setdefault("physical_disks", []).append(member)
                known_member_ids.add(member_id)
    _enrich_smart_telemetry(telemetry)
    unresolved_members: list[dict[str, Any]] = []
    seen_member_ids: set[int] = set()
    for item in telemetry.values():
        for member in item.get("physical_disks") or []:
            if (
                isinstance(member, dict)
                and id(member) not in seen_member_ids
                and not _smart_metrics_complete(member)
            ):
                seen_member_ids.add(id(member))
                unresolved_members.append(member)
    if unresolved_members:
        access_denied = any(
            "access" in str(member.get("reliability_error") or "").casefold()
            and "denied" in str(member.get("reliability_error") or "").casefold()
            for member in unresolved_members
        )
        if access_denied:
            warnings.append(
                "Windows denied access to built-in SMART reliability counters for "
                f"{len(unresolved_members)} disk(s). Install smartmontools for direct reads "
                "without elevating the LocalSync server."
            )
        else:
            warnings.append(
                f"Complete SMART telemetry is unavailable for {len(unresolved_members)} disk(s); "
                "the drive or storage controller may not expose every counter."
            )
    return telemetry, warnings


def _media_type(value: Any, bus_type: Any, root: str) -> str:
    normalized = str(value or "").strip().upper()
    if normalized in {"SSD", "HDD"}:
        return normalized
    if str(bus_type or "").strip().upper() == "NVME":
        return "SSD"
    if root.startswith("\\\\"):
        return "Network"
    return "Unknown"


def _safe_number(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _physical_disk_record(member: dict[str, Any], index: int, root: str) -> dict[str, Any]:
    """Normalize one physical member returned by Windows Storage cmdlets."""

    member_id = member.get("id") or member.get("serial") or member.get("device_id") or f"{root}-{index}"
    return {
        "id": str(member_id),
        "device_id": str(member.get("device_id") or "") or None,
        "name": str(member.get("name") or f"Physical disk {index + 1}"),
        "serial": str(member.get("serial") or "").strip() or None,
        "size_bytes": _safe_number(member.get("size_bytes")),
        "media_type": _media_type(member.get("media_type"), member.get("bus_type"), root),
        "bus_type": str(member.get("bus_type") or "Unknown"),
        "health_status": str(member.get("health_status") or "Unknown"),
        "operational_status": str(member.get("operational_status") or "Unknown"),
        "usage": str(member.get("usage") or "Unknown"),
        "firmware_version": str(member.get("firmware_version") or "").strip() or None,
        "physical_location": str(member.get("physical_location") or "").strip() or None,
        "temperature_c": _safe_number(member.get("temperature_c")),
        "wear_percent": _safe_number(member.get("wear_percent")),
        "power_on_hours": _safe_number(member.get("power_on_hours")),
        "power_cycle_count": _safe_number(member.get("power_cycle_count")),
        "start_stop_cycle_count": _safe_number(member.get("start_stop_cycle_count")),
        "smart_source": str(member.get("smart_source") or "").strip() or None,
        "smart_updated_at": str(member.get("smart_updated_at") or "").strip() or None,
        "disk_errors_total": _safe_number(member.get("disk_errors_total")),
        "disk_error_source": str(member.get("disk_error_source") or "").strip() or None,
        "read_errors_total": _safe_number(member.get("read_errors_total")),
        "write_errors_total": _safe_number(member.get("write_errors_total")),
        "reliability_error": str(member.get("reliability_error") or "").strip() or None,
    }


def storage_thresholds(settings: dict[str, Any] | None = None) -> dict[str, int]:
    source = settings or {}
    thresholds = {
        key: _safe_number(source.get(key)) or default
        for key, default in DEFAULT_STORAGE_THRESHOLDS.items()
    }
    # Settings created before per-type temperatures existed may not contain
    # the new keys.  In that case, inherit the configured global values rather
    # than silently reverting an administrator's custom thresholds.
    for media_type in ("ssd", "hdd"):
        for severity in ("warning", "critical"):
            key = f"storage_temperature_{media_type}_{severity}_c"
            if _safe_number(source.get(key)) is None:
                thresholds[key] = thresholds[f"storage_temperature_{severity}_c"]
    return thresholds


def _temperature_thresholds_for(
    item: dict[str, Any], thresholds: dict[str, int]
) -> tuple[int, int, str]:
    media_type = _media_type(item.get("media_type"), item.get("bus_type"), "")
    if media_type == "SSD":
        return (
            thresholds["storage_temperature_ssd_warning_c"],
            thresholds["storage_temperature_ssd_critical_c"],
            "SSD",
        )
    if media_type == "HDD":
        return (
            thresholds["storage_temperature_hdd_warning_c"],
            thresholds["storage_temperature_hdd_critical_c"],
            "HDD",
        )
    return (
        thresholds["storage_temperature_warning_c"],
        thresholds["storage_temperature_critical_c"],
        "other-disk",
    )


def _alert_level(alerts: list[dict[str, Any]]) -> str:
    return max(
        (str(alert["severity"]) for alert in alerts),
        key=lambda severity: _SEVERITY_RANK.get(severity, 0),
        default="healthy",
    )


def _reported_disk_errors(item: dict[str, Any]) -> int | None:
    direct_total = _safe_number(item.get("disk_errors_total"))
    if direct_total is not None:
        return direct_total
    read_errors = _safe_number(item.get("read_errors_total"))
    write_errors = _safe_number(item.get("write_errors_total"))
    if read_errors is None and write_errors is None:
        return None
    return (read_errors or 0) + (write_errors or 0)


def _evaluate_storage_alerts(
    item: dict[str, Any],
    thresholds: dict[str, int],
    *,
    include_capacity: bool = False,
    include_hardware_metrics: bool = True,
) -> list[dict[str, Any]]:
    alerts: list[dict[str, Any]] = []

    def add(code: str, severity: str, message: str, value: int | float | None = None) -> None:
        alerts.append({"code": code, "severity": severity, "message": message, "value": value})

    health = str(item.get("health_status") or "Unknown").strip()
    if health.casefold() not in {"healthy", "unknown", "ok"}:
        add("health", "critical", f"Hardware health is reported as {health}.")
    if item.get("available") is False:
        add("unavailable", "critical", "The volume is unavailable to LocalSync.")

    if include_hardware_metrics:
        temperature = item.get("temperature_c")
        if temperature is not None:
            temperature_warning, temperature_critical, temperature_type = (
                _temperature_thresholds_for(item, thresholds)
            )
            if temperature >= temperature_critical:
                add(
                    "temperature",
                    "critical",
                    f"Temperature {temperature} °C reached the {temperature_type} critical threshold of {temperature_critical} °C.",
                    temperature,
                )
            elif temperature >= temperature_warning:
                add(
                    "temperature",
                    "warning",
                    f"Temperature {temperature} °C reached the {temperature_type} warning threshold of {temperature_warning} °C.",
                    temperature,
                )

        wear = item.get("wear_percent")
        if wear is not None:
            if wear >= thresholds["storage_wear_critical_percent"]:
                add(
                    "wear",
                    "critical",
                    f"SSD wear {wear}% reached the critical threshold of {thresholds['storage_wear_critical_percent']}%.",
                    wear,
                )
            elif wear >= thresholds["storage_wear_warning_percent"]:
                add(
                    "wear",
                    "warning",
                    f"SSD wear {wear}% reached the warning threshold of {thresholds['storage_wear_warning_percent']}%.",
                    wear,
                )

        error_count = _reported_disk_errors(item)
        if error_count is not None and error_count >= thresholds["storage_error_warning_count"]:
            add(
                "errors",
                "critical",
                f"The disk reports {error_count} read/write error(s); the configured threshold is {thresholds['storage_error_warning_count']}.",
                error_count,
            )

    if include_capacity and item.get("available") is not False:
        percent_used = item.get("percent_used")
        if percent_used is not None:
            if percent_used >= thresholds["storage_used_critical_percent"]:
                add(
                    "capacity",
                    "critical",
                    f"Used space {percent_used}% reached the critical threshold of {thresholds['storage_used_critical_percent']}%.",
                    percent_used,
                )
            elif percent_used >= thresholds["storage_used_warning_percent"]:
                add(
                    "capacity",
                    "warning",
                    f"Used space {percent_used}% reached the warning threshold of {thresholds['storage_used_warning_percent']}%.",
                    percent_used,
                )
    return alerts


def build_storage_snapshot(
    groups: list[dict[str, Any]],
    telemetry: dict[str, dict[str, Any]],
    *,
    telemetry_warnings: list[str] | None = None,
    thresholds: dict[str, Any] | None = None,
    disk_usage: Callable[[str], Any] = shutil.disk_usage,
    generated_at: float | None = None,
) -> dict[str, Any]:
    """Combine group paths, volume capacity, and optional physical telemetry."""

    active_thresholds = storage_thresholds(thresholds)
    roots: dict[str, dict[str, Any]] = {}
    for group in groups:
        for path_text in [*group.get("paths_a", []), *group.get("paths_b", [])]:
            root = volume_root(path_text)
            if root is None:
                continue
            root_record = roots.setdefault(root, {"groups": {}})
            group_record = root_record["groups"].setdefault(
                int(group["id"]),
                {"id": int(group["id"]), "name": str(group["name"]), "paths": []},
            )
            if path_text not in group_record["paths"]:
                group_record["paths"].append(path_text)

    device_records: dict[str, dict[str, Any]] = {}
    for root, root_record in roots.items():
        hardware = telemetry.get(_root_key(root), {})
        disk_number = _safe_number(hardware.get("disk_number"))
        storage_id = str(hardware.get("storage_id") or "").strip() or None
        is_virtual = bool(hardware.get("is_virtual") or storage_id)
        if is_virtual:
            device_key = f"storage:{(storage_id or _root_key(root)).casefold()}"
        else:
            device_key = f"disk:{disk_number}" if disk_number is not None else f"volume:{_root_key(root)}"
        raw_members = hardware.get("physical_disks") or []
        if not isinstance(raw_members, list):
            raw_members = [raw_members]
        normalized_members = [
            _physical_disk_record(member, index, root)
            for index, member in enumerate(raw_members)
            if isinstance(member, dict)
        ]
        device = device_records.setdefault(
            device_key,
            {
                "key": device_key,
                "storage_id": storage_id,
                "is_virtual": is_virtual,
                "storage_layout": hardware.get("storage_layout") or None,
                "provisioning_type": hardware.get("provisioning_type") or None,
                "number_of_columns": _safe_number(hardware.get("number_of_columns")),
                "interleave_bytes": _safe_number(hardware.get("interleave_bytes")),
                "disk_number": disk_number,
                "disk_size_bytes": _safe_number(hardware.get("disk_size_bytes")),
                "name": hardware.get("name") or ("Network storage" if root.startswith("\\\\") else root),
                "serial": hardware.get("serial") or None,
                "media_type": _media_type(hardware.get("media_type"), hardware.get("bus_type"), root),
                "bus_type": hardware.get("bus_type") or ("Network" if root.startswith("\\\\") else "Unknown"),
                "health_status": hardware.get("health_status") or hardware.get("volume_health_status") or "Unknown",
                "operational_status": hardware.get("operational_status") or "Unknown",
                "temperature_c": _safe_number(hardware.get("temperature_c")),
                "wear_percent": _safe_number(hardware.get("wear_percent")),
                "power_on_hours": _safe_number(hardware.get("power_on_hours")),
                "power_cycle_count": _safe_number(hardware.get("power_cycle_count")),
                "start_stop_cycle_count": _safe_number(hardware.get("start_stop_cycle_count")),
                "smart_source": hardware.get("smart_source") or None,
                "smart_updated_at": hardware.get("smart_updated_at") or None,
                "disk_errors_total": _safe_number(hardware.get("disk_errors_total")),
                "disk_error_source": hardware.get("disk_error_source") or None,
                "read_errors_total": _safe_number(hardware.get("read_errors_total")),
                "write_errors_total": _safe_number(hardware.get("write_errors_total")),
                "physical_disks": {},
                "volumes": [],
                "groups": {},
                "errors": [],
            },
        )
        for member in normalized_members:
            device["physical_disks"].setdefault(member["id"], member)
        try:
            usage = disk_usage(root)
            total_bytes = int(usage.total)
            free_bytes = int(usage.free)
            used_bytes = int(usage.used)
            percent_used = round((used_bytes / total_bytes) * 100, 1) if total_bytes else 0.0
            capacity_error = None
        except OSError as exc:
            total_bytes = used_bytes = free_bytes = 0
            percent_used = 0.0
            capacity_error = str(exc)
            device["errors"].append(f"{root}: {exc}")
        device["volumes"].append(
            {
                "root": root,
                "label": hardware.get("label") or None,
                "filesystem": hardware.get("filesystem") or None,
                "health_status": hardware.get("volume_health_status") or "Unknown",
                "available": capacity_error is None,
                "total_bytes": total_bytes,
                "used_bytes": used_bytes,
                "free_bytes": free_bytes,
                "percent_used": percent_used,
                "error": capacity_error,
            }
        )
        for group_id, group_record in root_record["groups"].items():
            saved_group = device["groups"].setdefault(
                group_id,
                {"id": group_id, "name": group_record["name"], "paths": []},
            )
            for path_text in group_record["paths"]:
                if path_text not in saved_group["paths"]:
                    saved_group["paths"].append(path_text)

    devices: list[dict[str, Any]] = []
    for device in device_records.values():
        physical_disks = sorted(
            device.pop("physical_disks").values(),
            key=lambda item: (item["name"].casefold(), str(item.get("serial") or "")),
        )
        temperatures = [item["temperature_c"] for item in physical_disks if item["temperature_c"] is not None]
        wear_values = [item["wear_percent"] for item in physical_disks if item["wear_percent"] is not None]
        power_hours = [item["power_on_hours"] for item in physical_disks if item["power_on_hours"] is not None]
        power_cycles = [item["power_cycle_count"] for item in physical_disks if item["power_cycle_count"] is not None]
        start_stop_cycles = [item["start_stop_cycle_count"] for item in physical_disks if item["start_stop_cycle_count"] is not None]
        disk_errors = [item["disk_errors_total"] for item in physical_disks if item["disk_errors_total"] is not None]
        read_errors = [item["read_errors_total"] for item in physical_disks if item["read_errors_total"] is not None]
        write_errors = [item["write_errors_total"] for item in physical_disks if item["write_errors_total"] is not None]
        if temperatures:
            device["temperature_c"] = max(temperatures)
        if wear_values:
            device["wear_percent"] = max(wear_values)
        if power_hours:
            device["power_on_hours"] = max(power_hours)
        if power_cycles:
            device["power_cycle_count"] = max(power_cycles)
        if start_stop_cycles:
            device["start_stop_cycle_count"] = max(start_stop_cycles)
        if disk_errors:
            device["disk_errors_total"] = sum(disk_errors)
            error_sources = {
                item["disk_error_source"]
                for item in physical_disks
                if item["disk_errors_total"] is not None and item["disk_error_source"]
            }
            if error_sources:
                device["disk_error_source"] = (
                    next(iter(error_sources)) if len(error_sources) == 1 else "Multiple SMART counters"
                )
        smart_sources = sorted({item["smart_source"] for item in physical_disks if item["smart_source"]})
        if smart_sources:
            device["smart_source"] = smart_sources[0] if len(smart_sources) == 1 else "Multiple SMART sources"
        smart_updates = [item["smart_updated_at"] for item in physical_disks if item["smart_updated_at"]]
        if smart_updates:
            device["smart_updated_at"] = max(smart_updates)
        if read_errors:
            device["read_errors_total"] = sum(read_errors)
        if write_errors:
            device["write_errors_total"] = sum(write_errors)
        member_media_types = {item["media_type"] for item in physical_disks if item["media_type"] != "Unknown"}
        if len(member_media_types) == 1:
            device["media_type"] = next(iter(member_media_types))
        elif len(member_media_types) > 1:
            device["media_type"] = "Mixed"
        member_bus_types = {item["bus_type"] for item in physical_disks if item["bus_type"] != "Unknown"}
        if len(member_bus_types) == 1:
            device["bus_type"] = next(iter(member_bus_types))
        elif len(member_bus_types) > 1:
            device["bus_type"] = "Mixed"
        volumes = sorted(device.pop("volumes"), key=lambda item: item["root"].casefold())
        groups_for_device = sorted(device.pop("groups").values(), key=lambda item: item["name"].casefold())
        total_bytes = sum(item["total_bytes"] for item in volumes)
        used_bytes = sum(item["used_bytes"] for item in volumes)
        free_bytes = sum(item["free_bytes"] for item in volumes)
        available = any(item["available"] for item in volumes)
        percent_used = round((used_bytes / total_bytes) * 100, 1) if total_bytes else 0.0
        member_sizes = [item["size_bytes"] for item in physical_disks if item["size_bytes"]]
        raw_capacity_bytes = sum(member_sizes) if member_sizes else None
        logical_capacity = device["disk_size_bytes"] or total_bytes
        current_layout = str(device.get("storage_layout") or "").strip()
        if len(member_sizes) > 1 and current_layout.casefold() in {"", "multi-disk volume"}:
            smallest_member = min(member_sizes)
            ratio = logical_capacity / smallest_member if smallest_member else 0
            # Windows dynamic-disk mirrors are not returned by Get-VirtualDisk.
            # Two or more associated disks with roughly one member's usable
            # capacity are therefore the clearest non-destructive signal.
            if 0.7 <= ratio <= 1.05:
                device["storage_layout"] = "Mirror"
            else:
                device["storage_layout"] = "Multi-disk volume"
        redundancy_overhead_bytes = (
            max(0, raw_capacity_bytes - logical_capacity)
            if raw_capacity_bytes is not None and len(member_sizes) > 1
            else None
        )
        if (
            device.get("storage_layout") == "Mirror"
            and str(device.get("name") or "").endswith("multi-disk volume")
        ):
            filesystem = next((item["filesystem"] for item in volumes if item["filesystem"]), None)
            root_label = " + ".join(item["root"].rstrip("\\") for item in volumes)
            device["name"] = f"{root_label} {filesystem + ' ' if filesystem else ''}mirror"
        device.update(
            {
                "roots": [item["root"] for item in volumes],
                "volumes": volumes,
                "physical_disks": physical_disks,
                "physical_disk_count": len(physical_disks),
                "is_redundant": len(physical_disks) > 1 or bool(device["storage_layout"]),
                "raw_capacity_bytes": raw_capacity_bytes,
                "usable_capacity_bytes": logical_capacity,
                "redundancy_overhead_bytes": redundancy_overhead_bytes,
                "groups": [
                    {**item, "path_count": len(item["paths"])} for item in groups_for_device
                ],
                "path_count": sum(len(item["paths"]) for item in groups_for_device),
                "available": available,
                "total_bytes": total_bytes,
                "used_bytes": used_bytes,
                "free_bytes": free_bytes,
                "percent_used": percent_used,
            }
        )
        for member in physical_disks:
            member["alerts"] = _evaluate_storage_alerts(member, active_thresholds)
            member["alert_level"] = _alert_level(member["alerts"])
        device["own_alerts"] = _evaluate_storage_alerts(
            device,
            active_thresholds,
            include_capacity=True,
            include_hardware_metrics=not physical_disks,
        )
        device["own_alert_level"] = _alert_level(device["own_alerts"])
        device["alerts"] = list(device["own_alerts"])
        for member in physical_disks:
            member_label = f"Windows disk {member['device_id']}" if member.get("device_id") else member["name"]
            device["alerts"].extend(
                {**alert, "message": f"{member_label}: {alert['message']}"}
                for alert in member["alerts"]
            )
        device["alert_level"] = _alert_level(device["alerts"])
        devices.append(device)

    devices.sort(key=lambda item: (not item["available"], item["roots"][0].casefold()))
    max_temperature = max(
        (item["temperature_c"] for item in devices if item["temperature_c"] is not None),
        default=None,
    )
    alert_states = [
        level
        for device in devices
        for level in [
            device["own_alert_level"],
            *(member["alert_level"] for member in device["physical_disks"]),
        ]
        if level != "healthy"
    ]
    return {
        "generated_at": generated_at if generated_at is not None else time.time(),
        "devices": devices,
        "summary": {
            "device_count": len(devices),
            "physical_device_count": sum(
                item["physical_disk_count"] or 1 for item in devices
            ),
            "group_count": len(groups),
            "total_bytes": sum(item["total_bytes"] for item in devices),
            "used_bytes": sum(item["used_bytes"] for item in devices),
            "free_bytes": sum(item["free_bytes"] for item in devices),
            "temperatures_reported": sum(
                sum(member["temperature_c"] is not None for member in item["physical_disks"])
                if item["physical_disks"]
                else int(item["temperature_c"] is not None)
                for item in devices
            ),
            "max_temperature_c": max_temperature,
            "health_alerts": len(alert_states),
            "warning_alerts": sum(level == "warning" for level in alert_states),
            "critical_alerts": sum(level == "critical" for level in alert_states),
            "unavailable_devices": sum(not item["available"] for item in devices),
        },
        "thresholds": active_thresholds,
        "warnings": telemetry_warnings or [],
    }


class StorageDashboard:
    """Short-lived cache around comparatively expensive Windows storage queries."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 10,
        telemetry_loader: Callable[[], tuple[dict[str, dict[str, Any]], list[str]]] = _load_windows_telemetry,
        disk_usage: Callable[[str], Any] = shutil.disk_usage,
    ):
        self.ttl_seconds = ttl_seconds
        self.telemetry_loader = telemetry_loader
        self.disk_usage = disk_usage
        self._lock = threading.Lock()
        self._cached_at = 0.0
        self._cached_signature: tuple[Any, ...] | None = None
        self._cached_snapshot: dict[str, Any] | None = None

    @staticmethod
    def _signature(
        groups: list[dict[str, Any]], thresholds: dict[str, Any] | None = None
    ) -> tuple[Any, ...]:
        group_signature = tuple(
            (
                group["id"],
                group["name"],
                tuple(group.get("paths_a", [])),
                tuple(group.get("paths_b", [])),
            )
            for group in groups
        )
        threshold_signature = tuple(sorted(storage_thresholds(thresholds).items()))
        return group_signature, threshold_signature

    def snapshot(
        self,
        groups: list[dict[str, Any]],
        *,
        thresholds: dict[str, Any] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        now = time.time()
        signature = self._signature(groups, thresholds)
        with self._lock:
            if (
                not force
                and self._cached_snapshot is not None
                and self._cached_signature == signature
                and now - self._cached_at < self.ttl_seconds
            ):
                return self._cached_snapshot
            telemetry, warnings = self.telemetry_loader()
            snapshot = build_storage_snapshot(
                groups,
                telemetry,
                telemetry_warnings=warnings,
                thresholds=thresholds,
                disk_usage=self.disk_usage,
                generated_at=now,
            )
            self._cached_at = now
            self._cached_signature = signature
            self._cached_snapshot = snapshot
            return snapshot
