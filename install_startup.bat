@echo off
echo Creating startup shortcut for Tokscale Tray...
set SCRIPT_DIR=%~dp0
set STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup

rem TokscaleTray.exe when it was built (build_exe.py), otherwise the script with pythonw (no console)
if exist "%SCRIPT_DIR%TokscaleTray.exe" (
    powershell -Command "$ws = New-Object -ComObject WScript.Shell; $s = $ws.CreateShortcut('%STARTUP%\TokscaleTray.lnk'); $s.TargetPath = '%SCRIPT_DIR%TokscaleTray.exe'; $s.WorkingDirectory = '%SCRIPT_DIR%'; $s.Description = 'Tokscale Tray'; $s.Save()"
) else (
    powershell -Command "$ws = New-Object -ComObject WScript.Shell; $s = $ws.CreateShortcut('%STARTUP%\TokscaleTray.lnk'); $s.TargetPath = 'pythonw.exe'; $s.Arguments = '\"%SCRIPT_DIR%tokscale_tray.py\"'; $s.WorkingDirectory = '%SCRIPT_DIR%'; $s.Description = 'Tokscale Tray'; $s.Save()"
)

echo Done! Tokscale Tray will start automatically on login.
echo To remove, delete: %STARTUP%\TokscaleTray.lnk
pause
