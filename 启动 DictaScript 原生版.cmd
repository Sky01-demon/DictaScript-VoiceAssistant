@echo off
setlocal
set "native=%~dp0dist\DictaScript-Native"
if not exist "%native%\DictaScript.exe" goto missing
if not exist "%native%\engine\engine.exe" goto missing
start "" /D "%native%" "%native%\DictaScript.exe"
exit /b 0
:missing
echo Native package incomplete. Run build-native.ps1 or launch the compatibility version.
pause
exit /b 1
