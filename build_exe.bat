@echo off
REM Build ClaudeUsage.exe on Windows (needs Python 3.9+ from python.org)
python -m pip install --upgrade pyinstaller || exit /b 1
python -m PyInstaller --noconfirm ClaudeUsage.spec || exit /b 1
echo.
echo Done: dist\ClaudeUsage.exe
