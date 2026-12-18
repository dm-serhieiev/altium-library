# setup-odbc: developer guide

This independent Python 3.11+ project configures the local Windows x64 `AltiumComponents` User DSN for Altium DbLib. The shipped `../setup-odbc.exe` contains the SQLite ODBC installer for use when the compatible x64 driver is missing. Setup works without Python, PowerShell or an Internet connection. The driver installer alone requests administrator approval. The original process configures the launching user's DSN.

This is the authoritative ODBC implementation reference. See the [end-user guide](../README.md) for normal operation and the [synchronization reference](../inventree-sync/README.md#altium-integration) for snapshot generation and manual DbLib mappings. Setup always targets `database/components.sqlite`; changing synchronization output in TOML does not change this path.

## Command-line interface

From the repository root:

```powershell
.\tools\setup-odbc.exe
.\tools\setup-odbc.exe --check-only
.\tools\setup-odbc.exe --driver-name 'SQLite3 ODBC Driver'
.\tools\setup-odbc.exe --verbose --no-color
.\tools\setup-odbc.exe --help
```

The DSN is fixed as `AltiumComponents`. `--driver-name` selects an exact compatible installed name and suppresses automatic installation. `--check-only` verifies the existing driver, database and DSN without installing or configuring anything. `--verbose` adds registered SQLite drivers and safe technical diagnostics. `--no-color` and the `NO_COLOR` environment variable disable status colors. Redirected streams and unsupported consoles use plain text. Exit codes are `0` verified, `1` setup/runtime failure and `2` argument error.

## Console stages

Setup reports five numbered stages in order. Stage 3 contains driver detection and any required installation. Stage 4 reports the DSN result once its settings have been read back. Stage 5 tests the connection and reports any connection failure along with the result of a rollback if one was attempted. The final success message requires a verified connection. A failed stage shows the error in its own block and marks dependent stages as skipped.

```text
Altium Library - ODBC Setup
------------------------------------------------------------

[1/5] Checking system compatibility
    [OK]       Windows x64 detected.

[2/5] Locating and validating database
    [OK]       SQLite snapshot validated.
               Path: C:\Projects\altium-library\database\components.sqlite

[3/5] Checking SQLite ODBC driver
    [SKIP]     Compatible 64-bit driver already installed.
               Driver: SQLite3 ODBC Driver

[4/5] Configuring User DSN
    [SKIP]     DSN is already configured correctly.
               Name: AltiumComponents
               Type: User DSN (64-bit)

[5/5] Testing ODBC connection
    [OK]       Read-only database connection verified.

------------------------------------------------------------
[OK] Setup completed successfully.
```

Headings are cyan in compatible consoles. The status column keeps the same width in color and plain text. Details and continuation lines align with the operation text. Errors and the failure summary use standard error. Capture both output streams together to retain the complete report in a single log. Explorer-owned consoles add a blank line before the Enter prompt.

## Layout

```text
tools/
├── setup-odbc.exe              # verified, intentionally tracked
└── setup-odbc/
    ├── README.md
    ├── pyproject.toml
    ├── build.ps1
    ├── vendor/                # original upstream installer and license notices
    ├── .venv/                 # ignored; dev, tests and builds
    ├── build/                 # ignored; unique candidates only
    ├── src/run.py             # frozen console entry point
    ├── src/setup_odbc/
    │   ├── __init__.py
    │   ├── __main__.py
    │   ├── cli.py             # fixed DSN, arguments and summaries
    │   ├── console.py         # Explorer ownership and final Enter prompt
    │   ├── database.py        # executable/source-relative path and read guard
    │   ├── driver_install.py  # pinned installer, guarded copy and UAC
    │   ├── drivers.py         # read-only registration inspection
    │   ├── dsn.py             # installer APIs, conflicts and rollback
    │   ├── odbc.py            # Unicode ODBC connection and fixed read queries
    │   ├── errors.py
    │   ├── reporting.py       # status prefixes and console color handling
    │   └── windows_files.py   # shared read-only file guard
    └── tests/                 # mocks, packaging and opt-in native integration
```

Runtime uses the Python standard library and Windows APIs. `setuptools` builds the package. `pytest` is the test extra and `PyInstaller` is the build extra. The application needs no package manager or network access at runtime.

## Bundled driver

The original Christian Werner Windows x64 installer and verbatim redistribution notice are tracked in `vendor/`. Version, source, provenance and SHA-256 are recorded in the [vendor notice](vendor/README.md).

The build verifies the installer against `driver_install.INSTALLER_SHA256`. PyInstaller bundles the installer and both notices as data in `vendor/`. In source mode the file resolves from the project directory. A frozen build reads it only from `sys._MEIPASS/vendor/`. The current working directory and files beside the executable cannot override the payload.

Setup checks Windows x64 and guards the SQLite snapshot before inspecting the driver. In both registry views it lists SQLite registrations. It gives precedence to the default x64 registration, then accepts a single compatible alias. Multiple compatible aliases require `--driver-name`. The selected registration must refer to an absolute `sqlite3odbc.dll` path with an x64 PE DLL. A conflicting, incomplete or unreadable registration stops setup. A 32-bit driver alone leaves the required x64 driver missing.

When the default operation finds no compatible driver, a system-wide mutex covers a fresh registry check and installation. Setup copies the installer to its own temporary directory, verifies SHA-256 from a handle that denies writes and deletion, and holds the handle while it launches and waits using `ShellExecuteExW` with `runas` and `/S`. The Windows system directory is the installer's initial working directory. The frozen process restores the ordinary DLL search path before launch. It checks the process exit code, cleans its temporary copy and verifies the default x64 registration again before touching the DSN. Approving UAC under a separate administrator account elevates only the installer. The DSN still belongs to the account that started setup. The mutex coordinates instances of this utility. Independent installers can still change system registrations.

An elevation failure, UAC cancellation, nonzero installer exit or failed driver recheck stops before DSN configuration. A driver installed successfully remains installed if later DSN configuration fails. The existing DSN rollback rules still apply.

To update the bundle, obtain the original x64 package and license from the publisher over HTTPS. Review redistribution terms, record the actual release and SQLite versions, compute SHA-256 and update both the vendor notice and the pinned application digest. Rebuild, verify the packaged resource, and test initial offline installation and repeated execution in a disposable Windows x64 environment.

## Development and builds

From the repository root, using Windows x64 and 64-bit Python 3.11+:

```powershell
python -m venv tools/setup-odbc/.venv
.\tools\setup-odbc\.venv\Scripts\python.exe -m pip install -e './tools/setup-odbc[test,build]'
.\tools\setup-odbc\.venv\Scripts\python.exe -m setup_odbc --help
.\tools\setup-odbc\.venv\Scripts\python.exe -m pytest tools/setup-odbc/tests -p no:cacheprovider
.\tools\setup-odbc\build.ps1
```

If local PowerShell execution policy blocks developer scripts, use a process-only override:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\setup-odbc\build.ps1
```

`build.ps1 -Python <python.exe>` selects the interpreter for initial environment creation. It always uses its own `.venv`, checks 64-bit Python 3.11+, installs the extras, runs the unit suite, builds a unique candidate using `--onefile --console --name setup-odbc` and `src/run.py`, and runs the real executable tests. Only then does `os.replace` publish `tools/setup-odbc.exe`. Failures leave an existing executable intact. Close running setup instances if publication is blocked. Cleanup owns only that build's candidate directory; no permanent `dist`, ZIP or launcher is created.

`.github/workflows/setup-odbc-windows.yml` does the same on `windows-latest` with Python 3.11 x64 and uploads the executable directly. It neither commits nor pushes. ODBC source changes do not trigger the synchronization workflow.

## Native Windows contract

Frozen execution resolves `Path(sys.executable).resolve().parent / '../database/components.sqlite'`; source execution resolves the same repository layout from the module. Cwd and `config.toml` are irrelevant. A `CreateFileW` read handle with only `FILE_SHARE_READ` is held throughout setup. The header, page size and file length must be plausible; all WAL/SHM/journal entries and inspection errors block setup. No creation, repair, checkpoint, journal deletion or table changes are permitted.

`winreg` reads registrations in both 32-bit and 64-bit views. Same-name System DSNs, orphaned registrations, another driver/DLL, mismatched views and nonempty `TraceFile`, `LoadExt`, `AttachAs`, `JournalMode` or `SyncPragma` are conflicts. A matching shared User DSN view is allowed. Semicolons in repository paths remain rejected because of the driver's setup parser limitation.

`SQLConfigDataSourceW` (`odbccp32.dll`) creates/removes only a User DSN, with a null GUI handle and a double-null-terminated attribute buffer. Creation first writes the ASCII `DSN` and `NoCreat=1` attributes. `SQLWritePrivateProfileStringW`, scoped by `SQLGetConfigMode`/`SQLSetConfigMode`, writes the Unicode `Database` path without relying on the driver's ANSI setup parser. Updates write only `Database`; rollback can restore its original absence with a null value. Equivalent absolute paths are left unchanged, including other DSN settings.

DSN settings must be ordinary registry strings. Non-text and expandable values are rejected before mutation so rollback cannot silently change their original type or expansion semantics. Numeric driver metadata such as UsageCount is unrelated and allowed.

Configuration is read back before testing. `odbc32.dll` uses `SQLAllocHandle`, `SQLSetEnvAttr`, `SQLSetConnectAttrW`, `SQLDriverConnectW` (no prompt), `SQLExecDirectW`, `SQLFetch`, `SQLGetData`, `SQLGetDiagRecW`, `SQLDisconnect` and `SQLFreeHandle`. Pointer-sized handles and SQLLEN, Unicode strings, buffer sizes and handle cleanup are explicit. Diagnostics expose SQLSTATE, not private DSN values or driver message text. Connection tracing is disabled for verification.

The driver ignores generic `SQL_ATTR_ACCESS_MODE`. Verification instead overrides the already checked plain DSN path with its equivalent SQLite URI `mode=ro&immutable=1`, plus `NoCreat=1`. The immutable assumption applies only to the guarded snapshot without journals. Only `SELECT name FROM sqlite_master LIMIT 1` and `PRAGMA database_list` execute in production; the latter confirms the actual main file. The stored DSN retains a plain absolute path.

On configuration or connection failure, read-back establishes whether rollback is safe. Existing settings must match either the original or this operation's expected state; unexpected concurrent changes are preserved and reported as incomplete rollback. A new DSN is removed only when its complete expected state is recognized. Previous database attribute values, including absence, are restored and read back. A named Windows mutex serializes this tool's instances in the same session. ODBC configuration is not a transaction or an atomic compare-and-swap with other programs: do not edit the same DSN in ODBC Administrator during setup. Interrupted or ambiguous partial states require manual inspection. No unrelated DSN is modified.

Explorer-owned frozen consoles wait for Enter on success, errors and help. Ownership detection accounts for both PyInstaller processes. Existing terminals, redirected streams, CI and pytest do not pause; uncertain detection never blocks automation. CLI exit codes: `0` verified, `1` setup/runtime failure, `2` argument error. `--check-only` never creates, updates or removes DSNs.

Primary API references: [ODBC installer configuration](https://learn.microsoft.com/en-us/sql/odbc/reference/syntax/sqlconfigdatasource-function), [profile attribute writes](https://learn.microsoft.com/en-us/sql/odbc/reference/syntax/sqlwriteprivateprofilestring-function), [installer scope](https://learn.microsoft.com/en-us/sql/odbc/reference/syntax/sqlsetconfigmode-function), [shared User DSN views](https://learn.microsoft.com/en-us/troubleshoot/sql/connect/odbc-tool-displays-32-bit-64-bit), [SQLite URI semantics](https://sqlite.org/uri.html).

## Verification

Ordinary tests mock UAC, driver installation, ODBC configuration and connections. Coverage includes driver absence and conflicts, embedded resource integrity, Windows and installer exit codes, registration rechecks, reporting, DSN rollback and concurrent edits, Unicode paths, sidecars and candidate build failures. Packaging tests verify the actual installer and notice bytes in the onefile archive. They also remove Python from runtime PATH, use disposable layouts and exercise Windows console ownership. They never configure `AltiumComponents`.

Optional installed-driver integration:

```powershell
.\tools\setup-odbc\.venv\Scripts\python.exe -m pytest tools/setup-odbc/tests --odbc-integration -p no:cacheprovider
```

This uses disposable databases and a unique `AltiumTest-...` User DSN, including create/repeat/move/check, corrupt-schema rollback, restoration of attribute absence, rejected writes even without the file guard, and no-create behavior. It checks unchanged database bytes and cleans only its own DSN. Missing driver means an explicit skip. Neither the production DSN nor the tracked snapshot is changed. Running executable smoke tests independently uses `--setup-executable <absolute-exe-path>`.

Altium **Connect**, IPN lookup, mappings, symbol placement and footprint transfer remain manual checks; ODBC tests cannot establish them.

For clean-machine acceptance, use a disposable offline Windows x64 VM with the driver absent and a copy of the library. Launch from Explorer under a standard user, approve UAC with administrator credentials, then verify the original user's DSN and Altium connection. Repeat setup to check that it skips installation and preserves the DSN. Repeat with UAC cancelled to check the failure path. Do not use the workstation's production DSN for this test.
