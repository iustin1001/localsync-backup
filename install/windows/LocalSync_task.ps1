[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("Enable", "Disable", "Delete", "Restart")]
    [string]$Action,
    [string]$TargetUserSid = "",
    [string]$TargetUserName = "",
    [switch]$Elevated
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $TargetUserName -and $env:USERNAME) {
    $TargetUserName = if ($env:USERDOMAIN) {
        "$env:USERDOMAIN\$env:USERNAME"
    } else {
        $env:USERNAME
    }
}
if (-not $TargetUserSid -and $TargetUserName) {
    try {
        $TargetUserSid = ([Security.Principal.NTAccount]::new($TargetUserName)).Translate(
            [Security.Principal.SecurityIdentifier]
        ).Value
    } catch {
        $TargetUserName = ""
    }
}
if (-not $TargetUserSid) {
    $TargetUserSid = $identity.User.Value
}
if (-not $TargetUserName) {
    $TargetUserName = $identity.Name
}

$TaskName = "LocalSync-$TargetUserSid"
$TaskPath = "\"
$TaskDescriptionPrefix = "LocalSync elevated startup managed by LocalSync"
$PowerShellPath = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$ScriptDirectory = Split-Path -Parent $PSCommandPath
$ProjectDirectory = [IO.Path]::GetFullPath((Join-Path $ScriptDirectory "..\.."))
$PythonPath = Join-Path $ProjectDirectory ".venv\Scripts\python.exe"
$PythonwPath = Join-Path $ProjectDirectory ".venv\Scripts\pythonw.exe"
$RunScriptPath = Join-Path $ProjectDirectory "run.py"
$LegacyStartupLink = ""

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function ConvertTo-SingleQuotedLiteral([string]$Value) {
    return "'" + $Value.Replace("'", "''") + "'"
}

