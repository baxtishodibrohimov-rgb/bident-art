@echo off
rem Bident davomat agentini o'rnatish. O'ng tugma -> "Run as administrator".
net session >nul 2>&1
if errorlevel 1 (
  echo Administrator sifatida ishga tushiring: o'ng tugma - "Run as administrator".
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ornatish.ps1"
pause
