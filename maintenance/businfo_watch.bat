@echo off
rem Watch MarvisAgent.exe memory for the live bus_info string while chatting (read-only).
rem Elevates itself via UAC; result goes to maintenance\out\businfo_watch.log
rem and maintenance\out\businfo_live.txt
rem
rem 底层实现在 风控处理\02-复现脚本\riskcontrol__memscan.py（2026-11-20 由 lab\riskcontrol\ 迁出，
rem 迁移时统一加了 riskcontrol__ 前缀）。找不到时依次回退到下面几个候选路径。
chcp 65001 >nul
setlocal
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"

rem 候选 1：工程内 风控处理\02-复现脚本\riskcontrol__memscan.py（当前布局）
rem 候选 2：工程内 lab\riskcontrol\memscan.py（迁移前布局）
rem 候选 3：兄弟目录 dsh-marvis-proxy\风控处理\02-复现脚本\riskcontrol__memscan.py
set "WORKER="
for %%P in (
  "%~dp0..\风控处理\02-复现脚本\riskcontrol__memscan.py"
  "%~dp0..\lab\riskcontrol\memscan.py"
  "%~dp0..\..\风控处理\02-复现脚本\riskcontrol__memscan.py"
) do (
  if not defined WORKER if exist "%%~P" set "WORKER=%%~P"
)
if not exist "out" mkdir "out"
set "LOG=%~dp0out\businfo_watch.log"

net session >nul 2>&1
if errorlevel 1 (
  echo [businfo] requesting elevation...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b 0
)

if not defined WORKER (
  echo [businfo] ERROR: memscan.py 未找到，已尝试： >> "%LOG%"
  echo [businfo]   %~dp0..\风控处理\02-复现脚本\riskcontrol__memscan.py >> "%LOG%"
  echo [businfo]   %~dp0..\lab\riskcontrol\memscan.py >> "%LOG%"
  echo [businfo]   %~dp0..\..\风控处理\02-复现脚本\riskcontrol__memscan.py >> "%LOG%"
  exit /b 1
)

echo [businfo] elevated watch start %DATE% %TIME% > "%LOG%"
where py >nul 2>&1
if errorlevel 1 (set "PY=python") else (set "PY=py -3")
%PY% "%WORKER%" --pattern businfoeq --pattern businfokey --repeat 90 --interval 1 --watch-key "marvisAgentTag=" --max-hits 40 --ctx 700 --raw-out "out\businfo_watch_raw.txt" >> "%LOG%" 2>&1
echo [businfo] done rc=%ERRORLEVEL% >> "%LOG%"
exit /b 0
