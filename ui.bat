@echo off
REM Opens the Bulk Mail dashboard (ui\app.py) in the browser at http://localhost:8502,
REM using the repo's .venv. Local only: it listens on localhost, nowhere else.
REM Extra arguments go to streamlit, e.g.  ui.bat --server.port 8600

setlocal
set "MAIL_ROOT=%~dp0"
set "PYTHON=%MAIL_ROOT%.venv\Scripts\python.exe"

if not exist "%PYTHON%" (
    echo Python environment not found: %PYTHON%
    exit /b 1
)

cd /d "%MAIL_ROOT%"
"%PYTHON%" -m streamlit run ui\app.py --server.address localhost --server.port 8502 --browser.gatherUsageStats false --client.toolbarMode minimal %*
