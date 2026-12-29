@echo off
chcp 65001 >nul
title Malamute Remote
cd /d "%~dp0"
py -3.14 malamute_server.py %*
pause
