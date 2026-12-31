@echo off
chcp 65001 >nul
title Alexa Hosting Ngrok (HTTPS Jarak Jauh)
cd /d "%~dp0"

echo ============================================================
echo   ALEXA INDUSTRIES - HOSTING NGROK HTTPS (BEDA LOKASI)
echo ============================================================
echo.

powershell -NoProfile -Command "$tcp = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue; if (-not $tcp) { Start-Process -FilePath 'pythonw.exe' -ArgumentList 'server.py --no-browser' -WorkingDirectory '%CD%'; Start-Sleep -Seconds 2 }"

for /f "usebackq delims=" %%N in (`python -c "import remote_tunnel; print(remote_tunnel.find_ngrok() or '')"`) do set "NGROK_EXE=%%N"

if "%NGROK_EXE%"=="" (
    echo ngrok belum terpasang. Menginstal ngrok lewat winget...
    winget install --id Ngrok.Ngrok --exact --source winget --accept-package-agreements --accept-source-agreements
    for /f "usebackq delims=" %%N in (`python -c "import remote_tunnel; print(remote_tunnel.find_ngrok() or '')"`) do set "NGROK_EXE=%%N"
)

if "%NGROK_EXE%"=="" (
    echo [ERROR] ngrok.exe tidak ditemukan. Unduh di https://ngrok.com/download lalu taruh di C:\ngrok\ngrok.exe
    pause
    exit /b 1
)

for /f "usebackq delims=" %%H in (`python -c "import remote_tunnel; print('1' if remote_tunnel.has_ngrok_authtoken() else '0')"`) do set "HAS_TOK=%%H"
if "%HAS_TOK%"=="0" (
    echo Authtoken ngrok belum tersimpan.
    echo Ambil token gratis di: https://dashboard.ngrok.com/get-started/your-authtoken
    echo.
    set /p NGROK_TOK="Tempel Authtoken ngrok Anda lalu tekan Enter: "
    if not "%NGROK_TOK%"=="" (
        "%NGROK_EXE%" config add-authtoken "%NGROK_TOK%"
    )
)

echo.
echo Menjalankan hosting ngrok HTTPS -> http://127.0.0.1:8000 ...
echo Salin alamat https://....ngrok-free.app yang muncul untuk dibuka di HP/PC mana saja.
echo Tekan Ctrl+C untuk menghentikan hosting ngrok.
echo.
"%NGROK_EXE%" http 8000
pause
