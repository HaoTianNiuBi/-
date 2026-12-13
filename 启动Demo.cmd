@echo off
cd /d "%~dp0"
where node >nul 2>nul
if errorlevel 1 (
  echo Node.js was not found. Install Node.js first.
  if "%~1"=="" pause
  exit /b 1
)
node "code\frontend\scripts\start-demo.cjs" %*
set "qiyu_exit=%errorlevel%"
if not "%qiyu_exit%"=="0" if "%~1"=="" pause
exit /b %qiyu_exit%
