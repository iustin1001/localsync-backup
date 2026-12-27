import re
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WINDOWS_INSTALL = PROJECT_ROOT / "install" / "windows"
TASK_HELPER = WINDOWS_INSTALL / "LocalSync_task.ps1"
WRAPPERS = {
    action: WINDOWS_INSTALL / f"LocalSync_{action.lower()}.bat"
    for action in ("Enable", "Disable", "Restart", "Delete")
}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _continued_lines(text: str) -> str:
    """Flatten PowerShell/batch continuations without hiding token order."""
    return re.sub(r"\s+", " ", text.replace("`", " ").replace("^", " ")).strip()


def _braced_block(source: str, marker: str) -> str:
    start = source.index(marker)
    opening_brace = source.index("{", start + len(marker))
    depth = 0
    for index in range(opening_brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[opening_brace + 1 : index]
    raise AssertionError(f"Unclosed PowerShell block after {marker!r}")


def _function(source: str, name: str) -> str:
    return _braced_block(source, f"function {name}")


def _action(source: str, name: str) -> str:
    return _braced_block(source, f'    "{name}"')


def test_task_is_direct_elevated_interactive_logon_registration() -> None:
    source = _read(TASK_HELPER)
    registration = _continued_lines(_function(source, "Register-LocalSyncTask"))

    assert (
        "New-ScheduledTaskTrigger -AtLogOn -User $TargetUserSid" in registration
    )
    assert re.search(
        r"New-ScheduledTaskPrincipal "
        r"-UserId \$TargetUserSid "
        r"-LogonType Interactive "
        r"-RunLevel Highest",
        registration,
    )
    assert re.search(
        r"New-ScheduledTaskAction "
        r"-Execute \$PythonwPath "
        r"-Argument \('\"' \+ \$RunScriptPath \+ '\"'\) "
        r"-WorkingDirectory \$ProjectDirectory",
        registration,
    )

    assert re.search(
        r'\$PythonwPath\s*=\s*Join-Path\s+\$ProjectDirectory\s+'
        r'"\.venv\\Scripts\\pythonw\.exe"',
        source,
    )
    assert re.search(
        r'\$RunScriptPath\s*=\s*Join-Path\s+\$ProjectDirectory\s+"run\.py"',
        source,
    )


def test_task_has_long_running_service_settings() -> None:
    source = _read(TASK_HELPER)
    registration = _continued_lines(_function(source, "Register-LocalSyncTask"))

    for setting in (
        "-StartWhenAvailable",
        "-AllowStartIfOnBatteries",
        "-DontStopIfGoingOnBatteries",
        "-ExecutionTimeLimit ([TimeSpan]::Zero)",
        "-MultipleInstances IgnoreNew",
        "-RestartCount 3",
        "-RestartInterval (New-TimeSpan -Minutes 1)",
    ):
        assert setting in registration


def test_wrappers_and_uac_relaunch_use_absolute_system32_powershell() -> None:
    expected_batch_path = (
        r"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
    )
    for action, path in WRAPPERS.items():
        source = _read(path)
        assert f'set "POWERSHELL_EXE={expected_batch_path}"' in source
        assert (
            f'"%POWERSHELL_EXE%" -NoProfile -ExecutionPolicy Bypass '
            f'-File "%TASK_HELPER%" -Action {action}'
            in _continued_lines(source)
        )

    helper = _read(TASK_HELPER)
    assert (
        '$PowerShellPath = Join-Path $env:SystemRoot '
        '"System32\\WindowsPowerShell\\v1.0\\powershell.exe"'
        in helper
    )
    elevated_copy = _continued_lines(_function(helper, "Invoke-ElevatedCopy"))
    assert "-FilePath $PowerShellPath" in elevated_copy
    assert "-Verb RunAs" in elevated_copy
    assert "-Wait" in elevated_copy


def test_uac_relaunch_is_restricted_to_the_original_user_sid() -> None:
    source = _read(TASK_HELPER)
    flattened = _continued_lines(source)
    elevated_copy = _continued_lines(_function(source, "Invoke-ElevatedCopy"))

    assert "-TargetUserSid " in elevated_copy
    assert "(ConvertTo-SingleQuotedLiteral $TargetUserSid)" in elevated_copy
    assert "-TargetUserName " in elevated_copy
    assert "(ConvertTo-SingleQuotedLiteral $TargetUserName)" in elevated_copy
    assert "$TargetUserSid = $identity.User.Value" in source
    assert "$identity.User.Value -ne $TargetUserSid" in source
    assert "Approve the UAC prompt with the same Windows account" in source

    capture_sid = flattened.index("$TargetUserSid = $identity.User.Value")
    request_uac = flattened.index("if (-not (Test-IsAdministrator))")
    validate_sid = flattened.index("$identity.User.Value -ne $TargetUserSid")
    assert capture_sid < request_uac < validate_sid


def test_task_name_is_sid_scoped_and_mutations_require_ownership() -> None:
    source = _read(TASK_HELPER)
    assert '$TaskName = "LocalSync-$TargetUserSid"' in source
    assert (
        '$TaskDescriptionPrefix = "LocalSync elevated startup managed by LocalSync"'
        in source
    )

    ownership = _continued_lines(_function(source, "Assert-OwnedTask"))
    assert "([string]$Task.Description).StartsWith(" in ownership
    assert "$TaskDescriptionPrefix" in ownership
    assert "[StringComparison]::Ordinal" in ownership
    assert "is not managed by this LocalSync installation" in ownership

    registration = _continued_lines(_function(source, "Register-LocalSyncTask"))
    assert '-Description "$TaskDescriptionPrefix for $TargetUserName"' in registration
    assert "Assert-OwnedTask $registeredTask" in registration

    for action in ("Enable", "Disable", "Delete", "Restart"):
        assert "Assert-OwnedTask" in _action(source, action)

    enable = _action(source, "Enable")
    assert enable.index("Assert-OwnedTask") < enable.index("Register-LocalSyncTask")
    delete = _action(source, "Delete")
    assert delete.index("Assert-OwnedTask") < delete.index("Stop-TrackedTask")
    restart = _action(source, "Restart")
    assert restart.index("Assert-OwnedTask") < restart.index("Stop-TrackedTask")


def test_task_lookup_does_not_hide_task_scheduler_errors() -> None:
    lookup = _continued_lines(_function(_read(TASK_HELPER), "Get-LocalSyncTask"))

    assert "Get-ScheduledTask -ErrorAction Stop" in lookup
    assert "SilentlyContinue" not in lookup
    assert "$_.TaskName -eq $TaskName" in lookup
    assert "$_.TaskPath -eq $TaskPath" in lookup


def test_enable_removes_legacy_shortcut_only_after_healthy_start() -> None:
    source = _read(TASK_HELPER)
    enable = _action(source, "Enable")

    assert enable.count("Start-LocalSync") == 1
    assert enable.count("Remove-LegacyStartupLink") == 1
    assert enable.index("Start-LocalSync") < enable.index("Remove-LegacyStartupLink")
    assert "answered its health check successfully" in enable


def test_disable_preserves_running_process_and_task_registration() -> None:
    disable = _action(_read(TASK_HELPER), "Disable")

    assert "Disable-ScheduledTask" in disable
    assert "Remove-LegacyStartupLink" in disable
    assert "Stop-TrackedTask" not in disable
    assert "Stop-ProjectProcesses" not in disable
    assert "Unregister-ScheduledTask" not in disable
    assert "Start-LocalSync" not in disable


def test_delete_stops_local_instance_and_unregisters_task() -> None:
    delete = _action(_read(TASK_HELPER), "Delete")

    stop_task = delete.index("Stop-TrackedTask")
    stop_process = delete.index("Stop-ProjectProcesses")
    unregister = delete.index("Unregister-ScheduledTask")
    assert stop_task < stop_process < unregister
    assert "-Confirm:$false" in delete
    assert "Remove-LegacyStartupLink" in delete


def test_restart_wrapper_delegates_to_the_elevating_task_helper() -> None:
    restart = _read(WRAPPERS["Restart"])
    flattened = _continued_lines(restart)

    assert 'set "TASK_HELPER=%SCRIPT_DIR%LocalSync_task.ps1"' in restart
    assert (
        '"%POWERSHELL_EXE%" -NoProfile -ExecutionPolicy Bypass '
        '-File "%TASK_HELPER%" -Action Restart'
        in flattened
    )
    assert "Start-Process" not in restart
    assert "pythonw.exe" not in restart


def test_process_matching_requires_allowed_interpreter_and_exact_command_line() -> None:
    source = _read(TASK_HELPER)
    stop_processes = _continued_lines(_function(source, "Stop-ProjectProcesses"))

    assert (
        '$normalizedRunPath = [IO.Path]::GetFullPath($RunScriptPath).Replace("/", "\\")'
        in stop_processes
    )
    assert (
        "$allowedExecutablePaths = @($normalizedPythonPath, $normalizedPythonwPath)"
        in stop_processes
    )
    assert 'Join-Path $ProjectDirectory ".venv\\pyvenv.cfg"' in stop_processes
    assert '(Join-Path $basePythonDirectory "python.exe")' in stop_processes
    assert '(Join-Path $basePythonDirectory "pythonw.exe")' in stop_processes
    assert (
        "('\"' + $normalizedPythonPath + '\" \"' + $normalizedRunPath + '\"')"
        in stop_processes
    )
    assert (
        "('\"' + $normalizedPythonwPath + '\" \"' + $normalizedRunPath + '\"')"
        in stop_processes
    )
    assert (
        '$executablePath = ([string]$process.ExecutablePath).Replace("/", "\\")'
        in stop_processes
    )
    assert (
        '$commandLine = ([string]$process.CommandLine).Replace("/", "\\").Trim()'
        in stop_processes
    )
    assert (
        "[string]::Equals($_, $executablePath, "
        "[StringComparison]::OrdinalIgnoreCase)"
        in stop_processes
    )
    assert (
        "[string]::Equals($_, $commandLine, "
        "[StringComparison]::OrdinalIgnoreCase)"
        in stop_processes
    )
    assert "if ($executableMatches -and $commandMatches)" in stop_processes
    assert "IndexOf(" not in stop_processes


def test_enable_rolls_back_the_previous_task_definition_and_state() -> None:
    enable = _continued_lines(_action(_read(TASK_HELPER), "Enable"))

    export_previous = enable.index("Export-ScheduledTask")
    register_new = enable.index("Register-LocalSyncTask")
    assert export_previous < register_new
    assert "-TaskName $TaskName -TaskPath $TaskPath" in enable
    assert "$previousState" in enable
    assert "$runtimeChanged = $false" in enable
    assert "$runtimeChanged = $true" in enable
    assert "if ($previousXml)" in enable
    assert "-Xml $previousXml" in enable
    assert '$previousState -eq "Disabled"' in enable
    assert "Disable-ScheduledTask -InputObject $restoredTask" in enable
    assert '$previousState -eq "Running" -and $runtimeChanged' in enable
    assert "Start-ScheduledTask -InputObject $restoredTask" in enable
    assert "Unregister-ScheduledTask -InputObject $registeredTask -Confirm:$false" in enable
    assert "throw $originalError" in enable


def test_stop_and_start_health_checks_prove_the_new_instance_is_live() -> None:
    source = _read(TASK_HELPER)
    stopped_health = _continued_lines(_function(source, "Wait-ForStoppedHealth"))
    start_health = _continued_lines(_function(source, "Wait-ForHealth"))
    start = _continued_lines(_function(source, "Start-LocalSync"))

    assert "Invoke-RestMethod" in stopped_health
    assert '$response.status -ne "ok"' in stopped_health
    assert "previous LocalSync health endpoint is still responding" in stopped_health

    assert "[bool]$RequireRunningTask" in start_health
    assert "[Diagnostics.Process]$DirectProcess" in start_health
    assert "$DirectProcess.Refresh()" in start_health
    assert "$DirectProcess.HasExited" in start_health
    assert "exited before becoming healthy" in start_health
    assert "$task = if ($RequireRunningTask) { Get-LocalSyncTask }" in start_health
    assert '$response.status -eq "ok" -and' in start_health
    assert '$task.State -eq "Running"' in start_health
    assert (
        "Wait-ForHealth -RequireRunningTask $usingTask -DirectProcess $process"
        in start
    )

    for action in ("Enable", "Restart"):
        action_block = _action(source, action)
        stop_process = action_block.index("Stop-ProjectProcesses")
        stopped = action_block.index("Wait-ForStoppedHealth")
        started = action_block.index("Start-LocalSync")
        assert stop_process < stopped < started


def test_legacy_wscript_shortcut_creation_is_gone() -> None:
    all_sources = "\n".join(
        [_read(TASK_HELPER), *(_read(path) for path in WRAPPERS.values())]
    ).lower()

    assert "wscript.shell" not in all_sources
    assert "createshortcut" not in all_sources
    assert "new-object -comobject" not in all_sources
