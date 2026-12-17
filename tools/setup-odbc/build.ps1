param([string]$Python = 'python')

$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT' -or -not [Environment]::Is64BitProcess) { throw 'Build using a 64-bit PowerShell host on Windows x64.' }
$project = (Resolve-Path -LiteralPath $PSScriptRoot).Path
$toolsDirectory = (Resolve-Path -LiteralPath (Join-Path $project '..')).Path
$environment = Join-Path $project '.venv'
$buildPython = Join-Path $environment 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $buildPython -PathType Leaf)) {
    & $Python -m venv $environment
    if ($LASTEXITCODE -ne 0) { throw 'Cannot create .venv.' }
}
& $buildPython -c "import platform, sys; sys.exit(sys.version_info < (3, 11) or sys.maxsize <= 2**32 or platform.machine().lower() not in ('amd64', 'x86_64'))"
if ($LASTEXITCODE -ne 0) { throw '64-bit Python 3.11+ is required; recreate .venv with a supported Python.' }
& $buildPython -m pip install -e "${project}[test,build]"
if ($LASTEXITCODE -ne 0) { throw 'Build dependency installation failed.' }
$installer = Join-Path $project 'vendor\sqliteodbc_w64.exe'
$license = Join-Path $project 'vendor\license.terms'
$notices = Join-Path $project 'vendor\README.md'
foreach ($resource in @($installer, $license, $notices)) {
    if (-not (Test-Path -LiteralPath $resource -PathType Leaf)) { throw "Missing vendor resource: $resource" }
}
& $buildPython -c 'import sys; from pathlib import Path; from setup_odbc.driver_install import verify_installer; verify_installer(Path(sys.argv[1]))' $installer
if ($LASTEXITCODE -ne 0) { throw 'Bundled driver integrity check failed; published executable was preserved.' }
& $buildPython -m pytest (Join-Path $project 'tests') -p no:cacheprovider
if ($LASTEXITCODE -ne 0) { throw 'Tests failed; executable was not built.' }

# Build a separate candidate; never remove the published executable first.
$work = [IO.Path]::GetFullPath((Join-Path $project 'build'))
$candidate = [IO.Path]::GetFullPath((Join-Path $work ('candidate-' + [Guid]::NewGuid().ToString('N'))))
if (-not $candidate.StartsWith($work + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Candidate directory is outside build.'
}
New-Item -ItemType Directory -Path $candidate -Force | Out-Null
try {
    & $buildPython -m PyInstaller --onefile --console --noconfirm --name setup-odbc --distpath $candidate --workpath (Join-Path $candidate 'work') --specpath $candidate --paths (Join-Path $project 'src') --add-data "${installer}:vendor" --add-data "${license}:vendor" --add-data "${notices}:vendor" (Join-Path $project 'src\run.py')
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed; published executable was preserved.' }
    $executable = Join-Path $candidate 'setup-odbc.exe'
    & $buildPython -m pytest (Join-Path $project 'tests\test_packaging.py') --setup-executable $executable -p no:cacheprovider
    if ($LASTEXITCODE -ne 0) { throw 'Executable smoke tests failed; published executable was preserved.' }
    $destination = Join-Path $toolsDirectory 'setup-odbc.exe'
    # Same-volume atomic replacement, including when a running exe blocks it.
    # No delete/copy fallback; Python is used only during building.
    & $buildPython -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' $executable $destination
    if ($LASTEXITCODE -ne 0) { throw 'Cannot publish executable; close running setup-odbc instances and retry. Previous executable was preserved.' }
    Write-Host "Executable: $destination"
} finally {
    # This invocation owns only this unique, checked build subdirectory.
    if (Test-Path -LiteralPath $candidate) {
        try { Remove-Item -LiteralPath $candidate -Recurse -Force }
        catch { Write-Warning "Cannot clean build candidate directory: $candidate" }
    }
}
exit 0
