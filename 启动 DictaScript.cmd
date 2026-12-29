@echo off
setlocal
set "app=%~dp0dist\DictaScript\DictaScript.exe"
if not exist "%app%" (
  echo Missing DictaScript.exe. Please run build.ps1 first.
  pause
  exit /b 1
)
start "" /D "%~dp0dist\DictaScript" "%app%" --ui
