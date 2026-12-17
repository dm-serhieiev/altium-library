# Bundled SQLite ODBC Driver

| Item | Value |
|---|---|
| Publisher | Christian Werner and other authors |
| Release | SQLite ODBC 0.99991 for Windows x64, built with SQLite 3.43.2 |
| Installer | `sqliteodbc_w64.exe` |
| Download | [Original upstream x64 installer](https://ch-werner.hier-im-netz.de/sqliteodbc/sqliteodbc_w64.exe) |
| Release and source | [Upstream download page](https://ch-werner.hier-im-netz.de/sqliteodbc/) and [0.99991 source archive](https://ch-werner.hier-im-netz.de/sqliteodbc/sqliteodbc-0.99991.tar.gz) |
| SHA-256 | `a4804e4f54f42c721df1323c5fcac101a8c7a577e7f20979227324ceab572d51` |
| License | [Verbatim upstream license.terms](license.terms) |

The author describes the driver license as BSD-type. It permits redistribution with existing copyright notices and the verbatim license notice. The installer is redistributed byte for byte and retains its internal notices. SQLite itself is in the [public domain](https://sqlite.org/copyright.html). The source archive also contains the upstream NSIS script for the x64 installer.

The binary was obtained directly from the author's HTTPS endpoint on 2026-12-17. The version was verified from the DLL's file metadata after unpacking the installer without executing it. The binary carries no Authenticode signature, and the upstream page does not publish a SHA-256 for it. The pinned digest records the exact bytes packaged here. Build and runtime compare against this digest. The license and this notice are embedded beside the installer in the PyInstaller archive.
