# First build: .\build.ps1 -Install [-Python C:\Python312\python.exe]
# Later/offline: .\build.ps1 [-BuildRoot D:\build] [-NoStage] [-PyiLib D:\tools\pyi]
[CmdletBinding()]
param(
    [switch]$Install,
    [string]$Python,
    [string]$BuildRoot,
    [switch]$NoStage,
    [string]$PyiLib
)

$ErrorActionPreference = 'Stop'
$venv = Join-Path $PSScriptRoot '.venv'
$exe = Join-Path $venv 'Scripts\python.exe'
$check = "import sys, sysconfig; sys.exit(0 if sys.version_info[:2] == (3, 12) and sysconfig.get_platform() == 'win-amd64' else 1)"

if ($Install -and !(Test-Path -LiteralPath $exe -PathType Leaf)) {
    if (Test-Path -LiteralPath $venv) {
        throw 'Incomplete .venv already exists. Inspect and move it aside before installing.'
    }
    $bootstrapArgs = @()
    if (!$Python) {
        $Python = 'py.exe'
        $bootstrapArgs = @('-3.12')
    }
    & $Python @bootstrapArgs -I -c $check
    if ($LASTEXITCODE) { throw 'Install 64-bit Windows CPython 3.12 with Tcl/Tk, or specify -Python.' }
    & $Python @bootstrapArgs -I -m venv $venv
    if ($LASTEXITCODE) { throw 'Failed to create the project .venv.' }
}
if (!(Test-Path -LiteralPath $exe -PathType Leaf)) {
    throw 'No project .venv. Run .\build.ps1 -Install once to create it and install dependencies.'
}
& $exe -I -c $check
if ($LASTEXITCODE) { throw 'The project .venv must use 64-bit Windows CPython 3.12.' }
if ($Install) {
    $requirements = if ($PyiLib) { 'requirements.txt' } else { 'requirements-build.txt' }
    & $exe -I -m pip install --disable-pip-version-check -r (Join-Path $PSScriptRoot $requirements)
    if ($LASTEXITCODE) { throw 'Dependency installation failed.' }
}

$buildArgs = @()
if ($BuildRoot) { $buildArgs += @('--build-root', $BuildRoot) }
if ($NoStage) { $buildArgs += '--no-stage' }
if ($PyiLib) { $buildArgs += @('--pyi-lib', $PyiLib) }
& $exe -I -B (Join-Path $PSScriptRoot 'desktop-agent\build_voice_exe.py') @buildArgs
if ($LASTEXITCODE) { throw "DictaScript build failed (exit $LASTEXITCODE)." }
