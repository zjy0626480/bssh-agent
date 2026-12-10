@echo off
rem Runner 接入入口：把平台下发的参数原样交给 bench\headless.py
rem 用法（由 Runner 自动填充）：
rem   dsh --baseurl <模型地址> --key <临时凭据> prompt "<题干>"
setlocal
"%~dp0.venv\Scripts\python.exe" "%~dp0bench\headless.py" %*
exit /b %ERRORLEVEL%