function Invoke-ElevatedCopy {
    $commandParts = @(
        "& " + (ConvertTo-SingleQuotedLiteral $PSCommandPath),
        "-Action " + (ConvertTo-SingleQuotedLiteral $Action),
        "-TargetUserSid " + (ConvertTo-SingleQuotedLiteral $TargetUserSid),
        "-TargetUserName " + (ConvertTo-SingleQuotedLiteral $TargetUserName),
        "-Elevated"
    )
    $command = $commandParts -join " "
    $encodedCommand = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
    try {
        $process = Start-Process `
            -FilePath $PowerShellPath `
            -ArgumentList @(
                "-NoProfile",
                "-ExecutionPolicy", "Bypass",
                "-EncodedCommand", $encodedCommand
            ) `
            -Verb RunAs `
            -Wait `
            -PassThru
    } catch {
        throw "Administrator approval is required to manage elevated LocalSync startup. $($_.Exception.Message)"
    }
    exit $process.ExitCode
}

function Get-LocalSyncTask {
    return @(
        Get-ScheduledTask -ErrorAction Stop | Where-Object {
            $_.TaskName -eq $TaskName -and $_.TaskPath -eq $TaskPath
        }
    ) | Select-Object -First 1
}

function Assert-OwnedTask($Task) {
    if ($null -ne $Task -and -not ([string]$Task.Description).StartsWith(
        $TaskDescriptionPrefix,
        [StringComparison]::Ordinal
    )) {
        throw "A scheduled task named $TaskName already exists but is not managed by this LocalSync installation. It was not changed."
    }
}

function Resolve-IdentitySid([string]$UserId) {
    if ($UserId -match "^S-1-") {
        return $UserId
    }
    return ([Security.Principal.NTAccount]::new($UserId)).Translate(
        [Security.Principal.SecurityIdentifier]
    ).Value
}

function Remove-LegacyStartupLink {
    if ($LegacyStartupLink -and (Test-Path -LiteralPath $LegacyStartupLink)) {
        Remove-Item -LiteralPath $LegacyStartupLink -Force
        Write-Host "Removed legacy non-elevated Startup shortcut."
    }
}

function Stop-TrackedTask {
    $task = Get-LocalSyncTask
    if ($null -ne $task -and $task.State -eq "Running") {
        Stop-ScheduledTask -InputObject $task
        for ($attempt = 0; $attempt -lt 20; $attempt++) {
            Start-Sleep -Milliseconds 250
            $task = Get-LocalSyncTask
            if ($null -eq $task -or $task.State -ne "Running") {
                break
            }
        }
    }
}

function Stop-ProjectProcesses {
    $normalizedRunPath = [IO.Path]::GetFullPath($RunScriptPath).Replace("/", "\")
    $normalizedPythonPath = [IO.Path]::GetFullPath($PythonPath).Replace("/", "\")
    $normalizedPythonwPath = [IO.Path]::GetFullPath($PythonwPath).Replace("/", "\")
    $allowedExecutablePaths = @($normalizedPythonPath, $normalizedPythonwPath)
    $venvConfiguration = Join-Path $ProjectDirectory ".venv\pyvenv.cfg"
    if (Test-Path -LiteralPath $venvConfiguration) {
        $configurationText = Get-Content -LiteralPath $venvConfiguration -Raw
        if ($configurationText -match "(?m)^home\s*=\s*(.+?)\s*$") {
            $basePythonDirectory = $Matches[1].Trim()
            $allowedExecutablePaths += @(
                (Join-Path $basePythonDirectory "python.exe"),
                (Join-Path $basePythonDirectory "pythonw.exe")
            )
        }
    }
    $expectedCommandLines = @(
        ('"' + $normalizedPythonPath + '" "' + $normalizedRunPath + '"'),
        ('"' + $normalizedPythonwPath + '" "' + $normalizedRunPath + '"')
    )
    $stopped = 0
    $processes = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'"
    foreach ($process in $processes) {
        $executablePath = ([string]$process.ExecutablePath).Replace("/", "\")
        $commandLine = ([string]$process.CommandLine).Replace("/", "\").Trim()
        $executableMatches = @($allowedExecutablePaths | Where-Object {
            [string]::Equals($_, $executablePath, [StringComparison]::OrdinalIgnoreCase)
        }).Count -gt 0
        $commandMatches = @($expectedCommandLines | Where-Object {
            [string]::Equals($_, $commandLine, [StringComparison]::OrdinalIgnoreCase)
        }).Count -gt 0
        if ($executableMatches -and $commandMatches) {
            try {
                Stop-Process -Id $process.ProcessId -Force -ErrorAction Stop
                $stopped++
            } catch {
                if (Get-Process -Id $process.ProcessId -ErrorAction SilentlyContinue) {
                    throw
                }
            }
        }
    }
    if ($stopped -gt 0) {
        Start-Sleep -Milliseconds 500
    }
    Write-Host "Stopped LocalSync processes: $stopped"
}

function Wait-ForHealth {
    param(
        [bool]$RequireRunningTask,
        [Diagnostics.Process]$DirectProcess
    )
    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        Start-Sleep -Milliseconds 250
        if ($null -ne $DirectProcess) {
            $DirectProcess.Refresh()
            if ($DirectProcess.HasExited) {
                throw "The elevated LocalSync process exited before becoming healthy."
            }
        }
        $task = if ($RequireRunningTask) { Get-LocalSyncTask } else { $null }
        try {
            $response = Invoke-RestMethod -Uri "http://127.0.0.1:8082/api/health" -TimeoutSec 1
            if (
                $response.status -eq "ok" -and
                (-not $RequireRunningTask -or ($null -ne $task -and $task.State -eq "Running"))
            ) {
                return
            }
        } catch {
            # The server normally refuses connections briefly while starting.
        }
    }
    throw "LocalSync did not become healthy at http://127.0.0.1:8082/api/health"
}

function Wait-ForStoppedHealth {
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        try {
            $response = Invoke-RestMethod -Uri "http://127.0.0.1:8082/api/health" -TimeoutSec 1
            if ($response.status -ne "ok") {
                return
            }
        } catch {
            return
        }
        Start-Sleep -Milliseconds 250
    }
    throw "The previous LocalSync health endpoint is still responding after its tracked processes were stopped."
}

function Start-LocalSync {
    $task = Get-LocalSyncTask
    $usingTask = $null -ne $task -and $task.State -ne "Disabled"
    $process = $null
    if ($usingTask) {
        Start-ScheduledTask -InputObject $task
        Write-Host "Started LocalSync through its elevated scheduled task."
    } else {
        $argument = '"' + $RunScriptPath + '"'
        $process = Start-Process `
            -FilePath $PythonwPath `
            -ArgumentList $argument `
            -WorkingDirectory $ProjectDirectory `
            -WindowStyle Hidden `
            -PassThru
        Write-Host "Started elevated LocalSync process: $($process.Id)"
    }
    try {
        Wait-ForHealth -RequireRunningTask $usingTask -DirectProcess $process
    } catch {
        Stop-TrackedTask
        Stop-ProjectProcesses
        throw
    }
    Write-Host "LocalSync passed its health check."
}

