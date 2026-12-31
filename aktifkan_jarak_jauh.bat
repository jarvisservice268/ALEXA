@echo off
chcp 65001 >nul
title Aktifkan Akses Jarak Jauh Alexa (HTTPS)
cd /d "%~dp0"
call "%~dp0aktifkan_ngrok.bat"
