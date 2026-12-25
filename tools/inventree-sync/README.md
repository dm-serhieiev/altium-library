# inventree-sync

This is the authoritative technical reference for synchronization. See the [Windows user guide](../README.md), [category convention](../../docs/inventree-category-structure.md), [IPN convention](../../docs/ipn-naming-convention.md) and [Altium library convention](../../docs/library-convention.md). Windows ODBC configuration has a separate [setup-odbc reference](../setup-odbc/README.md).

## Overview and architecture

InvenTree is the single source of truth. Synchronization is strictly one-way:

```text
InvenTree REST API
    -> PreparedDataset (validated source records and indexes)
    -> PreparedTables (immutable, database-independent logical tables)
    -> verified SQLite snapshot
    -> Altium DbLib through SQLite ODBC
```

Each eligible Part becomes one row. Each leaf containing eligible Parts becomes one table named exactly after that category. Stock Items, Manufacturer Parts and Supplier Parts do not create additional rows. SQLite is the only backend; generation uses standard-library `sqlite3`.

The application never writes to InvenTree or edits Altium/3D files. It does not parse Markdown as component data, reconstruct category inheritance, derive parameters from IPNs or preserve manual database edits. Each successful synchronization publishes a complete replacement snapshot.

### Internal boundaries

| Module | Responsibility |
|---|---|
| `cli.py` | Arguments, command orchestration, secure input and exit codes |
| `console.py`, `src/run.py` | Frozen Windows console ownership and final pause |
| `reporting.py`, `runlog.py`, `log_format.py`, `validation_report.py` | Stage display, progress, UTF-8 logs and grouped validation reports |
| `transport.py` | Per-client system certificate trust and safe exception classification |
| `config.py` | Fixed configuration location, validation and path resolution |
| `api.py` | Read-only HTTP, authentication, pagination, redirects and retries |
| `adapters.py` | API-specific JSON validation and conversion to internal records |
| `models.py` | Frozen category, Part, parameter, template, schema and table records |
| `categories.py` | Category tree, scope, leaf groups and table-name validation |
| `retrieval.py` | Scoped retrieval and construction of PreparedDataset |
| `schema.py` | Dynamic column discovery from actual Part parameters |
| `library_index.py` | Read-only Altium model catalogs, integrity checks and per-run cache |
| `transform.py` | Model references, paths and textual unit formatting |
| `validate.py` | Logical export, identifier, row and model-conflict checks |
| `sqlite.py` | In-memory validation, snapshot writing, verification and publication |

Raw API JSON stays in the HTTP/adapter boundary. `prepare_tables(dataset, layout)` remains a separate Python API: no HTTP, SQL, output directories or database writes. Its only filesystem work reads referenced Altium libraries and checks their paths. It returns complete prepared tables or raises a contextual error.

`PreparedDataset` contains the category tree, root PK, scope PKs, Parts indexed by PK, parameters indexed by Part PK and template PK, referenced templates indexed by PK, and leaf-category groups. Frozen records/read-only mappings retain original source text. `PreparedTables` contains immutable schemas, rows and an exclusion report. The report stays outside SQLite.

The logical records are `ColumnDefinition(name, template_pk)`, `TableSchema(category_pk, name, category_path, columns)`, `PreparedTable(category_pk, name, category_path, columns, rows)` and `PreparedTables(tables, exclusions=Exclusions())`. A technical column has `template_pk=None`; a dynamic column has its positive template PK. Collections are tuples; prepared rows are read-only mappings of `str` to `str | None`.

Public pipeline entry points are `retrieve_dataset(config_path, auth=None)` (accepting a path or Config object), `build_table_schemas(dataset)`, `prepare_tables(dataset, layout)`, `validate_sqlite_tables(prepared)` and `write_sqlite_database(prepared, destination)`. Basic-mode Python callers must supply the runtime `HTTPBasicAuth`; retrieval does not prompt for it. `ExportValidationError` is the logical validation base, with `SchemaError`, `ModelReferenceError` and `LibraryParsingError` specializations; publication failures use `DatabaseError`. No stage returns a partial result after failure.

## Project structure and development environment

```text
tools/
├── config.toml                 # tracked, credential-free settings
├── logs/                       # runtime only, ignored
├── inventree-sync.exe          # tracked verified executable
└── inventree-sync/
    ├── README.md
    ├── pyproject.toml
    ├── build.ps1
    ├── .venv/                  # ignored; dev, tests and builds
    ├── build/                  # ignored; unique candidates
    ├── src/run.py
    ├── src/inventree_sync/
    └── tests/
```

Use Python 3.11+. HTTP uses Requests, urllib3 2.x and truststore 0.10.5. The test extra includes pytest and trustme for loopback certificates. Dependency versions and test/build extras are defined in [pyproject.toml](pyproject.toml). PyInstaller is build-only. From the repository root:

```powershell
python -m venv tools/inventree-sync/.venv
.\tools\inventree-sync\.venv\Scripts\python.exe -m pip install -e './tools/inventree-sync[test,build]'
.\tools\inventree-sync\.venv\Scripts\python.exe -m inventree_sync --help
.\tools\inventree-sync\.venv\Scripts\python.exe -m pytest tools/inventree-sync/tests -p no:cacheprovider
```

