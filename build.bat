@echo off
rem Builds dist\LightSwitch.exe (one file, asks for admin rights).
python -m venv venv
venv\Scripts\python -m pip install -r requirements.txt
venv\Scripts\python -m PyInstaller --noconfirm --onefile --windowed --uac-admin --name LightSwitch --icon icon.ico lightswitch.py
echo.
echo Done: dist\LightSwitch.exe
pause
