@echo off
rem PreStage M0 startup launcher. Called by start_prestage.vbs (hidden window).
rem Keep this file ASCII + CRLF: cmd.exe treats LF-only comments as commands.
setlocal
chcp 65001 >nul

set "PYTHON_EXE=D:\Anaconda\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"

for %%I in ("%~dp0..") do set "ROOT=%%~fI"
cd /d "%ROOT%"
set "PYTHONPATH=%ROOT%"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if not exist "%ROOT%\data" mkdir "%ROOT%\data"
set "DATA=%ROOT%\data"
set "LOG=%DATA%\collector.log"

set "TRIES=0"

:run
echo [%DATE% %TIME%] start attempt %TRIES% >> "%LOG%"
rem --recent-files-poll-s 1.0 is required by analysis-spec.md section 3
rem --data-dir keeps the DB/log inside the project folder.
rem NOTE 2026-12-03: --enable-comdlg-files removed. It collected 0 events in 14.5h
rem   because this machine opens documents via explorer double-click + OpenWith,
rem   which never goes through a file dialog. The sensor still exists (default off).
"%PYTHON_EXE%" -m prestage --data-dir "%DATA%" --recent-files-poll-s 1.0 run >> "%LOG%" 2>&1
set "RC=%ERRORLEVEL%"
echo [%DATE% %TIME%] exit %RC% >> "%LOG%"

rem 0 = clean stop, 5 = storage halt, 130 = Ctrl+C. Do not retry these.
if "%RC%"=="0" goto done
if "%RC%"=="5" goto done
if "%RC%"=="130" goto done

rem Anything else is treated as a crash: retry up to 3 attempts in total.
set /a TRIES+=1
if %TRIES% GEQ 3 goto done
rem 60s backoff without depending on console input (timeout breaks when stdin is redirected).
ping -n 61 127.0.0.1 >nul
goto run

:done
exit /b %RC%