Reuse this environment for development, tests and builds. The ODBC utility has its own package, environment and build; neither project imports the other.

## Configuration

Frozen execution reads only `Path(sys.executable).resolve().parent / 'config.toml'`. Source execution resolves repository `tools/config.toml` from the module location. Neither mode searches cwd, parent directories or PyInstaller extraction. There is no public configuration-path argument. Internal explicit-path loading remains available for tests.

A missing file fails with code `2` and points to the [user guide](../README.md). Runtime never generates or edits configuration. The repository ships a ready-to-use [config.toml](../config.toml). Preserve any previous local overrides separately before updating your checkout.

```toml
[inventree]
base_url = "https://inventree.sepulkarium.kpi.ua/"
auth = "basic"
connect_timeout = 10
read_timeout = 60
retries = 3

[scope]
root_category_path = ["Electronic Components"]

[sync]
output = "../database/components.sqlite"
dblib = "../database/Components.DbLib"

[libraries]
symbols = "../symbols"
footprints = "../footprints"
```

All relative filesystem paths are relative to the TOML directory; absolute paths are accepted. `sync.dblib` anchors model paths and need not exist yet. Configuration contains no copied category schemas, units, choices, current leaf lists or component data. Unknown settings/sections are errors.

`inspect` needs only the InvenTree and scope sections. `validate` and `sync` also require every sync/library field. Output must end in `.sqlite` or `.sqlite3`, case-insensitively. Other extensions and paths overwriting configuration or DbLib fail before authentication, retrieval or writes. There is no backend selector or active/template/virtual Part filter.

The tracked file contains settings only. Parsing never reads credentials or prompts. Keep passwords, usernames and tokens out of Git. The optional `token_env` value is a variable name.

Use the server URL without the appended `/api/`; deployment subpaths are supported. Embedded credentials, query strings and fragments are forbidden. Timeouts are finite positive seconds; retries is a non-negative integer (defaults shown above). Scope is a nonempty array of nonblank exact category-name segments. No all-database scope syntax exists.

## Command-line interface

```powershell
.\tools\inventree-sync.exe
.\tools\inventree-sync.exe sync
.\tools\inventree-sync.exe inspect
.\tools\inventree-sync.exe validate
.\tools\inventree-sync.exe sync --verbose --no-color
.\tools\inventree-sync.exe --help
```

| Command | Work performed | Output effects |
|---|---|---|
| Default / `sync` | Retrieve, prepare, validate, generate, verify and publish | Replace configured SQLite on success |
| `inspect` | Retrieve and validate source structure/scope, then summarize | No SQLite output; not complete export validation |
| `validate` | Retrieve, prepare and exercise the full SQLite export in memory | No database file, output directory or destination lock |

Validation checks the actual SQLite engine's schema/size limits, not only Python rows. Help needs no configuration or authentication. Only actual commands create a log.

### Stages, progress and logs

`sync` runs eight stages. `inspect` stops after stage 4 and `validate` stops after stage 7.

1. **Loading configuration** checks settings and paths.
2. **Connecting to InvenTree** establishes the connection, verifies TLS where applicable and authenticates on the first required category request. This stage includes credential retries and available version headers.
3. **Retrieving categories** consumes that response, follows category pagination and resolves the configured root and scope. The category stage starts after the successful protected response. A connection failure marks it as skipped. Errors decoding or validating category data in this stage are reported as category retrieval failures.
4. **Retrieving components** fetches scoped Parts with their nested parameters.
5. **Preparing and validating data** validates identifiers, model references and parameter values and prepares eligible rows.
6. **Generating SQLite snapshot** generates the snapshot. Disk publication retains a separate in-memory preflight before staging.
7. **Verifying SQLite snapshot** checks integrity, schema and values. `validate` runs stages 6 and 7 in memory.
8. **Publishing database** atomically replaces or creates the verified database. A later cleanup failure keeps exit code 4 and records the published database.

The first category response serves both stages 2 and 3. This sequence adds no API requests. The log records durations for stages that ran.

The application title and `Synchronization summary` use left-aligned cyan headings between `=` rules. Both rules use one column fewer than the startup terminal width. When the width is unavailable, the terminal-size fallback is 80 columns. The title wraps in narrow terminals. A blank line follows each heading. Summary statuses use the same label and message columns as stage statuses. The Explorer exit prompt has a blank line above it.

Headings and [INFO] use cyan, [OK] green, [SKIP] gray, [WARNING] yellow and [ERROR] red. Details use light gray. Errors go to stderr. Dependent steps are marked skipped. `--no-color`, NO_COLOR or redirected output suppress color. `--verbose` adds paths, server version headers, pagination and exception types.

A throttled, single-line progress display measures accepted component pages, processed Parts, inserted rows and verified tables. With a validated count it shows the fraction, rate and estimated time when space permits. Without a count it shows accepted components and elapsed time. A terminal success message follows the corresponding checks. Retries never advance counters. During a category or component HTTP request, a throttled ASCII spinner displays the monotonic waiting time. On later pages the line retains the accepted count and percentage when known. The animation worker stops before the next status or credential prompt, including on failure and cancellation. Redirected output, CI and non-interactive runs receive occasional plain-text waiting and progress messages. `--no-color` controls colors independently of the spinner.

