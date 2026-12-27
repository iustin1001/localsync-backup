# Changelog

All notable changes to LocalSync are documented here. The project uses
[semantic versioning](https://semver.org/).

## [4.0.0] - 2026-12-27

This release makes LocalSync dependable when nobody is watching. One file in use no
longer ruins a whole backup, running virtual machines are copied from a consistent
snapshot, and problems that solve themselves no longer wake anybody up.

### Fixed

- **"Access is denied" while replacing a backup file.** Windows reports this error when
  any other program has the old copy open, even with correct permissions. The scheduled
  Windows drive optimizer is a typical cause, along with virus scanners, search indexing,
  and network clients. LocalSync now replaces files that are open cooperatively, waits for
  the others, and names the program that blocks a file.
- One failed file ended the run and left every remaining file without a backup. Each file
  now succeeds or fails on its own.
- Locked source files such as the `.vmrs` state of a running Hyper-V machine failed the
  whole group. They are now read from a snapshot.
- A failed scheduled backup waited for the next scheduled day.
- A file renamed only by upper and lower case was deleted from a mirror right after it had
  been copied.
- Read-only files in the destination could be neither updated nor removed.
- Runs that were cut off by a crash or a restart stayed "running" forever, and their
  unfinished copies stayed on the disk. In two-way groups those were even synchronized.
- On SFTP servers without atomic overwrite, the old file was deleted before the new one was
  in place.
- Large files on FAT and exFAT drives were copied again on every run.
- One disconnected destination stopped all other destinations of a group.
- A slow run let the scheduler queue the same frequently checked group many times.
- The service log had no timestamps and was rotated only at startup.
- The page showed "Create your first group" until the disk telemetry had been read.

### Added

- **Snapshots (Windows).** Virtual machines, databases, and locked files are read from a
  Volume Shadow Copy, so all files belong to the same moment. Per group: when needed
  (default), always, or never.
- **Automatic retries** with growing pauses, also after a restart of the computer.
- **Previous versions.** Optionally keep replaced and deleted files of the last runs.
- **Verification.** Optionally compare every new copy with its source, byte for byte.
- **Safety stops** for automatic mirrors: an empty source folder or an unusually large
  number of deletions stops the run. Nothing is deleted from a destination that misses a
  file of the same run.
- **Run now** and **Stop** buttons, and progress by data size with speed and remaining time.
- A status for every group: protected, trying again, needs attention, or overdue.
- Failed files are listed with a plain explanation and the program that has them open.
- Catching up on scheduled runs that were missed while the computer was off, per group.
- A system status and the service log in the admin panel.
- Daily backups of the LocalSync database, and one more before every upgrade.
- Slower responses to repeated wrong passwords, protection against requests from other
  websites, and stricter browser policies.
- A free space check before each copy and in the preview.
- Automated tests on Windows and Linux for every change.

### Changed

- Telegram reports a failed automatic run only after its last retry failed too. A lasting
  problem is reported once, then once a day, and its recovery is announced.
- `/api/health` also reports the version, and answers with status 503 when the scheduler
  does not work. `/api/groups/{id}/sync` answers with `status` and `failures` when only some
  files could be copied.
- Windows does not go to sleep while a run is active.
- Only one LocalSync process can use a database at a time.

### Upgrading

The database is upgraded automatically at the first start, and a copy of the old one is
stored in `data/backups`. Existing groups keep their settings. Snapshots are used when
needed, while previous versions and verification stay off until you turn them on.

## Earlier versions

Versions before 4.0.0 were not released separately. See the commit history.

[4.0.0]: https://github.com/iustin1001/localsync-backup/releases/tag/v4.0.0
