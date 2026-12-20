@echo off
setlocal
cd /d "%~dp0"
"%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /codepage:65001 /target:winexe /optimize+ /out:WinSkydive.exe /r:System.Windows.Forms.dll /r:System.Drawing.dll skydive\Launcher.cs
if errorlevel 1 (
    echo Build failed. Close WinSkydive and check .NET Framework 4.x.
    pause
    exit /b 1
)
start "" "%~dp0WinSkydive.exe"
exit /b 0