Every command opens a unique UTF-8 log in `tools/logs/` next to the configuration, including runs that fail to load it. Exclusive creation handles simultaneous runs. The header gives the application version, start date and timezone, command, repository root, configured paths and available connection settings. The standard installation derives the root from the parent of the `tools` directory. Files inside that root use relative paths. Files outside it keep absolute paths.

Logs are plain text with a preferred width of 100 columns and four-space indentation. Major headings use `=` and subsections use `-`. Field labels end immediately with a colon. The session header, excluded categories and summary use aligned value columns with padding after the colon. Execution events use local `[HH:MM:SS]` timestamps and an aligned status column. The log records the date and offset again when either changes. Subordinate `Label: value` fields use a single space after the colon and start beneath the event message. Each stage begins after a blank line. The first available InvenTree and API versions are shown once.

Search the `COMPONENT VALIDATION REPORT` by IPN in `Component` or by `Part PK`. All issues for a Part appear together under its category. A category heading shows the leaf name and full path between `-` rules. Rows of `.` separate components within the category. The preferred widths are 100 columns for the report, 92 for categories, 84 for components, 76 for issue headings and 68 for details. Each nested level has four additional columns of margin on each side. Values align within their field group. Ordinary text wraps at word boundaries with continuations aligned under the value. Category paths wrap at ` / ` boundaries when a segment fits. Long IPNs, file paths and CAD references stay intact on continuation lines and may exceed the preferred width.

Issue headings identify the affected Altium parameter and failure. The details include the assigned value, library file, required format, canonical spelling or corrective guidance where applicable. `Expected model` appears when it cannot be determined from the assigned value. The component block includes the Part PK. `FATAL` identifies blocking errors and `EXCLUDED` identifies recoverable exclusions. The `EXCLUDED CATEGORIES` section gives category paths, PKs and counts. The synchronization summary groups component, database, validation, authentication and execution statistics. Secrets, ANSI sequences and animation frames stay out of the log.

Retention keeps the 20 newest completed logs by modification time. Only regular, single-link files with matching filenames and recognized headers and footers qualify. Retention also recognizes completed logs in the earlier layouts. Active or interrupted runs and unrelated files are left alone. File identity is rechecked before removal. Logging failures issue a warning and leave the database workflow in control of the exit code. The final summary gives the actual log path when available.

#### Example log

This excerpt uses synthetic components and shows selected execution events.

```text
====================================================================================================
ALTIUM LIBRARY - INVENTREE SYNCHRONIZATION
====================================================================================================

Application:                  inventree-sync 0.1.0
Started:                      2026-12-25 16:13:34 +02:00
Command:                      sync
Repository root:              C:\Work\altium-library
Server:                       https://inventree.example.com/
Authentication:               Username/password
Configuration:                tools\config.toml
Database:                     database\components.sqlite

====================================================================================================
EXECUTION LOG
====================================================================================================

[16:13:36] [OK]      Categories retrieved.
                     Root category: Electronic Components
                     Root category PK: 1
                     Categories retrieved: 36
                     Categories in scope: 36

[16:13:45] [OK]      Component data retrieved.
                     Components: 5066
                     Populated leaf categories: 6

[16:13:46] [WARNING] Components excluded from export: 2.
                     Missing library files: 1
                     Missing footprints: 1
                     Missing Altium parameters: 1

====================================================================================================
COMPONENT VALIDATION REPORT
====================================================================================================

    --------------------------------------------------------------------------------------------
    CATEGORY: RF ICs
    (Electronic Components / Active Components / Integrated Circuits / RF ICs)
    --------------------------------------------------------------------------------------------

        Component:  IC-RF-CMX7364Q1
        Part PK:    2449
        Status:     EXCLUDED
        Issues:     2

            Issue 1: Altium Symbol library not found
                Assigned value:      RF:CMX7364Q1
                Library file:        symbols\RF.SchLib
                Recommended action:  Check the library directory and the assigned
                                     library basename.

            Issue 2: Altium Footprint not found in library
                Assigned value:  QFP_Packages:LQFP-64
                Library file:    footprints\QFP_Packages.PcbLib

        ....................................................................................

        Component:  IC-RF-CMX994GQ4
        Part PK:    2450
        Status:     EXCLUDED
        Issues:     1

            Issue 1: Empty Altium Symbol reference
                Required format:  Library:Model


====================================================================================================
EXCLUDED CATEGORIES
====================================================================================================

Category:                     RF ICs
Category path:                Electronic Components / Active Components / Integrated Circuits /
                              RF ICs
Category PK:                  7
Source components:            2
Eligible components:          0
Excluded components:          2
Reason:                       All components in this category were excluded. No table was created.


====================================================================================================
SYNCHRONIZATION SUMMARY
====================================================================================================

Result:                       SUCCESS WITH WARNINGS
Database publication:         Replaced previous snapshot

Components
----------------------------------------------------------------------------------------------------
Retrieved:                    5066
Exported:                     5064
Excluded:                     2

Database
----------------------------------------------------------------------------------------------------
Tables created:               5
Categories excluded:          1
Database size:                0.92 MB

Validation
----------------------------------------------------------------------------------------------------
Affected components:          2
Total issues:                 3

    Exclusion reasons
    Missing Altium parameters:    1
    Missing footprints:           1
    Missing library files:        1

Authentication
----------------------------------------------------------------------------------------------------
Attempts:                     1
Retries:                      0

Execution
----------------------------------------------------------------------------------------------------
HTTP retries:                 0
Warnings:                     4
Errors:                       0
Elapsed time:                 24.7 s
Exit code:                    0

====================================================================================================
```