function Register-LocalSyncTask {
    $taskAction = New-ScheduledTaskAction `
        -Execute $PythonwPath `
        -Argument ('"' + $RunScriptPath + '"') `
        -WorkingDirectory $ProjectDirectory
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $TargetUserSid
    $principal = New-ScheduledTaskPrincipal `
        -UserId $TargetUserSid `
        -LogonType Interactive `
        -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet `
        -StartWhenAvailable `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -MultipleInstances IgnoreNew `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1)

    Register-ScheduledTask `
        -TaskName $TaskName `
        -TaskPath $TaskPath `
        -Action $taskAction `
        -Trigger $trigger `
        -Principal $principal `
        -Settings $settings `
        -Description "$TaskDescriptionPrefix for $TargetUserName" `
        -Force | Out-Null

    $registeredTask = Get-LocalSyncTask
    if ($null -eq $registeredTask) {
        throw "Windows did not return the LocalSync scheduled task after registration."
    }
    Assert-OwnedTask $registeredTask
    $registeredActions = @($registeredTask.Actions)
    $allRegisteredTriggers = @($registeredTask.Triggers)
    $registeredTriggers = @($allRegisteredTriggers | Where-Object {
        $_.CimClass.CimClassName -eq "MSFT_TaskLogonTrigger" -and
        (Resolve-IdentitySid $_.UserId) -eq $TargetUserSid
    })
    $registeredAction = $registeredActions[0]
    if (
        (Resolve-IdentitySid $registeredTask.Principal.UserId) -ne $TargetUserSid -or
        $registeredTask.Principal.RunLevel -ne "Highest" -or
        $registeredTask.Principal.LogonType -ne "Interactive" -or
        $registeredActions.Count -ne 1 -or
        $allRegisteredTriggers.Count -ne 1 -or
        $registeredTriggers.Count -ne 1 -or
        $registeredAction.Execute -ne $PythonwPath -or
        $registeredAction.WorkingDirectory -ne $ProjectDirectory -or
        $registeredAction.Arguments -ne ('"' + $RunScriptPath + '"') -or
        [string]$registeredTask.Settings.ExecutionTimeLimit -ne "PT0S" -or
        [string]$registeredTask.Settings.MultipleInstances -ne "IgnoreNew" -or
        $registeredTask.Settings.DisallowStartIfOnBatteries -or
        $registeredTask.Settings.StopIfGoingOnBatteries -or
        -not $registeredTask.Settings.StartWhenAvailable -or
        $registeredTask.Settings.RestartCount -ne 3 -or
        [string]$registeredTask.Settings.RestartInterval -ne "PT1M"
    ) {
        throw "The LocalSync scheduled task was registered with unexpected settings."
    }
    Write-Host "Registered elevated LocalSync startup for $TargetUserName."
}

if ($env:LOCALSYNC_SKIP_PROCESS_ACTIONS -eq "1") {
    Write-Host "Scheduled-task and process actions skipped for script test."
    exit 0
}

if ($Action -in @("Enable", "Restart")) {
    if (-not (Test-Path -LiteralPath $PythonwPath)) {
        throw "pythonw.exe was not found at $PythonwPath"
    }
    if (-not (Test-Path -LiteralPath $RunScriptPath)) {
        throw "LocalSync was not found at $RunScriptPath"
    }
}

if (-not (Test-IsAdministrator)) {
    if ($Elevated) {
        throw "The elevated helper did not receive an administrator token."
    }
    Write-Host "Administrator approval is required. Opening the Windows UAC prompt..."
    Invoke-ElevatedCopy
}

if ($identity.User.Value -ne $TargetUserSid) {
    throw "Approve the UAC prompt with the same Windows account. LocalSync must run as the signed-in administrator so its profile and encrypted credentials remain available."
}
$LegacyStartupLink = Join-Path ([Environment]::GetFolderPath("Startup")) "LocalSync.lnk"

switch ($Action) {
    "Enable" {
        $previousTask = Get-LocalSyncTask
        Assert-OwnedTask $previousTask
        $previousState = if ($null -ne $previousTask) { [string]$previousTask.State } else { "" }
        $previousXml = if ($null -ne $previousTask) {
            Export-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath
        } else {
            ""
        }
        $runtimeChanged = $false
        try {
            Register-LocalSyncTask
            $runtimeChanged = $true
            Stop-TrackedTask
            Stop-ProjectProcesses
            Wait-ForStoppedHealth
            Start-LocalSync
            # Keep the known-working legacy entry until the elevated task has
            # started and answered its health check successfully.
            Remove-LegacyStartupLink
        } catch {
            $originalError = $_
            try {
                if ($runtimeChanged) {
                    Stop-TrackedTask
                    Stop-ProjectProcesses
                }
                $registeredTask = Get-LocalSyncTask
                if ($previousXml) {
                    Register-ScheduledTask `
                        -TaskName $TaskName `
                        -TaskPath $TaskPath `
                        -Xml $previousXml `
                        -Force | Out-Null
                    $restoredTask = Get-LocalSyncTask
                    if ($previousState -eq "Disabled") {
                        Disable-ScheduledTask -InputObject $restoredTask | Out-Null
                    } elseif ($previousState -eq "Running" -and $runtimeChanged) {
                        Start-ScheduledTask -InputObject $restoredTask
                    }
                } elseif ($null -ne $registeredTask) {
                    Unregister-ScheduledTask -InputObject $registeredTask -Confirm:$false
                }
            } catch {
                throw "$($originalError.Exception.Message) Rollback also failed: $($_.Exception.Message)"
            }
            throw $originalError
        }
    }
    "Disable" {
        $task = Get-LocalSyncTask
        if ($null -ne $task) {
            Assert-OwnedTask $task
            Disable-ScheduledTask -InputObject $task | Out-Null
            Write-Host "Disabled the LocalSync scheduled task."
        } else {
            Write-Host "The LocalSync scheduled task was not registered."
        }
        Remove-LegacyStartupLink
        Write-Host "The current LocalSync process was not changed."
    }
    "Delete" {
        $task = Get-LocalSyncTask
        Assert-OwnedTask $task
        Stop-TrackedTask
        Stop-ProjectProcesses
        $task = Get-LocalSyncTask
        if ($null -ne $task) {
            Unregister-ScheduledTask -InputObject $task -Confirm:$false
            Write-Host "Deleted the LocalSync scheduled task."
        } else {
            Write-Host "The LocalSync scheduled task was not registered."
        }
        Remove-LegacyStartupLink
    }
    "Restart" {
        $task = Get-LocalSyncTask
        Assert-OwnedTask $task
        Stop-TrackedTask
        Stop-ProjectProcesses
        Wait-ForStoppedHealth
        Start-LocalSync
    }
}
