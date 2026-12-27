# Robot Test Hub · Team 6391

Design and implementation workspace for turning physical robot testing into searchable evidence: automatic log collection, run history, driver observations, synchronized practice video, and repeatable health reports.

**Current status: local collection demo, opt-in live transfer adapter, qualified Alpha 7 WPILOG importer, AdvantageKit 27 beta 1 log import (checked in simulation only), searchable run history, offline driver notebook with optional robot note delivery, and opt-in practice recording.** Transfer, indexing, and status run independently. Live NT/SFTP and passive markers pass local protocol/native tests; physical performance and live camera timing remain unqualified. The transfer demo uses opaque synthetic bytes; genuine synthetic WPILOG fixtures exercise the importer.

Automatic reports also flag recorded motor-controller SDK status errors, preserving exact source evidence even before a connection debounce changes. [Status and timing diagnostics](docs/SWERVE_STATUS_TIMING.md) remain separate from physical freshness/health qualification. A fourth [SystemCore status check](docs/SYSTEM_STATUS.md) reports source-qualified recorded fault flags, exact counter changes and descriptive voltage; it does not qualify physical faults or battery health. A fifth [recorded steering check](docs/STEERING_DYNAMICS.md) adds settling, crossings and angle-change observations under a revisioned analysis policy. The confirmed practice camera is [Panasonic AW-HE40SWP](docs/CAMERA_SETUP.md); wired RTSP capture is the first commissioning trial.

Optional [DuckDB/Parquet analytics](docs/COLUMNAR_ANALYTICS.md) now runs on the dedicated laptop, caches run statistics, and shares portable practice summaries through the configured Drive folder. Original WPILOGs remain available for AdvantageScope; detailed Parquet and working databases stay local.

## Start here

