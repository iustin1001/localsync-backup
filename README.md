# LocalSync

[![Tests](https://github.com/iustin1001/localsync-backup/actions/workflows/tests.yml/badge.svg)](https://github.com/iustin1001/localsync-backup/actions/workflows/tests.yml)

LocalSync is a self-hosted web application for saving, previewing, synchronizing, and monitoring named groups of local, Windows-network, and SFTP backup destinations. It is made to run unattended: it copes with files that are in use, copies running virtual machines from a consistent snapshot, retries failed runs by itself, and reports only what needs attention.

See the [changelog](CHANGELOG.md) for what is new and how to upgrade.

Every local path row has a **Browse…** button that opens a folder browser inside the web page. It lists directories on the computer running LocalSync—not on the phone or computer displaying the page—and works without a desktop session on Windows and Linux. Only authenticated administrators can browse, and only folders accessible to the operating-system account running LocalSync are shown. An absolute path can also be typed or pasted, including a Windows UNC share or a mounted Linux path.

## Group modes

- **A → B:** exactly one Directory A source can update multiple Directory B destinations.
- **B → A:** exactly one Directory B source can update multiple Directory A destinations.
- **A ↔ B:** multiple paths can exist on both sides. Unique files are copied to every path and different files are resolved using the newest-copy, A-wins, or B-wins policy.

One-way groups can optionally mirror their destinations. Mirror mode removes destination-only items and always requires explicit permission. Two-way groups intentionally do not propagate deletions because doing that safely requires a historical file-state model.

## Reliability

LocalSync assumes that something will go wrong while nobody is watching.

### Files that are in use

Windows answers **"Access is denied"** when a program replaces a file that any other process has open, even if the permissions are correct. The scheduled drive optimizer, virus scanners, search indexing, and network clients all do this. LocalSync handles the cases one by one:

1. A backup file that the other program opened cooperatively, as system tools normally do, is replaced immediately.
2. Otherwise the finished copy is kept next to the old one and put in place at the end of the run, after waiting up to 60 seconds (configurable).
3. If the file is still blocked, the old backup stays untouched, every other file is still copied, and the run lists the blocked file together with the program that has it open.

### Snapshots for virtual machines, databases, and locked files

On Windows, LocalSync can read from a Volume Shadow Copy: a frozen view of the whole drive. Locked files can be read from it, and all files in it belong to the same moment. This matters for running virtual machines, because copying their disks one after another from the live drive mixes old and new data. A copy from a snapshot is in the state of a computer that lost power, which virtual machines and databases are built to recover from. It does not contain data that a program had not written to disk yet.

Each group chooses how **Files in use** are handled:

- **Snapshot when needed** (default): a snapshot is created when virtual machine or database files are about to be copied, or when a file turns out to be locked or changes while it is copied.
- **Always use a snapshot:** every run reads from a snapshot.
- **Never use a snapshot:** files are read directly from the live drive.

Snapshots need administrator rights, which the scheduled task from `LocalSync_enable.bat` provides, and an internal NTFS or ReFS drive. They are removed after the run, or at the next start after a crash. Without a snapshot, LocalSync copies the live files and says so in the run details when virtual machines or databases are affected.

### Retries and alerts

A failed automatic run is tried again after 10, 20, and 40 minutes (configurable). A run that was cut off by a restart or a power failure is repeated shortly after LocalSync starts again. Groups that are checked every few seconds slow down to every five minutes while they fail. Telegram reports a failure only after the last retry, repeats an unresolved one once a day, and announces the recovery. A scheduled group without a successful run for clearly longer than its schedule allows is reported as overdue.

### Protection against losing the backup

- A copy replaces the old file only when it is complete. Interrupted runs leave the previous version in place, and their unfinished copies are cleaned up.
- **Nothing is deleted from a destination that misses a file of the same run.** The old files may be the only complete copy left.
- An automatic mirror stops when the source folder is empty, or when it would delete at least 10 files and more than half of a backup (configurable). A manual run after a preview can still do both.
- A source folder that cannot be read is reported, and its backup is left alone.
- **Keep previous versions** moves replaced and deleted files into `.localsync-versions/<date and time>` inside each local destination and keeps the last runs you choose. To restore a file, copy it back from there. Every version needs its own space, which adds up quickly for virtual disks.
- **Verify every copy** reads each new local copy back and compares it with the source before it replaces the old one.
- The free space is checked before each file is copied.

LocalSync also protects its own data: the database is backed up daily to `data/backups` and before every upgrade.

## SFTP and Windows network destinations

An **A → B** group can combine any number of local B folders with any number of SFTP destinations. A **B → A** group can use one SFTP B source to restore or distribute data into multiple local A folders. Create an SFTP profile in `/admin`, probe its server key, verify the displayed SHA256 fingerprint through a separate trusted channel, and use **Save & test**. Then choose **Add SFTP destination** in the group editor and provide an absolute Unix-style remote path such as `/backups/documents`.

SFTP supports password, private-key-file, and SSH-agent authentication. Passwords and key passphrases are protected with Windows DPAPI on Windows. Linux uses a Fernet installation key stored at `data/localsync-secret.key` with user-only permissions. Secrets are never returned by the API. Connections pin the configured host key, retry transient network errors, preserve timestamps, upload to temporary names before rename, skip symbolic links, and can use a per-profile bandwidth limit. Remote previews and run history show the same planned and completed operations as local destinations.

SMB paths already work through the normal local-path rows. On Windows, select a mapped drive or UNC directory such as `\\server\share\folder`; access uses the Windows identity running LocalSync. On Linux, mount the share with CIFS first and select its local mount point, such as `/mnt/backups`. Plain FTP is intentionally not enabled because it exposes credentials and data; use SFTP instead.

## Monitoring and SQLite

Group definitions, monitoring settings, next-run times, administrator credentials, sessions, and detailed run history are stored in `data/localsync.db`. File contents are never placed in SQLite.

The top storage dashboard automatically discovers the local volumes referenced by saved group paths. It shows live used/free capacity and, when Windows and the hardware expose the data, physical SSD/HDD type, bus, health, temperature, wear, power-on hours, power-cycle count, and read/write error counters. Windows Storage Spaces, ReFS mirrors, and other detectable multi-disk volumes keep one logical capacity card while expanding into a separate health panel for every physical member, identified by model and serial number. This prevents mirrored usable capacity from being incorrectly presented as one physical drive or double-counted as raw capacity.

Hardware telemetry first uses the built-in Windows storage provider. If Windows omits NVMe SMART values, LocalSync tries `smartctl --json` from smartmontools and then CrystalDiskInfo's saved `Smart.ini` history when CrystalDiskInfo is installed. The card identifies the source and, for saved history, its update time. Install smartmontools and make `smartctl.exe` available in `PATH` for direct reads that do not depend on CrystalDiskInfo history. SMART fields display **Not reported** only when none of these sources exposes the value; capacity monitoring continues independently. Dashboard hardware queries are cached for ten seconds and the browser refreshes every fifteen seconds.

Storage warning and critical thresholds are configurable in the admin panel for SSD/NVMe temperature, HDD temperature, unknown-disk temperature, SSD wear, used volume space, and reported disk errors. Existing installations initially copy their former global temperature values into both the SSD and HDD settings. Alert cards show the exact value and type-specific threshold that caused the state. A background check can send Telegram Bot API notifications for new warnings, escalations, and optional recoveries. Telegram messages are transition-based rather than repeated on every check. Telegram can also report synchronization failures, warnings/conflicts, and optionally successful runs that changed files. No-change checks stay silent. Configure the bot token, destination chat ID, check interval, and event preferences in `/admin`, then use **Send test** before relying on alerts. The bot token is stored only in the local SQLite database and is never returned by the application API.

Each group has its own paginated log. Select a run to inspect completed file copies, updates, folder creation, deletions, conflicts, destinations, reasons, and warnings. Page sizes are 10, 40, or 100. The administrator configures retention in days and the maximum number of details stored for one exceptionally large run.

Successful checks that find no changes are not stored. This keeps frequent permanent-monitoring checks from filling history with no-op entries. Failures, warnings, conflicts, and runs that actually change files remain logged.

Files that disappear between the monitoring scan and the copy step are treated as transient. They are skipped without failing the group and retried during the next cycle. A transient skip by itself does not create a history entry. Groups that are checked every few seconds store a repeating failure or conflict only once.

The selected group receives live synchronization events for both manual and monitored runs. Its progress panel shows scanning, the current file, the copied amount of data, speed, and remaining time without reloading the page. **Run now** starts a saved group in the background, and **Stop** ends a run safely: finished files stay, and the file being copied keeps its previous version.

Previews use exact content hashes for files up to 64 MB. Larger files use size and nanosecond modification time so virtual disks and large archives do not make previews appear frozen. One-to-many groups scan their shared source only once. Preview duration is bounded and configurable from the admin panel.

Monitoring can run:

- at a repeated interval; or
- on selected weekdays (Monday through Sunday) at a chosen local clock time.

Either schedule can run permanently or for a configured number of minutes, after which it disables itself. Calendar times use the local time zone of the computer running LocalSync. If the computer was off and a calendar occurrence is more than five minutes old, LocalSync skips that missed occurrence and waits for the next selected day. Turn on **Catch up on missed runs** to run it as soon as LocalSync starts again.

The minimum check interval is two seconds. Monitoring runs only while the LocalSync server is running. Permanent groups retain their settings and resume after the next start. Use the supplied `run.py` entry point, which starts one local server process; running multiple Uvicorn workers is not supported by the in-process scheduler.

## Safety behavior

- Every manual sync can be previewed first.
- Monitored mirror deletion requires a separately saved consent setting.
- File replacements use a temporary sibling and an atomic move, even while the old file is open.
- SFTP connections require a pinned SHA256 server host key.
- SFTP uploads use a temporary remote file and prefer atomic POSIX rename. Without it, the old file is kept until the new one is in place.
- Symbolic links and Windows junctions are not traversed.
- Duplicate, identical, or nested group paths are rejected.
- Different files with tied winning timestamps remain visible conflicts.
- The same group cannot execute two sync runs concurrently, and only one LocalSync process can use a database.
- File comparison uses content hashes with a bounded stat-aware cache for frequent monitoring.

## Run on Windows

Open PowerShell in this folder and run:

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
py run.py
```

If dependencies have already been installed in the included virtual environment, this is enough:

```powershell
.\.venv\Scripts\python.exe run.py
```

Then open <http://127.0.0.1:8082>. The environment variables `LOCALSYNC_HOST`, `LOCALSYNC_PORT`, and `LOCALSYNC_DATABASE_PATH` change the address and the data location, for example to try a second copy. The installation scripts expect the default address.

## Start automatically with Windows

Run `install\windows\LocalSync_enable.bat` to register a per-user Windows Scheduled Task that starts LocalSync with the account's highest available privileges whenever that account signs in. Before enabling startup, it checks the project files, Python version, virtual environment, pip, all packages in `requirements.txt`, FastAPI, Uvicorn, the LocalSync application import, and the available SMART provider. It creates `.venv` and installs missing Python packages automatically when possible. If installation fails, it stops without enabling startup and displays the missing component and the exact recovery command. Smartmontools is optional: when it is missing, the preflight reports whether the CrystalDiskInfo history fallback is available and tells you how to enable direct SMART reads.

After the preflight succeeds, Windows displays one UAC approval prompt. Approve it with the same signed-in administrator account; `RunLevel Highest` cannot turn a standard Windows account into an administrator. The script registers an interactive, at-logon task, immediately launches `run.py` through the virtual environment's `pythonw.exe`, and verifies the health endpoint. The task has no 72-hour execution limit, is allowed on battery power, restarts after a crash, and ignores duplicate starts. A legacy `LocalSync.lnk` Startup shortcut is removed only after the elevated task passes its health check.

Everything the service does is recorded with timestamps in `data/localsync-service.log`. The log rotates at 2 MB and keeps five older files. The admin panel shows its newest messages.

Run `install\windows\LocalSync_disable.bat` to disable future automatic starts without terminating the current process. Run `install\windows\LocalSync_enable.bat` again to re-enable it. The management scripts request UAC approval when needed and derive the project root from their own location. If the complete project directory is moved, run the enable script again so Task Scheduler receives the new absolute paths.

Run `install\windows\LocalSync_restart.bat` to repeat the dependency preflight, stop only the Python process executing this project's exact `run.py`, and verify the LocalSync health endpoint after restart. It starts through the scheduled task when automatic startup is enabled; otherwise it starts one elevated process without re-enabling startup. Run `install\windows\LocalSync_delete.bat` to remove the scheduled task and stop that LocalSync process. Delete does not remove the project directory, SQLite database, groups, settings, or run history.

Startup occurs after that Windows account signs in, not before login, so current-user DPAPI credentials and the user profile remain available. Elevated processes may not see drive letters mapped by non-elevated Explorer; use UNC paths such as `\\server\share\folder` for network storage if a mapped drive disappears.

The scheduled task elevates the entire local web application. Keep the project directory, `run.py`, the `app` directory, and `.venv` writable only by trusted accounts; anyone who can replace those files can make the elevated task execute their code at the next sign-in. For stronger isolation, place the runtime project in a directory protected from non-administrator writes. LocalSync continues to listen only on `127.0.0.1` and requires application authentication.

## Run automatically on Ubuntu or another systemd Linux distribution

The Linux scripts install LocalSync as a per-user `systemd` service named `localsync.service`. Run them as the normal Linux user that should own the application—do not run the entire script with `sudo`.

```bash
cd install/linux
chmod +x LocalSync_*.sh
./LocalSync_enable.sh
```

The enable script:

- verifies Python 3.10 or newer and the project files;
- creates a separate `.venv-linux` environment, so a copied Windows `.venv` is not reused;
- installs or verifies every package in `requirements.txt`;
- validates FastAPI, Uvicorn, Paramiko, cryptography, and the application import;
- creates and enables `~/.config/systemd/user/localsync.service`;
- starts LocalSync immediately and verifies `/api/health`; and
- enables user lingering when permitted, so the service can start during boot before login.

On a minimal Ubuntu installation, install the system prerequisites first:

```bash
sudo apt update
sudo apt install python3 python3-venv python3-pip
```

The web folder browser does not require `python3-tk`, a graphical desktop, or access to the server's display. If automatic lingering cannot be enabled by the script, it prints the one-time `sudo loginctl enable-linger USERNAME` command. Without lingering, the user service starts at sign-in rather than pre-login boot.

Management commands mirror the Windows scripts:

```bash
./LocalSync_restart.sh       # dependency preflight, restart, and health check
./LocalSync_disable.sh       # disable future startup; keep the current process running
./LocalSync_delete.sh        # remove the service and stop it; preserve application data
./LocalSync_service.sh status
```

Read live and historical service output with:

```bash
journalctl --user-unit=localsync.service -f
```

Back up both `data/localsync.db` and `data/localsync-secret.key` on Linux. The key has mode `0600`; without it, encrypted SFTP passwords and key passphrases cannot be recovered. A database copied from Windows cannot decrypt DPAPI-protected secrets on Linux, so re-enter those secrets after migration.

## First login and administration

On a new database, LocalSync shows a first-time setup screen without requesting an existing password. Create the initial administrator username and password there. Every application API requires an authenticated session after setup.

Open `/admin` to see the system status and the service log, and to configure:

- retries, waiting for files in use, the mirror safety stop, and repeated alerts;
- daily database backups;
- run-log retention in days;
- default log page size;
- maximum logged details per run;
- login session duration;
- the default monitor interval for new groups; and
- storage warning/critical thresholds and alert-check interval;
- Telegram bot notifications and recovery behavior; and
- SFTP profiles, authentication, host-key trust, retries, and bandwidth limits; and
- the administrator username or password.

Credential changes sign out all active sessions. Passwords are stored as salted `scrypt` hashes, session cookies are HTTP-only, repeated wrong passwords are slowed down, and requests from other websites are rejected. Keep the server bound to `127.0.0.1`; do not expose this local file-management application to a LAN or the public internet.

## Troubleshooting

| What you see | What it means |
| --- | --- |
| "The existing backup copy is open in …" | Another program has the old backup file open. It is retried automatically. If it is always the same program, exclude the backup folder there or move the schedule. |
| "The source file is in use by …" | The file is locked and no snapshot was possible. The message names the reason, usually missing administrator rights. |
| "LocalSync is not running as administrator" | Run `install\windows\LocalSync_enable.bat` once and approve the prompt. |
| "Safety stop: …" | The source is empty or many files are missing. Check that the source drive is connected. If the deletions are intended, use **Preview** and confirm them. |
| "Windows removed the snapshot while it was being read" | The drive ran out of space reserved for shadow copies. Free some space or raise the limit in the Windows system protection settings. |
| A group is "Overdue" | No run succeeded for longer than its schedule allows. The computer was probably off at the scheduled time. |

## Development and tests

```powershell
py -m pip install -r requirements-dev.txt
py -m pytest
```

Tests run on Windows and Linux for every change. The Windows tests hold real file locks from a second process, because simulated ones hide exactly the errors that matter.

The interactive API documentation is available at `/docs` on the configured local address. The original `/api/preview` and `/api/sync` two-path endpoints remain available for compatibility.
