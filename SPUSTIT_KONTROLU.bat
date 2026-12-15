@echo off
chcp 65001 >nul
setlocal
set "SLOZKA=%~1"
if not defined SLOZKA set /p "SLOZKA=Zadejte cestu ke slozce s TH2 soubory: "
if not defined SLOZKA exit /b 1
set "SLOZKA=%SLOZKA:"=%"
if exist "%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" (
  "%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" "%~dp0therion_kontrola.py" "%SLOZKA%"
) else (
  py -3 "%~dp0therion_kontrola.py" "%SLOZKA%"
)
pause