- [First practice: install, import logs and read results (10 steps)](docs/FIRST_PRACTICE.md)
- [Today's practice home page, matches, crew, board and trends](docs/UI_AND_OPERATIONS.md#implemented-todays-practice-home-page-october-18-2026)
- [Import logs from a folder, USB drive or Google Drive (2026 and 2027 logs)](docs/IMPORTER.md#import-a-folder-of-logs)
- [Current validation, including the first real-log shakedown](docs/VALIDATION_CURRENT.md)
- [Full design and document map](docs/README.md)

<details><summary>All other guides</summary>

- [Windows setup and daily Start / Check / Open / Stop shortcuts](docs/WINDOWS_SETUP.md)
- [Verified complete-source ZIP and offline upgrade/rollback rehearsal](docs/RELEASE_ASSEMBLY.md)
- [Offline installation exercise with a bundled synthetic log](docs/OFFLINE_EXERCISE.md)
- [Software readiness audit and remaining work](docs/SOFTWARE_READINESS.md)
- [Complete saved note candidates for a selected run](docs/RUN_NOTES.md)
- [Executable private analyzer regression cases](docs/REGRESSION_CASES.md)
- [Portable full-snapshot practice/event explorer](docs/SUMMARY_EXPLORER.md)
- [Optional startup when the dedicated Windows user signs in](docs/WINDOWS_STARTUP.md)
- [Log flow commissioning checklist for the school](docs/LOG_FLOW_COMMISSIONING.md)
- [Per-recording processing and import attention](docs/PROCESSING_STATUS.md)
- [Optional direct Limelight 4 Rewind collection](docs/LIMELIGHT_REWIND.md)
- [Implementation handoff](docs/IMPLEMENTATION.md): small tasks with dependencies, acceptance tests, and suggested model prompts
- [Decisions and unresolved hardware questions](docs/DECISIONS.md)
- [Contributor/agent instructions](AGENTS.md)
- [Live transfer setup and bench requirements](docs/LIVE_TRANSFER.md)
- [Explicit robot note delivery and contextual receipts](docs/NOTE_MARKERS.md)
- [Offline live-transfer readiness check](docs/LIVE_TRANSFER.md#check-setup-before-connecting)
- [Save live transfer session reports](docs/TRANSFER_SESSION.md)
- [Opt-in practice recording and coverage](docs/RECORDING.md)
- [Manual video alignment core](docs/VIDEO_ALIGNMENT.md)
- [Manual footage investigation workflow](docs/VIDEO_INVESTIGATION.md)
- [Find footage from saved notes and runs](docs/VIDEO_CONTEXT.md)
- [Preserve, play and download incident clips](docs/VIDEO_MEDIA.md)
- [Download an incident's original robot logs](docs/INCIDENT_LOGS.md)
- [Share completed logs through Google Drive](docs/GOOGLE_DRIVE.md)
- [Main-laptop DuckDB/Parquet analytics and portable reports](docs/COLUMNAR_ANALYTICS.md)
- [Opt-in verified backup and restore](docs/BACKUP.md)
- [Analysis/review evidence and remaining gaps](docs/ANALYSIS_REVIEW.md)
- [Automatic swerve reports and explicit practice plans](docs/AUTOMATIC_SWERVE.md)
- [Saved review revisions and repair-chain navigation](docs/REVIEW_HISTORY.md)
- [Retained report history and complete trace navigation](docs/REPORT_HISTORY.md)
- [Current reviewed software checkpoint](docs/VALIDATION_CURRENT.md)

</details>

## Run the local demo

Python 3.10+. Install into a virtual environment; the pinned timezone database makes time search consistent on Windows and Linux. From this repository:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m robot_test_hub.server
```

Open **http://127.0.0.1:6391**. The demo uses a three-second idle delay and about 36 MiB of deterministic synthetic data. Enable the simulated robot, disconnect it, freeze its heartbeat, or vary its speed to exercise pause/resume. Use Ctrl+C to stop. Restart with the same data directory to recover saved progress.

```powershell
python -m robot_test_hub.server --port 6392 --data-dir data/another-demo --idle-delay 10
python -m unittest discover -s tests -v
```

Use a new `--data-dir` for a fresh demonstration. An OS-held ownership lock rejects a second writer before it opens the catalog or touches transfers. The lock is released on clean shutdown or process exit; a leftover `.owner.lock` file is normal and must not be deleted while a hub is running. Use a local filesystem; network-share locking has not been qualified.

## Configuration and diagnostics

CLI options remain supported. Optional JSON configuration must specify `schema_version: 1`; CLI options override corresponding file values. Direct CLI paths resolve relative to the invocation directory. The Windows launch-profile workflow opts into resolving JSON archive/export/backup paths relative to the hub configuration file, so shortcuts work independently of their starting directory. Save private configuration under ignored `data/`, for example `data/hub-config.json`:

```json
{
  "schema_version": 1,
  "data_dir": "data/demo",
  "port": 6391,
  "idle_delay": 3,
  "freshness": 1,
  "chunk_size": 262144,
  "tick_interval": 0.01,
  "status_interval": 0.05,
  "shutdown_timeout": 5
}
```

```powershell
python -m robot_test_hub.server --config data/hub-config.json
```

Invalid or unknown settings fail with field-specific guidance before service data is modified. Existing catalogs migrate transactionally, retaining offsets, filenames, transfer states, and operator pause. Catalogs from a newer schema are rejected; preserve the data directory and use its matching newer hub version.

Durations must be finite numbers: idle delay is 0–86400 seconds; freshness is positive and at most 3600 seconds; tick/status intervals are positive and at most 60 seconds; shutdown timeout is positive and at most 300 seconds. Port is 1–65535 and read chunks are 1 byte–16 MiB. These validation limits protect worker waits; they are not hardware commissioning recommendations.

Status polling and HTTP snapshots run independently of transfer reads, discovery, recovery, and local verification. A successful pause response means the preference is committed to SQLite. Retry returns `202` with a pending state and is applied by the collector worker. `/api/status` exposes worker health, source freshness, and snapshot age; `/api/diagnostics` exports structured redacted diagnostic JSON. Local JSON logs rotate under `<data-dir>/diagnostics/` (1 MiB each, three backups). Arbitrary exception text and tracebacks are omitted because they can contain credentials.

Ctrl+C stops the foreground host; SIGTERM and Windows Ctrl+Break are handled too. Shutdown cancels the demo read, waits for workers, closes the catalog, then releases ownership. If a future adapter ignores cancellation or has unbounded I/O, a shutdown timeout is reported and ownership remains held while its worker lives; this foundation cannot forcibly interrupt arbitrary Python I/O. Adapter deadlines/cancellation and source-load qualification remain T02/T11/T12 work. Production autostart installation remains T18.

## What exists

- Persistent SQLite transfer catalog and operator pause setting.
- Versioned validated configuration, explicit schema migration, and per-data-root process ownership.
- Independent status/transfer workers, responsive cached HTTP snapshots, durable pause, and visible worker failures.
- Structured redacted diagnostics with bounded local rotation and clean foreground shutdown.
- Disabled/fresh-status gate, idle delay, boot/transition generation tracking.
- Bounded reads, checkpoint resume, SHA-256 verification, corrupt-file quarantine.
- Recovery from missing partials, uncommitted tails, and a crash after final rename.
- Loopback demo UI with queue size/count, progress, transfer rate, and idle-time ETA.
- Paged manifest discovery, persisted retries, priority/aging, async verification, and historical paused ETA with explicit blocked or unknown backlog.
- Four genuine synthetic Alpha 7 WPILOG fixtures and a portable streaming importer qualified against all 362 physical records using the pinned official reader. See [import commands](docs/IMPORTER.md).
- Automatic indexing of verified supported recordings, immutable run/time revisions, and local date/time search with explicit DST choices and clock gaps. See [run catalog](docs/RUNS.md).
- A driver notebook with revision history, immediate/seconds-ago/historical notes, durable browser outbox, offline reload, and automatic retry. Browser verification confirmed original incident time survives hub outage and reload. See [notebook](docs/NOTEBOOK.md).
- Independent opt-in recording with private configuration, cached health/coverage, verified footage recovery and a Practice video page. Saved note/run candidates can be explicitly preserved as verified MP4 clips, played and downloaded with timing sidecars. Actual generated-media tests pass; physical camera timing remains unqualified.
- Revisioned manual camera calibration and saved-note/run footage selection, with pinned evidence, separate timing uncertainties, ambiguous clock pieces and explicit gaps. Verified incident clips and pinned original WPILOG downloads are available; shared telemetry/video seeking remains unfinished.
- Automatic swerve tracking and explicitly selected approved-cohort comparisons under revisioned practice plans, with physical component assignments, per-module plots and immutable evidence. REAL acquisition freshness remains unavailable; generated-recording checks establish software behavior. See [analysis setup](docs/AUTOMATIC_SWERVE.md).
- Automated regression suites covering transfer faults, migration/ownership, importer precision, time mapping, notebook retries, and service integration. CI covers Windows/Linux and Python 3.10/3.13.

The demo intentionally has no credentials or robot address. `.logdata` artifacts are opaque synthetic payloads, not recordings for AdvantageScope. Test success demonstrates the collector model, not actual SystemCore transfer latency or physical robot operation.

## Prototype limitations

Read the [implementation gap table](docs/IMPLEMENTATION.md#prototype-gap-table) before using this as a production system. The [opt-in live adapter](docs/LIVE_TRANSFER.md) passes local SSH/SFTP and Alpha 7 NT tests; it requires explicitly configured robot access. Physical USB, cancellation and robot load remain unqualified. Notebook access is loopback only; phone pairing remains unfinished. [Robot note delivery](docs/NOTE_MARKERS.md) is explicit/default-off and locally qualified; it preserves original incident times and does not claim USB durability. Season-scale indexing, video alignment/camera commissioning, independent backup qualification, school startup/upgrade qualification and physical commissioning remain open tasks.

## Data handling

This is a **public source-code repository**. Keep real logs, video, notes, database files, credentials, robot access configuration, and generated reports in ignored local data directories or the team's private archive. Git stores code, design, and explicitly reviewed synthetic fixtures. Original robot recordings are never edited by the analysis pipeline.

## Continuing implementation

Follow the dependency-ready tasks in [IMPLEMENTATION.md](docs/IMPLEMENTATION.md). Robot metadata/status instrumentation is implemented and tested in the sibling robot project; [T09 evidence](docs/T09_IMPLEMENTATION.md) records exact topics and limitations. Receiver rotation, transport, analysis review, and video work must retain the documented distinction between synthetic tests and physical qualification.
