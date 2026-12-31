@echo off
title Hentikan Alexa
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { ($_.Name -match 'python' -and $_.CommandLine -match 'server\.py') -or ($_.Name -match 'cloudflared|ngrok' -and $_.CommandLine -match '8000') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Write-Host ('Dihentikan PID ' + $_.ProcessId) }"
where tailscale >nul 2>&1
if %errorlevel%==0 tailscale serve reset >nul 2>&1
echo Selesai. Server Alexa dan hosting jarak jauh sudah dimatikan.
pause
