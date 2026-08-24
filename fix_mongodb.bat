@echo off
setlocal EnableDelayedExpansion
title Swachh Gaon - MongoDB Diagnostic and Fix

:: ---------------------------------------------------------------
:: Diagnoses why mongodb://localhost:27017 is unreachable and fixes
:: the common causes. Right-click -> Run as administrator.
:: ---------------------------------------------------------------

:: Relaunch elevated if not admin (needed to start Windows services)
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Requesting administrator rights...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

echo ==================================================
echo   MongoDB Diagnostic ^& Fix  (target: port 27017)
echo ==================================================
echo.

:: ---- Step 1: is anything already listening on 27017? ----
call :TESTPORT
if "!PORTOK!"=="1" (
    echo [OK] MongoDB is ALREADY running on localhost:27017.
    echo      Connect Compass / backend to:  mongodb://localhost:27017
    goto DONE
)
echo [i] Nothing is listening on 27017 yet. Checking the MongoDB service...
echo.

:: ---- Step 2: does the "MongoDB" Windows service exist? ----
sc query MongoDB >nul 2>&1
if %errorlevel% equ 0 (
    echo [i] Service "MongoDB" found. Current state:
    sc query MongoDB | findstr STATE
    echo.
    echo [i] Starting it...
    net start MongoDB
    timeout /t 4 /nobreak >nul
    call :TESTPORT
    if "!PORTOK!"=="1" (
        echo.
        echo [FIXED] MongoDB service is now running.
        echo         Connection string:  mongodb://localhost:27017
        goto DONE
    )
    echo.
    echo [!] Service did not come up cleanly. Last 15 log lines:
    call :SHOWLOG
    echo.
    echo     Most common cause: broken/missing data directory.
    echo     Check the log above, then re-run this script.
    goto DONE
)

:: ---- Step 3: no service - look for mongod.exe (zip install) ----
echo [i] No "MongoDB" service registered. Searching for mongod.exe...
set "MONGOD="
for /d %%v in ("C:\Program Files\MongoDB\Server\*") do (
    if exist "%%v\bin\mongod.exe" set "MONGOD=%%v\bin\mongod.exe"
)
if defined MONGOD (
    echo [i] Found: !MONGOD!
    if not exist "C:\data\db" mkdir "C:\data\db"
    echo [i] Starting MongoDB manually (keep the new window open^)...
    start "MongoDB - keep this window open" cmd /k ""!MONGOD!" --dbpath "C:\data\db""
    timeout /t 5 /nobreak >nul
    call :TESTPORT
    if "!PORTOK!"=="1" (
        echo.
        echo [FIXED] MongoDB is running (manual mode^).
        echo         Connection string:  mongodb://localhost:27017
        echo         Note: it stops when you close that window. To make it
        echo         permanent, reinstall MongoDB with the MSI and tick
        echo         "Install MongoDB as a Service".
        goto DONE
    )
    echo [!] mongod failed to start - read the error in the new window.
    goto DONE
)

:: ---- Step 4: MongoDB is not installed ----
echo.
echo [X] MongoDB is NOT installed on this machine.
echo.
echo     Option A (local, recommended for this project^):
echo       1. Download "MongoDB Community Server" MSI:
echo          https://www.mongodb.com/try/download/community
echo       2. During install: choose "Complete" and KEEP
echo          "Install MongoDB as a Service" ticked.
echo       3. Re-run this script to verify.
echo.
echo     Option B (cloud, no install^): create a free MongoDB Atlas
echo       cluster and put its connection string in backend\.env as
echo       MONGO_URL="mongodb+srv://user:pass@cluster.xxxxx.mongodb.net"
goto DONE

:: ---------------- helpers ----------------
:TESTPORT
set "PORTOK=0"
powershell -NoProfile -Command "$c=New-Object Net.Sockets.TcpClient; try { $a=$c.BeginConnect('127.0.0.1',27017,$null,$null); if($a.AsyncWaitHandle.WaitOne(2000) -and $c.Connected){exit 0}else{exit 1} } catch { exit 1 } finally { $c.Close() }"
if %errorlevel% equ 0 set "PORTOK=1"
exit /b

:SHOWLOG
powershell -NoProfile -Command "try { Get-ChildItem 'C:\Program Files\MongoDB\Server\*\log\mongod.log' -ErrorAction Stop | Sort-Object LastWriteTime | Select-Object -Last 1 | Get-Content -Tail 15 } catch { Write-Host '(no log file found)' }"
exit /b

:DONE
echo.
echo --------------------------------------------------
echo When MongoDB is up: start the backend with
echo   cd backend ^&^& .venv\Scripts\activate ^&^& uvicorn server:app --reload --port 8001
echo --------------------------------------------------
echo.
pause