## InvenTree API and authentication

The retrieval contract covers **InvenTree 1.5.6 / API 530** and **1.7.3 / API 570**. The [1.7.3 version](https://github.com/inventree/InvenTree/blob/1.7.3/src/backend/InvenTree/InvenTree/version.py) and [API revision](https://github.com/inventree/InvenTree/blob/1.7.3/src/backend/InvenTree/InvenTree/api_version.py) were checked against the tagged upstream source. The required response fields and filters remain compatible with the [1.5.6 Part API](https://github.com/inventree/InvenTree/blob/1.5.6/src/backend/InvenTree/part/api.py) and [serializer contract](https://github.com/inventree/InvenTree/blob/1.5.6/src/backend/InvenTree/common/serializers.py).

| 1.7.3 source | Contract checked |
|---|---|
| [Routes](https://github.com/inventree/InvenTree/blob/1.7.3/src/backend/InvenTree/InvenTree/urls.py), [category and Part lists](https://github.com/inventree/InvenTree/blob/1.7.3/src/backend/InvenTree/part/api.py) and [serializers](https://github.com/inventree/InvenTree/blob/1.7.3/src/backend/InvenTree/part/serializers.py) | Category pk/name/parent, Part pk/IPN/category, category and cascade filtering |
| [Parameter option](https://github.com/inventree/InvenTree/blob/1.7.3/src/backend/InvenTree/common/filters.py) and [serializers](https://github.com/inventree/InvenTree/blob/1.7.3/src/backend/InvenTree/common/serializers.py) | parameters=true includes actual parameters. template_detail is included by default with pk, name and units |
| [REST settings](https://github.com/inventree/InvenTree/blob/1.7.3/src/backend/InvenTree/InvenTree/settings.py) and [authentication](https://github.com/inventree/InvenTree/blob/1.7.3/src/backend/InvenTree/users/authentication.py) | DRF limit/offset pagination, Token and Basic authentication, subject to server policy and MFA |
| [Version middleware](https://github.com/inventree/InvenTree/blob/1.7.3/src/backend/InvenTree/InvenTree/middleware.py) | Read X-InvenTree-Version and X-InvenTree-API from existing responses when available |

[API 570 fixtures](tests/fixtures/api570.json) exercise the relevant fields and pagination. This is source and fixture verification. No authenticated deployment check was performed. Run `inspect` and `validate` locally to confirm access, visibility and data quality. No version probe, negotiation or endpoint fallback is performed.

### Authentication and transport

Basic authentication uses `input()` for the username and secure `getpass()` for the password. The CLI passes `HTTPBasicAuth` explicitly through retrieval. Check blank values, colon in the username, control characters and the required Latin-1 encoding before issuing a request. An interactive user can correct invalid input locally. EOF, unavailable secure input and Ctrl+C end credential entry. Credentials are held in memory for the run and redacted from logs.

In Token mode the CLI reads the configured process variable, default `INVENTREE_API_TOKEN`, before offering a hidden prompt in an interactive console. A rejected token can be replaced through secure input without writing the environment variable. Non-interactive Token mode requires a valid local token. Library callers supply credentials or use the environment without interactive acquisition.

After a confirmed initial credential rejection, the CLI offers up to three server attempts in total, each with a fresh HTTP session. Basic offers the previous username as the default and requests a new hidden password. Press Enter to retain the username or type another. Local corrections consume no server attempt. The retry budget is independent of HTTP retries and the CLI keeps the configured authentication mode. Three rejected attempts or a rejected token in non-interactive execution yields code 3. Cancellation in the credential prompt yields code 2.

The first successful protected category response confirms authentication and hands its payload to category retrieval. The CLI never probes usernames or authenticates with a separate request. Any access failure after a category page was accepted aborts retrieval under the current credentials. When the server supplies an explicit rejection, use a generic Basic message for unknown usernames and incorrect passwords. Recognized token diagnostics include invalid, expired and revoked tokens. A bare 401, an unrecognized detail or a challenge alone is ambiguous and yields an authentication diagnostic without prompting again. An explicit MFA restriction identifies an unsupported method for that account. Permission failures never prompt for new credentials. See [DRF authentication](https://raw.githubusercontent.com/encode/django-rest-framework/3.16.1/rest_framework/authentication.py) and [InvenTree token validation](https://git.invenhost.com/inventree/InvenTree/commit/04c1a73697d8fc825434a3bd50331aa7a68b1316).

Use HTTPS. Explicit HTTP sends credentials without encryption. The HTTPS adapter creates a [truststore.SSLContext](https://truststore.readthedocs.io/en/latest/) for the session with required certificate and hostname checks. Windows uses its native certificate store, including trusted enterprise roots distributed by Group Policy. No global SSL injection, private CA bundle, trust-store edits or insecure fallback occurs. A public or private CA must be trusted by the operating system. On verification failure check the configured hostname, validity dates, local clock, server chain and Windows trust policy. Diagnostics use nested exception types and certificate codes where available. Unknown causes remain generic. Authenticated redirects are refused. The client disables implicit environment/netrc authentication and environment proxy/TLS overrides, clears cookies, closes responses and closes its session. Errors must not expose Authorization headers, credentials, response bodies or redirect secrets.

### Requests, pagination and failures

1. Fetch all accessible categories from `/api/part/category/`, including every page.
2. Resolve the exact configured full category path to one root PK.
3. Fetch `/api/part/` with `category=<root_pk>&cascade=true&parameters=true` on **every page**.

Do not download all Parts and discard those outside scope. No separate parameter/template calls, per-Part requests or automatic fallback belong in this workflow. Low-level diagnostic/unfiltered iterators are not the synchronization strategy. Normal request count is category pages plus scoped Part pages, excluding retries.

Accept unpaginated arrays or paginated `results`/`next` responses with optional count. Follow all pages; reject malformed structures, duplicate records, repeated/cyclic URLs, inconsistent counts and empty intermediate pages. Next-page URLs must retain the API origin and endpoint. All three Part filters must occur exactly once with unchanged values. Query reordering cannot bypass cycle checks.

Retry HTTP `429`, `500`, `502`, `503`, `504` up to the configured retries after the initial attempt. Respect valid Retry-After seconds/dates with a 60-second maximum; excessive delays fail. Otherwise use bounded exponential backoff. DNS, TCP, connection and read timeouts, and TLS failures have separate diagnostics. HTTP 429 reports throttling, 500 reports an internal server error and 502/503/504 report temporary unavailability. These failures never trigger a credential prompt. Authentication, permission, HTTP, pagination and unsupported response errors never mean an empty dataset.

## Data retrieval and source validation

Adapters produce typed records. Every Part must contain a parameters list (empty is structurally valid). Each actual parameter needs positive integer identifiers, a matching Part model_id, a template reference and nested template_detail with matching PK, textual name and units. If model_type is supplied, it must be part.part. Booleans are not integer identifiers.

Build shared indexes from nested data. Duplicate parameter PKs, duplicate template assignments on a Part, conflicting name/units for one template PK, missing nested metadata or inconsistent references fail. Choice/default/category-assignment metadata does not define the schema.

Use textual `Parameter.data`, never data_numeric. Null and empty string become Python None; all other text, including whitespace-only text, remains intact. Numeric JSON parameter values are not silently stringified. PreparedDataset retains this source representation.

Strict retrieval, including `inspect`, checks source identifiers during grouping. The export path collects independent `ValidationIssue` records during preparation. Ambiguous topology, malformed payloads, out-of-scope Parts and inconsistent indexes or template metadata stop processing immediately.

The complete accessible category tree must have unique PKs, valid parents and no cycles. Resolve scope by exact full path. Determine leaves from the whole accessible tree. Every returned Part must have a known in-scope category, belong directly to a leaf and have a nonblank IPN. Server filtering does not replace these checks. Part PKs and case-insensitive IPNs must be globally unique. An export with no Parts fails.

InvenTree applies category parameters and inheritance to concrete Parts. Consume their actual assignments; never reconstruct inheritance locally. Permissions can hide categories/children, and paginated reads are not a transactional server snapshot.

### Component exclusions

`sync` and `validate` check `Altium Symbol` and `Altium Footprint` independently for every Part. Exclude the Part when an assignment is missing, blank or malformed, when the required library file is missing, or when the exact model is absent from a verified catalog. A case-only match is an exclusion and the log lists the canonical name. `inspect` stops after source checks.

An unreadable, corrupt or unsupported existing library or an unreliable model enumeration is fatal. Check global IPNs, parameter ownership, template metadata and ordinary values on the entire source. Ambiguous assignments, unrepresentable relative paths, conflicting exported models and schema conflicts are also fatal. Retrieval, SQLite verification and publication safeguards apply even when other Parts were skipped.

Stage 5 reports the counts of successfully indexed libraries and models by kind. Exclusion warnings and the final summary group issues by cause and count each skipped Part once by PK. A skipped category counts only when it had source Parts and all were excluded. Each model issue and each skipped category adds one warning. The log includes Part PK, IPN, category path, parameter, original reference, library path, cause and case-only matches where available. Category records include the name, full path, source count and reason.

`validate` reports exportable rows and tables, then verifies the eligible snapshot in memory. `sync` reports rows actually published. A successful sync with exclusions returns 0 and prints `[WARNING]  Synchronization completed with warnings.` The new snapshot replaces the previous one in full. Skipped Parts, columns unique to them and tables with no eligible Parts disappear. If no Part qualifies anywhere, both commands fail with code 2 before SQLite generation and the existing database stays untouched.

## Category and schema processing

Only leaves containing eligible Parts produce tables. The standalone `build_table_schemas(dataset)` describes the unfiltered source without a library layout. Export uses `prepare_tables(dataset, layout)` to select Parts before column discovery. Table names preserve exact leaf names without path prefixes, sanitization, renaming or truncation, and must fully match:

```regex
[A-Za-z][A-Za-z0-9]*(?: [A-Za-z0-9]+)*
```

Names must be unique under casefold across exported branches. The SQLite sqlite_ prefix is reserved (underscores also fail the regex). There is no separate 64-character limit or reserved-word blacklist: a name such as Select is safely quoted. Engine limits still apply. Invalid names on non-exported empty categories do not create table-name errors.

For each exported leaf, take the union of templates referenced by actual parameters on eligible Parts. Validate all references **before** excluding these exact names:

```text
KiCad Symbol
KiCad Footprint
Altium Symbol
Altium Footprint
```

Retain all source parameters/templates in PreparedDataset. KiCad values are ignored by Altium transformation. Altium parameters are mandatory source-only inputs, resolved independently of exported columns.

Validate key/object PK agreement and each parameter's ownership/reference even for excluded CAD parameters. Export requires Part.IPN, positive Part.pk and both Altium assignments; it does not reimplement InvenTree's required/default logic for ordinary category parameters.

| Technical column, in order | Source |
|---|---|
| IPN | Part.IPN, unchanged |
| Library Ref | Parsed symbol name |
| Library Path | Symbol library path relative to DbLib |
| Footprint Ref | Parsed footprint name |
| Footprint Path | Footprint library path relative to DbLib |
| InvenTree PK | Part.pk as canonical positive decimal text |

Ordinary columns follow in ascending template PK order; tables use category PK order and rows Part PK order. An ordinary parameter on any eligible Part contributes a column. Other rows without it get None.

Ordinary names retain template spelling and allow Unicode/punctuation. Reject empty names, leading whitespace, control characters U+0000–001F/U+007F–009F and case-insensitive collisions with other columns or technical names. Do not trim trailing whitespace or rename invalid fields. No fixed 64-character limit applies. An ordinary InvenTree PK parameter is a conflict, not an alternative source.

## Data transformation

IPN is the component identifier; Part.name is never a fallback. Do not generate IPNs or parse them to recreate Value, Package or characteristics. InvenTree PK comes only from positive Part.pk as canonical text matching `[1-9][0-9]*`; it is globally unique across tables, not the SQLite primary key, and gets no extra index.

Description, Comment and other ordinary fields exist only when actual parameters supply them. Do not copy Part.description or synthesize Comment from Value. The schematic symbol's configured Comment uses `=Value`.

### Text and units

Format only ordinary values using Parameter.data and ParameterTemplate.units. Do not format technical fields or excluded CAD values. Preserve the source dataset; the writer preserves prepared strings exactly.

| Source data | Units | Prepared value |
|---|---|---|
| 0603 | empty | 0603 |
| =example | empty | =example |
| 10k | ohm | 10kohm |
| 10k ohm | ohm | 10kohm |
| 10 kΩ | ohm | 10kΩ |
| 100n | F | 100nF |
| 10u F | F | 10uF |
| 0.125 | W | 0.125W |
| 1 % | % | 1% |
| 125 | °C | 125°C |
| 2 k N m | N m | 2kN m |
| 10mV | V | 10mV |
| 1% | % | 1% |
| 1E3 | empty | 1E3 |
| null or empty string | any | None |
| whitespace only | any | unchanged whitespace |

Without units, preserve nonempty text verbatim. With units, recognize a signed scalar decimal magnitude (dot/comma, optional scientific notation) and inspect its suffix without numeric conversion. Join the magnitude, any SI prefix and the unit without separating whitespace. Use the metadata unit when absent and preserve the spelling of compatible suffixes, including ohm/Ω/Ω. Keep decimal precision, prefix case, surrounding whitespace on scalar values and internal spaces in custom compound units such as N m.

Recognized bases: V, A, F, H, W, Hz, s, m, g, K, °C, %, ohm, Ω, Ω. Prefixes: q r y z a f p n u µ μ m c d da h k M G T P E Z Y R Q. Exact custom units, optionally SI-prefixed, also work (rpm/krpm). This is suffix compatibility, not dimensional analysis/conversion.

Unknown/conflicting suffixes, non-scalar expressions with units, ambiguous bare m where not recognized as metres, and units with surrounding whitespace fail. Letter-decimal engineering text such as 4K7/4n7 is not a scalar for this formatter: keep display Value unitless and put numeric 4.7k/4.7n in the corresponding electrical parameter. Ranges with Hz are unsupported; see the [category metadata issue](../../docs/inventree-category-structure.md#питання-для-окремого-узгодження).

Errors include Part PK/IPN, category, template PK/name, source value and units. Never return partial tables or substitute placeholder strings None, NaN or NULL.

## Altium model references

Every exported Part requires two unambiguous, nonblank assignments. For example, a resistor can use the following pair.

```text
Altium Symbol = Passives:Resistor
Altium Footprint = Resistors:RES-0603
```

`parse_model_ref(value, kind)` requires two nonblank portions separated by exactly one colon. The library portion must be a safe Windows file basename. It rejects directory separators, path components, reserved device names, invalid filename characters and control characters. An extensionless name without periods gets `.SchLib` or `.PcbLib` according to model type. When a period is present, use the exact extension for the model type.

Model names are identifiers. Short names such as `R`, mixed-case names such as `MiniMELF`, and names with spaces or punctuation are supported. The parser rejects controls and preserves all accepted characters and their case. It takes the library only from the explicit assignment. See the [library convention](../../docs/library-convention.md#accepted-reference-syntax) for the syntax and engineering recommendations.

LibraryLayout requires absolute native Paths for DbLib, symbols and footprints, resolved by the caller. Resolve the file under the configured library directory and verify a regular file with `stat()`, caching each library check per preparation. Emit Windows-backslash paths relative to the **DbLib parent directory**. Standard examples: `..\symbols\Passives.SchLib` and `..\footprints\Resistors.PcbLib`. Different drives/shares that cannot be expressed relatively fail; no absolute fallback exists.

With the standard layout, `Diodes:MiniMELF` produces `MiniMELF` in `Footprint Ref` and `..\footprints\Diodes.PcbLib` in `Footprint Path`. Within each model kind, exported model names must be unique case-insensitively across different libraries. Reusing the same model from the same library is valid. Symbol and footprint namespaces are separate. Model names must match the canonical name in the assigned file exactly, including case. Keep the source spelling in exported fields.

### Read-only library indexing

The pinned [pyAltiumLib 0.8.1](https://pypi.org/project/pyaltiumlib/) runtime dependency reads the catalog of each referenced `.SchLib` or `.PcbLib` using `pyaltiumlib.read()` and `list_parts()`. The utility owns the read-only stream and closes it even if parsing fails. A cache keyed by model kind and resolved path stores only model names and a case-folded lookup for diagnostics. It is discarded when the export finishes. Only explicitly referenced libraries are loaded, with one parser invocation per cache key, including failed parses.

The index checks the reader's header and declared model count, the OLE model storage count and container diagnostics. Missing count metadata, duplicate names or an incomplete enumeration stop publication. Known warnings about unsupported drawing records can be logged when the catalog remains valid. Other structural or unclassified parser warnings fail validation. Stage 5 keeps its component progress and records bounded diagnostics for each library in the run log.

Validation covers name membership and the integrity of the catalog used for that check. Its coverage depends on the library formats and naming encodings supported by the pinned reader. Check graphics, pin types, pads, placement, 3D models and electrical or mechanical compatibility in the design workflow.

## SQLite database

All columns are TEXT. The six technical columns are NOT NULL; IPN is PRIMARY KEY COLLATE NOCASE. Missing optional values become SQL NULL. Python global casefold IPN validation is stricter than SQLite's ASCII NOCASE. Canonical InvenTree PK values must also be globally unique. No auxiliary user tables, extra technical columns or InvenTree PK index are generated.

Validate identifiers, quote them with SQLite double quotes and escape embedded double quotes. Parameterize every value. Preserve textual leading zeros, exponents, percentages and equals signs without coercion/truncation.

Direct writer calls validate manually constructed PreparedTables too. In-memory validation creates the real schema and inserts every row with the installed engine. Integrity/schema/value checks are shared with disk verification. Engine limits produce errors, never silent omission.

The writer rejects an empty export/table, duplicate category PKs, wrong technical columns, CAD source columns, invalid template PKs or malformed rows. Row keys must exactly match column order; all non-null values must be strings and technical values nonblank. Writing does not reformat units, reparse model references or reconstruct source data.

## Database publication and recovery

Close Altium and other consumers first. The destination lock coordinates only inventree-sync processes; it cannot coordinate external readers or remove races with other applications.

1. Validate the export; acquire exclusive `<destination>.sync.lock` with ownership information. Never automatically expire or steal an existing lock.
2. Create unique staging in the destination directory. Build the whole snapshot in a transaction with DELETE rollback journaling and synchronous=FULL.
3. Commit and close. Reopen staging read-only; verify integrity_check, journal mode, exact tables/columns/constraints/primary-key collation and every row/value/NULL. Reject unexpected objects or data.
4. Close verification. Under the lock, inspect destination -wal, -shm and -journal **without opening the published database**. Every filesystem entry, including empty files, directories and dangling symlinks, blocks publication. Inspection failures also block it, even without an existing destination.
5. Publish with same-directory os.replace. Clean only owned staging artifacts and the owned lock, checking lock identity before removal.

Staging uses a unique `.<destination>.<random>.staging.sqlite` file. Verification requires `PRAGMA integrity_check = ok`, DELETE mode, ordered `table_xinfo` definitions (types, nullability, defaults, PK and hidden flags), and the single primary-key index/collation through `index_list`/`index_xinfo`. Compare all columns and row counts in IPN order using SQLite's ASCII NOCASE ordering. The writer may create the destination directory; in-memory validation never does.

Failures before replacement preserve existing database bytes. Windows sharing failures are reported; never force-close consumers. A post-replacement cleanup failure must identify that publication already occurred. Replacement alone does not guarantee safety for an actively used database.

Never checkpoint, repair or remove external journals. A sidecar blocks with code 4. Let the owning application complete normal transactions/recovery and journal cleanup; do not delete journals to bypass protection.

### Recovery procedure

- Configuration/data errors: correct the source or setting, then retry; do not patch the generated database to hide errors.
- API/auth/network errors: restore access and retry. Before publication the CLI can report a preserved offline file when the destination is readable, has a SQLite header with rollback journal format and page-aligned size, and no sidecars are detected. This is a presence check, separate from the writer’s full verification.
- External locks/journals: close consumers normally and allow their recovery to finish; do not remove their files.
- Abandoned sync lock: verify the recorded owner is stopped and no synchronization to this destination is running; PID reuse is possible. Only then may an operator remove that stale lock and positively identified abandoned staging artifacts. Age alone is insufficient. Never delete the published database or its external journals. Retry to build a new snapshot.

### Tracked offline snapshot

[database/components.sqlite](../../database/components.sqlite) is an intentional tracked, verified offline snapshot, potentially older than InvenTree. A successful export removes obsolete rows/columns/tables and overwrites manual edits. There is no reverse synchronization.

Before tracking an update, verify integrity, expected schema/content and absence of journal dependencies. Do not fabricate sample data when production is unavailable. Other databases, stages, sidecars, locks and runtime logs remain ignored. Runtime/build/CI never commit or push.

## Altium integration

[Components.DbLib](../../database/Components.DbLib) uses DSN=AltiumComponents through MSDASQL. The independent [setup utility](../setup-odbc/README.md) configures a Windows x64 User DSN for existing database/components.sqlite. It reads no TOML and does not follow custom sync.output. Use the standard location with this utility or manage a different connection manually.

Configure mappings manually:

| SQLite field | Altium role/target |
|---|---|
| IPN | Component lookup key |
| Library Ref | [Library Ref] |
| Library Path | [Library Path] |
| Footprint Ref | [Footprint Ref] |
| Footprint Path | [Footprint Path] |
| InvenTree PK | Ordinary InvenTree PK, without brackets |
| Value and other ordinary columns | Corresponding component parameters |

Symbol Comment uses =Value; no synthesized Comment column is needed. An explicit ordinary Comment parameter exports normally. Category changes/reclassification can replace tables and require manual DbLib mapping changes; template renames similarly change fields. Neither executable rewrites mappings.

ODBC verification does not prove Altium placement or every table mapping. Manually check Connect, IPN lookup, parameters, symbol placement and footprint transfer.

## Building the Windows executable

From Windows with Python 3.11+:

```powershell
.\tools\inventree-sync\build.ps1
```

If execution policy blocks scripts, use a process-only invocation:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\inventree-sync\build.ps1
```

The script resolves paths from PSScriptRoot; -Python selects the interpreter for initial environment creation. It uses the single ignored .venv, checks Python 3.11+, installs test/build extras and runs the full suite. It bundles the native truststore backend, pyAltiumLib, olefile, svgwrite and the library reader distribution metadata with license notices. PyInstaller builds a unique onefile console candidate from src/run.py under build/. The build runs executable smoke tests before atomically replacing tools/inventree-sync.exe. Failures preserve the old executable. Clean only owned candidates; no launcher, permanent distribution directory or archive is produced.

Frozen execution needs no Python installation. Console ownership detection keeps Explorer-owned interactive consoles open for Enter on success/help/errors, preserving exit codes. Account for the PyInstaller parent/child pair. Existing terminals, redirected streams and CI never pause; uncertain detection must not block automation.

The [Windows workflow](../../.github/workflows/inventree-sync-windows.yml) uses Python 3.11 and uploads the final executable directly. It never commits, pushes or builds the independent ODBC utility.

## Testing

Ordinary tests use anonymized fixtures and mocks without production credentials, live InvenTree, ODBC or Altium. Local TLS tests use a temporary private CA trusted only within a test context, plus untrusted and mismatched certificates. No Windows root is installed. They cover HTTP/auth/pagination/retries, nested metadata/scope, mixed schemas/exclusions, model references/paths, text/units, direct writer validation, lock/sidecar failures, previous snapshot preservation, configuration, CLI, console and build policies. Library-reader mocks cover cache reuse, incomplete catalogs, access errors and parser diagnostics. Integration tests index the repository libraries in read-only mode and check representative canonical names.

Real executable tests are opt-in outside builds with `--sync-executable <absolute-exe-path>`; see [tests/conftest.py](tests/conftest.py). They use disposable layouts/unrelated cwd, missing/invalid config, help/errors, loopback TLS rejection, real secure Basic and Token retries, structured logs, console colors, live waiting and measured progress, and terminal/Explorer scenarios. They copy representative libraries into a disposable layout and check exact name export, case mismatch and a fatal unreadable catalog. Never use production credentials or modify tracked outputs. Report platform prerequisite skips. Native ODBC integration belongs to the [setup-odbc suite](../setup-odbc/README.md#verification).

## Error handling and exit codes

| Code | Meaning |
|---|---|
| 0 | Success, including a verified export with component exclusions |
| 1 | Unexpected internal/runtime failure |
| 2 | Configuration, input or source/export validation error, including a library indexing failure or no eligible Parts |
| 3 | API, authentication, authorization or transport failure |
| 4 | Database, filesystem, lock, verification or publication failure |

Expected failures are concise and contextual, with Part PK/IPN, category PK/path, template PK/name and affected paths where applicable. Normal unexpected-error output does not expose tracebacks or secrets. Failure must not be presented as a successful empty export or successful offline synchronization.

## Limitations

The application supports the documented response contract, not arbitrary API schemas or automatic fallbacks. It cannot see permission-hidden children or guarantee transactional consistency across server requests. Library validation covers catalog membership. Pin compatibility, geometry and electrical interchangeability require engineering verification. Unit formatting is limited scalar suffix handling. Category/IPN engineering conventions are human-maintained, not runtime data generators. SQLite tests do not establish installed-driver or Altium compatibility.
