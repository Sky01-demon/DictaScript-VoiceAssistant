# Build the native Windows package from the repository, leaving the old dist/DictaScript untouched.
[CmdletBinding()]
param(
    [string]$Toolchain = $env:DICTASCRIPT_TOOLCHAIN,
    [string]$BuildRoot,
    [string]$EngineBuild,
    [ValidateRange(1,8)][int]$Jobs = 3,
    [switch]$Install,
    [switch]$Online
)
$ErrorActionPreference = 'Stop'
$repo = $PSScriptRoot
if (!$BuildRoot) { $BuildRoot = Join-Path $repo 'build\native' }
$BuildRoot = [IO.Path]::GetFullPath($BuildRoot)
if ($BuildRoot -match '[^\x00-\x7F]') { throw 'Choose an ASCII build directory for MinGW' }
$exe = Join-Path $repo '.venv\Scripts\python.exe'
if ($Install -and !(Test-Path -LiteralPath $exe)) {
    if (Test-Path -LiteralPath (Join-Path $repo '.venv')) { throw 'Incomplete local environment; inspect before reinstalling.' }
    & py.exe -3.12 -I -m venv (Join-Path $repo '.venv')
    if ($LASTEXITCODE) { throw 'A Windows CPython 3.12 x64 installation including Tcl/Tk is required' }
}
if (!(Test-Path -LiteralPath $exe -PathType Leaf)) { throw 'Run build-native.ps1 -Install on a fresh checkout' }
if ($Install) {
    & $exe -I -m pip install --disable-pip-version-check -r (Join-Path $repo 'requirements.txt') -r (Join-Path $repo 'requirements-native.txt')
    if ($LASTEXITCODE) { throw 'Could not install native build dependencies' }
}
$names = @('CARGO_HOME','RUSTUP_HOME','CARGO_TARGET_DIR','PATH','CC','CXX','PYTHONUTF8','PYTHONIOENCODING')
$saved = @{}
foreach ($name in $names) { $saved[$name] = [Environment]::GetEnvironmentVariable($name) }
try {
    if ($Toolchain) {
        $env:CARGO_HOME = Join-Path $Toolchain 'cargo'
        $env:RUSTUP_HOME = Join-Path $Toolchain 'rustup'
        $tools = Join-Path $Toolchain 'msys2\msys64\mingw64\bin'
        $env:PATH = "$env:CARGO_HOME\bin;$tools;" + $env:PATH
        $env:CC = Join-Path $tools 'gcc.exe'
        $env:CXX = Join-Path $tools 'g++.exe'
    }
    $env:CARGO_TARGET_DIR = Join-Path $BuildRoot 'target'
    $env:PYTHONUTF8='1'
    $env:PYTHONIOENCODING='utf-8'
    if (!$EngineBuild) {
        $EngineBuild = Join-Path $BuildRoot ('engine-' + [guid]::NewGuid().ToString('N'))
        & $exe -I -B (Join-Path $repo 'scripts\build_engine.py') --work $EngineBuild --jobs $Jobs
        if ($LASTEXITCODE) { throw 'Native engine compilation failed' }
    }
    $flags = @('--manifest-path',(Join-Path $repo 'src-tauri\Cargo.toml'),'--locked','--release','-j',"$Jobs")
    if (!$Online) { $flags += '--offline' }
    & cargo build @flags --bin dictascript --bin probe
    if ($LASTEXITCODE) { throw 'Rust build failed' }
    & cargo test @flags --bin dictascript
    if ($LASTEXITCODE) { throw 'Rust tests failed' }
    & $exe -I -B (Join-Path $repo 'scripts\package_native.py') --work $EngineBuild --rust (Join-Path $env:CARGO_TARGET_DIR 'release')
    if ($LASTEXITCODE) { throw 'Native bundle verification or staging failed' }
} finally {
    foreach ($name in $names) { [Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process') }
}
