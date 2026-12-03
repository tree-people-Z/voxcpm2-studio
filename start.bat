@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

set "PY=python"
if exist "%~dp0runtime\python\python.exe" set "PY=%~dp0runtime\python\python.exe"

if "%~1"=="" goto ui
if /i "%~1"=="download" goto download
if /i "%~1"=="help" goto help
if /i "%~1"=="-h" goto help
if /i "%~1"=="--help" goto help
goto cli

:ui
echo ============================================
echo   VoxCPM2 Studio
echo ============================================
"%PY%" -X utf8 main.py
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%

:download
echo 正在下载 VoxCPM2 模型（约 4.6 GB，支持断点续传）...
"%PY%" -X utf8 download_model.py
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" if not "%RC%"=="130" pause
exit /b %RC%

:cli
"%PY%" -X utf8 -m voxcpm_studio %*
exit /b %ERRORLEVEL%

:help
echo VoxCPM2 Studio
echo.
echo 用法:
echo   start.bat                打开界面（默认）
echo   start.bat download       下载 VoxCPM2 模型（约 4.6 GB）
echo   start.bat doctor         检查模型 / 显卡 / 依赖（agent 可用）
echo   start.bat help           显示本帮助
echo   start.bat tts "你好" -o hi.wav
echo                            直接调用命令行（也支持 batch / doctor / presets / ops）
echo.
echo 给 agent 的约定: 所有命令都通过 start.bat 调用，成功时退出码 0。
exit /b 0
