@echo off
REM ============================================================================
REM  vosr2.cmd - CLI launcher for the VOSR2 Flash desktop installer
REM ============================================================================
REM  Installed to <InstallDir>\vosr2.cmd by setup.nsi. Uses the bundled
REM  bootstrap interpreter (the same one that carries the downloaded torch /
REM  cu128 runtime), NOT the system Python.
REM
REM  Layout after install + in-app "download manager" setup:
REM    <InstallDir>\app\bootstrap\python.exe        (bootstrap interpreter)
REM    <InstallDir>\app\app\integrated_app\cli.py   (CLI source, app/app two-level)
REM    <InstallDir>\app\model\                      (weights from download manager)
REM
REM  Keep this file ASCII-only: .cmd is parsed under the active code page.
REM  The installer adds the install dir to the current user PATH (AddToUserPath),
REM  so `vosr2` works in a new terminal; it can also be called by full path
REM  (e.g. "%LOCALAPPDATA%\Programs\VOSR2Flash\vosr2.cmd").
REM ============================================================================
setlocal EnableExtensions

set "APPROOT=%~dp0app"
set "PYEXE=%APPROOT%\bootstrap\python.exe"
set "CLIPY=%APPROOT%\app\integrated_app\cli.py"

if not exist "%PYEXE%" (
    echo [vosr2] ERROR: bootstrap interpreter not found: %PYEXE% >&2
    echo [vosr2] Open the desktop app and finish "Download Manager" -^> runtime install first. >&2
    exit /b 3
)
if not exist "%CLIPY%" (
    echo [vosr2] ERROR: CLI entry not found: %CLIPY% >&2
    exit /b 3
)

REM --- Environment: align with scripts/start_portable.py (offline + local caches) ---
set "PYTHONNOUSERSITE=1"
set "PYTHONUNBUFFERED=1"
set "HF_HUB_OFFLINE=1"
set "MODELSCOPE_OFFLINE=1"
set "HUGGINGFACE_HUB_CACHE=%APPROOT%\cache\huggingface"
set "MODELSCOPE_CACHE=%APPROOT%\cache\modelscope"
set "TORCH_HOME=%APPROOT%\cache\torch"
set "XDG_CACHE_HOME=%APPROOT%\cache"

"%PYEXE%" "%CLIPY%" %*
exit /b %ERRORLEVEL%
