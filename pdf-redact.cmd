@echo off
cd /d "%~dp0"
rem installed.txt is written last, so an interrupted installation starts again.
fc /b requirements.txt ".venv\installed.txt" >nul 2>nul || goto install
rem Fails if the Python that .venv was made with is gone.
".venv\Scripts\python.exe" -c "" >nul 2>nul && goto start
:install
echo Installing packages, this takes a few minutes.
".venv\Scripts\python.exe" -m pip --version >nul 2>nul && goto packages
py -3 -c "import sys; sys.exit(sys.version_info < (3, 13))" || goto python
py -3 -m venv --clear .venv || goto error
:packages
".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto error
copy /y requirements.txt ".venv\installed.txt" >nul || goto error
:start
start "" ".venv\Scripts\pythonw.exe" -m pdf_redact
exit /b 0
:python
echo Python 3.13 or later is needed. Get it from https://www.python.org/downloads/
pause
exit /b 1
:error
echo Setup failed. Close the program if it is open, check the internet connection
echo and start again. If that does not help, delete the .venv folder.
pause
exit /b 1
