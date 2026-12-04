@echo off
rem IA-Station : recolle les morceaux de lISO telecharges depuis GitHub et verifie lempreinte.
rem Placez ce fichier dans le dossier des morceaux (.part0, .part1... et .sha256), puis double-cliquez.
setlocal enabledelayedexpansion
cd /d "%~dp0"
set ISO=ia-station-24.04.5.iso
set LISTE=
for %%i in (0 1 2 3 4 5 6 7 8 9) do if exist "%ISO%.part%%i" (if defined LISTE (set "LISTE=!LISTE! + %ISO%.part%%i") else (set "LISTE=%ISO%.part%%i"))
if not exist "%ISO%.part0" (echo Fichier manquant : %ISO%.part0 & echo Telechargez tous les morceaux et le fichier .sha256 dans ce dossier. & pause & exit /b 1)
if not exist "%ISO%.sha256" (echo Fichier manquant : %ISO%.sha256 & echo Telechargez tous les morceaux et le fichier .sha256 dans ce dossier. & pause & exit /b 1)
echo Assemblage de %ISO% (environ 4 Go, une minute) : !LISTE!
copy /b !LISTE! %ISO% >nul
if errorlevel 1 (echo Echec de lassemblage : place disque insuffisante ? & pause & exit /b 1)
echo Verification de lempreinte SHA-256...
set CALCULEE=
for /f "skip=1 delims=" %%h in ('certutil -hashfile "%ISO%" SHA256') do if not defined CALCULEE set "CALCULEE=%%h"
set "CALCULEE=!CALCULEE: =!"
set /p ATTENDUE=<"%ISO%.sha256"
set "ATTENDUE=!ATTENDUE:~0,64!"
if /i "!CALCULEE!"=="!ATTENDUE!" (
  echo.
  echo ISO correcte : %~dp0%ISO%
  echo Gravez-la avec Rufus, en mode DD. Les fichiers .part peuvent etre supprimes.
) else (
  echo.
  echo ERREUR : lempreinte ne correspond pas. Verifiez que tous les morceaux sont la, sinon retelechargez-les.
  echo   attendue : !ATTENDUE!
  echo   obtenue  : !CALCULEE!
)
pause
