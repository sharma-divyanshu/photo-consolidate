@echo off
rem ---------------------------------------------------------------------------
rem PhotoLibrary.bat - double-click launcher and installer for Windows.
rem
rem Finds a usable Python (installing one if there is none), builds a private
rem virtualenv beside this file, installs what the app needs, and starts it.
rem Everything after the first run is a no-op, so this stays the normal way to
rem open the app rather than a one-time setup step.
rem
rem   PhotoLibrary.bat                 launch, setting up if needed
rem   PhotoLibrary.bat --classify      also install the non-photo classifier
rem   PhotoLibrary.bat --reinstall     throw the venv away and rebuild it
rem
rem Any other argument is handed to photo_ui.py (--browser, --port ...).
rem ---------------------------------------------------------------------------
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
set "SELF=%~f0"

set "VENV=.venv"
set "VPY=%VENV%\Scripts\python.exe"
set "STAMPFILE=%VENV%\.setup-stamp"
set "CLASSIFYFLAG=%VENV%\.classify"
rem Bumping this forces every existing install to re-resolve its dependencies.
set "PYVER=3.12.10"
rem The version gate, kept in one place.  Spelled with max() rather than ">="
rem so no angle bracket ever reaches cmd's redirection parser.
set "PROBE=import sys; sys.exit(0 if max(sys.version_info[:2], (3, 10)) == sys.version_info[:2] else 1)"

set "PASSTHRU="
set "WANT_CLASSIFY="
set "REINSTALL="

:parse
if "%~1"=="" goto parsed
if /i "%~1"=="--classify"  (set "WANT_CLASSIFY=1" & shift & goto parse)
if /i "%~1"=="--reinstall" (set "REINSTALL=1"     & shift & goto parse)
rem %1 rather than %~1: a path argument keeps the quotes it arrived with.
set "PASSTHRU=!PASSTHRU! %1"
shift
goto parse
:parsed

rem -- 1. find a Python we can actually use --------------------------------
call :find_python
if defined PY goto have_python

echo.
echo   Python 3.10 or newer was not found on this PC.
echo.
choice /c YN /n /m "  Install it now? About 30 MB, no administrator needed. [Y/N] "
if errorlevel 2 (
  echo.
  echo   Nothing installed.  Install Python 3.10+ from https://python.org
  echo   and run this file again.
  goto die
)
call :install_python
call :find_python
if not defined PY (
  echo.
  echo   Python still is not visible to this window.
  echo   Close it, open a new one, and run this file again - a fresh install
  echo   only reaches the PATH of newly opened windows.
  goto die
)

:have_python
rem Printed by Python itself rather than captured through `for /f`: PY can be a
rem quoted absolute path, and a quoted command inside for /f's own quotes is
rem exactly the shape cmd mangles.
%PY% -c "import sys; print('  Python ' + sys.version.split()[0])"

rem -- 2. the virtualenv ----------------------------------------------------
rem A venv rather than a plain `pip install`: this app pins nothing globally and
rem leaves no trace outside its own folder, which matters when the person
rem running it did not choose to have Python at all.
if defined REINSTALL if exist "%VENV%" (
  echo   Removing the old environment...
  rmdir /s /q "%VENV%"
)
if not exist "%VPY%" (
  echo   Creating the environment in %VENV% ...
  %PY% -m venv "%VENV%" || (
    echo   Could not create the virtualenv.
    goto die
  )
  rem A fresh environment is the only time it is reasonable to ask.  The
  rem classifier's dependencies are ~2.5 GB and most people never use it.
  if not defined WANT_CLASSIFY (
    echo.
    echo   The "Split non-photos" feature needs PyTorch - about 2.5 GB.
    echo   Everything else works without it, and you can add it later with
    echo   PhotoLibrary.bat --classify
    echo.
    choice /c YN /n /m "  Install it now too? [Y/N] "
    if not errorlevel 2 set "WANT_CLASSIFY=1"
  )
)
if exist "%CLASSIFYFLAG%" set "WANT_CLASSIFY=1"

rem -- 3. dependencies, but only when something changed ---------------------
rem Hashing the requirements files means an edit to one of them reinstalls on
rem the next launch, while an unchanged setup costs one file read.
call :hash requirements.txt H1
call :hash requirements-ui.txt H2
set "STAMP=%PYVER%_%H1%_%H2%"
if defined WANT_CLASSIFY (
  call :hash requirements-classify.txt H3
  set "STAMP=!STAMP!_%H3%"
)
set "HAVE="
if exist "%STAMPFILE%" set /p HAVE=<"%STAMPFILE%"
if "!HAVE!"=="!STAMP!" goto run

echo   Installing dependencies, this can take a few minutes...
"%VPY%" -m pip install --upgrade --quiet pip
"%VPY%" -m pip install -r requirements-ui.txt || (
  echo   Dependency install failed.
  goto die
)
if defined WANT_CLASSIFY (
  echo   Installing the classifier ^(large^)...
  "%VPY%" -m pip install -r requirements-classify.txt || (
    echo   The classifier failed to install.  The rest of the app still works.
    echo   Retry later with: PhotoLibrary.bat --classify
    set "WANT_CLASSIFY="
  )
)
if defined WANT_CLASSIFY (
  break > "%CLASSIFYFLAG%"
) else (
  if exist "%CLASSIFYFLAG%" del /q "%CLASSIFYFLAG%"
)
rem The stamp is written last, so an install killed halfway is simply retried.
> "%STAMPFILE%" echo !STAMP!

