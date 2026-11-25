@echo off
rem Prepara ESTE equipo para la prueba de 24 h: que no se suspenda, no hiberne, no apague el USB
rem ni se reinicie solo por Windows Update. Ejecutar UNA vez, con clic derecho > Ejecutar como administrador.
net session >nul 2>&1
if errorlevel 1 (
    echo Este script necesita permisos de administrador.
    echo Clic derecho sobre el archivo ^> Ejecutar como administrador.
    pause
    exit /b 1
)
echo.
echo === Energia (conectado a corriente) ===
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
powercfg /change monitor-timeout-ac 15
powercfg /hibernate off
rem Cerrar la tapa no hace nada (0 = no hacer nada)
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
rem USB sin suspension selectiva (el Arduino no debe desconectarse)
powercfg /setacvalueindex SCHEME_CURRENT 2a737441-1930-4402-8d77-b2bebba308a3 48e6b7a6-50f5-4782-a5d4-53bb8f07e226 0
powercfg /setactive SCHEME_CURRENT
echo.
echo === Windows Update: no reiniciar solo con una sesion abierta ===
reg add "HKLM\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU" /v NoAutoRebootWithLoggedOnUsers /t REG_DWORD /d 1 /f >nul
echo.
choice /c SN /m "Iniciar el Bioreactor automaticamente al abrir sesion en este equipo"
if errorlevel 2 goto fin
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup')+'\Bioreactor.lnk'); $s.TargetPath='%~dp0iniciar_bioreactor.bat'; $s.WorkingDirectory='%~dp0'; $s.Save()"
echo Acceso directo creado en la carpeta de inicio.
:fin
echo.
echo Listo. Pendiente a mano: Administrador de dispositivos ^> Puertos COM ^> tu Arduino ^>
echo Administracion de energia ^> desmarcar "Permitir que el equipo apague este dispositivo".
echo Recomendado: UPS y no cerrar sesion de Windows.
pause
