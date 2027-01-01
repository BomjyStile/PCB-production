@echo off
chcp 65001 >nul
rem Сборка PCBStation.exe (запускать из папки с исходниками, Python 3.10+ в PATH)

echo === Установка библиотек ===
python -m pip install --upgrade pyinstaller pillow resvg-py gerbonara || goto :error

echo === Сборка ===
python -m PyInstaller --noconfirm --clean --noconsole --onedir --name PCBStation ^
  --collect-all resvg_py --collect-all gerbonara --hidden-import PIL.ImageTk ^
  pcb_station.py || goto :error

echo === Файлы рядом с exe ===
if exist ref.pm5s copy /Y ref.pm5s dist\PCBStation\ >nul
if exist LayerImport.uvtop copy /Y LayerImport.uvtop dist\PCBStation\ >nul
if not exist dist\PCBStation\ref.pm5s echo ВНИМАНИЕ: положите ref.pm5s в dist\PCBStation\
if not exist dist\PCBStation\LayerImport.uvtop echo ВНИМАНИЕ: положите LayerImport.uvtop в dist\PCBStation\

echo.
echo Готово: dist\PCBStation\PCBStation.exe
pause
exit /b 0

:error
echo.
echo Сборка не удалась, см. сообщения выше.
pause
exit /b 1