:run
rem -- a shortcut, so the thing people click has the app icon ------------
rem A .bat file always shows the generic script icon and nothing can change
rem that.  A .lnk pointing at it can carry any icon, so one is made once,
rem beside this file, and is the nicer thing to pin or put on the desktop.
rem Deleting it is a supported way to say "no thanks": it is only ever
rem created when it is absent.
call :make_shortcut

"%VPY%" photo_ui.py%PASSTHRU%
if errorlevel 1 goto die
endlocal
exit /b 0


rem ---------------------------------------------------------------------------
:make_shortcut
rem Deliberately one long line: a `^` continuation inside a parenthesised
rem block is one of the places cmd's parser genuinely does get it wrong, and
rem PowerShell is only reachable here as a single -Command string anyway.
if exist "Simple Photo Manager.lnk" exit /b 0
if not exist "assets\PhotoLibrary.ico" exit /b 0
powershell -NoProfile -ExecutionPolicy Bypass -Command "$w=New-Object -ComObject WScript.Shell; $s=$w.CreateShortcut((Join-Path $pwd.Path 'Simple Photo Manager.lnk')); $s.TargetPath=$env:SELF; $s.WorkingDirectory=$pwd.Path; $s.IconLocation=(Join-Path $pwd.Path 'assets\PhotoLibrary.ico'); $s.Description='Simple Photo Manager'; $s.Save()" >nul 2>nul
exit /b 0

rem ===========================================================================
:find_python
rem Sets PY to a command that runs Python 3.10+, or leaves it undefined.
rem Each candidate is version-checked rather than merely located: a stale 3.8
rem on PATH is the single most likely thing to be found first.
set "PY="
call :try_cmd "py -3"
if defined PY exit /b 0
for /f "delims=" %%P in ('where python.exe 2^>nul') do call :try_exe "%%P"
if defined PY exit /b 0
rem A just-installed Python is not on this window's PATH - the shell inherited
rem its environment before the installer ran - so look where it actually lands.
rem These sort Python310 < Python311 < Python312, so the last hit is the newest.
for /d %%D in ("%LocalAppData%\Programs\Python\Python3*") do call :try_exe "%%~D\python.exe"
exit /b 0

:try_cmd
if defined PY exit /b 0
%~1 -c "%PROBE%" >nul 2>nul
if not errorlevel 1 set "PY=%~1"
exit /b 0

:try_exe
rem python.exe under WindowsApps is the Microsoft Store stub.  It is not a
rem Python: running it opens the Store, which is a baffling thing to happen to
rem someone who just double-clicked a photo app.
echo %~1 | find /i "\WindowsApps\" >nul
if not errorlevel 1 exit /b 0
if not exist "%~1" exit /b 0
"%~1" -c "%PROBE%" >nul 2>nul
if not errorlevel 1 set PY="%~1"
exit /b 0

rem ---------------------------------------------------------------------------
:install_python
rem winget first: it is on every Windows 11 and current Windows 10, and it
rem handles the download, the signature check and the upgrade path for us.
where winget >nul 2>nul
if not errorlevel 1 (
  echo   Installing Python via winget...
  rem One line: a `^` continuation inside a parenthesised block is one of the
  rem places cmd's parser genuinely does get it wrong.
  winget install --exact --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements
  if not errorlevel 1 exit /b 0
  echo   winget could not do it; falling back to the python.org installer.
)
rem Windows on ARM is a real target - an x64 build there runs emulated and
rem cannot load native wheels.
set "ARCH=amd64"
if /i "%PROCESSOR_ARCHITECTURE%"=="ARM64" set "ARCH=arm64"
set "SETUP=%TEMP%\python-%PYVER%-%ARCH%.exe"
echo   Downloading Python %PYVER% ^(%ARCH%^)...
curl -fsSL -o "%SETUP%" "https://www.python.org/ftp/python/%PYVER%/python-%PYVER%-%ARCH%.exe"
if errorlevel 1 (
  echo   Download failed.  Install Python from https://python.org and re-run.
  exit /b 1
)
rem Per-user, so no UAC prompt.  /passive still shows progress, which matters
rem when this was started by a double-click with no console in sight.
echo   Running the installer...
"%SETUP%" /passive InstallAllUsers=0 PrependPath=1 Include_launcher=1 Include_test=0
del /q "%SETUP%" 2>nul
exit /b 0

rem ---------------------------------------------------------------------------
:hash
rem :hash <file> <varname> - a change detector, not a security check.
set "%~2=nofile"
if not exist "%~1" exit /b 0
set "%~2="
for /f "skip=1 delims=" %%H in ('certutil -hashfile "%~1" SHA1 2^>nul') do (
  if not defined %~2 set "%~2=%%H"
)
exit /b 0

rem ---------------------------------------------------------------------------
:die
echo.
pause
endlocal
exit /b 1
