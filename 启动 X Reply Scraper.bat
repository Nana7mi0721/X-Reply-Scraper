@echo off
setlocal
cd /d "%~dp0"

set "PYW="

for %%V in (.venv venv env) do (
    if not defined PYW if exist "%~dp0%%V\Scripts\pythonw.exe" (
        "%~dp0%%V\Scripts\python.exe" -c "import fastapi, uvicorn, playwright, pydantic" >nul 2>&1
        if not errorlevel 1 set "PYW=%~dp0%%V\Scripts\pythonw.exe"
    )
)

for %%P in (310 311 312 313 314) do (
    if not defined PYW if exist "%ProgramFiles%\Python%%P\pythonw.exe" (
        "%ProgramFiles%\Python%%P\python.exe" -c "import fastapi, uvicorn, playwright, pydantic" >nul 2>&1
        if not errorlevel 1 set "PYW=%ProgramFiles%\Python%%P\pythonw.exe"
    )
    if not defined PYW if exist "%LOCALAPPDATA%\Programs\Python\Python%%P\pythonw.exe" (
        "%LOCALAPPDATA%\Programs\Python\Python%%P\python.exe" -c "import fastapi, uvicorn, playwright, pydantic" >nul 2>&1
        if not errorlevel 1 set "PYW=%LOCALAPPDATA%\Programs\Python\Python%%P\pythonw.exe"
    )
)

if not defined PYW set "PYW=pythonw.exe"

start "" "%PYW%" "%~dp0launcher.pyw"
exit /b 0
