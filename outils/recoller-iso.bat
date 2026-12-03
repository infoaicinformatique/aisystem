@echo off
rem IA-Station : recolle les morceaux de lISO telecharges depuis GitHub et verifie lempreinte.
rem Placez ce fichier dans le dossier des morceaux (.part0, .part1, .part2 et .sha256), puis double-cliquez.
cd /d "%~dp0"
set ISO=ia-station-24.04.5.iso
for %%f in (%ISO%.part0 %ISO%.part1 %ISO%.part2 %ISO%.sha256) do if not exist "%%f" (echo Fichier manquant : %%f & echo Telechargez les 3 morceaux et le fichier .sha256 dans ce dossier. & pause & exit /b 1)
echo Assemblage de %ISO% (environ 4 Go, une minute)...
copy /b %ISO%.part0 + %ISO%.part1 + %ISO%.part2 %ISO% >nul
if errorlevel 1 (echo Echec de lassemblage : place disque insuffisante ? & pause & exit /b 1)
echo Verification de lempreinte SHA-256...
set CALCULEE=
for /f "skip=1 delims=" %%h in (certutil -hashfile %ISO% SHA256) do if not defined CALCULEE set CALCULEE=%%h
set CALCULEE=%CALCULEE: =%
set /p ATTENDUE=<%ISO%.sha256
set ATTENDUE=%ATTENDUE:~0,64%
if /i "%CALCULEE%"=="%ATTENDUE%" (
  echo.
  echo ISO correcte : %~dp0%ISO%
  echo Gravez-la avec Rufus, en mode DD. Les fichiers .part peuvent etre supprimes.
) else (
  echo.
  echo ERREUR : lempreinte ne correspond pas. Retelechargez les morceaux.
  echo   attendue : %ATTENDUE%
  echo   obtenue  : %CALCULEE%
)
pause
