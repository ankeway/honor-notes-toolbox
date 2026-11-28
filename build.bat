@echo off
rem 一键打包「荣耀笔记工具箱」exe
rem 需要：Python 3.12+ 与 pyinstaller（pip install pyinstaller）

py -3.12 -m PyInstaller --noconfirm --onefile --windowed ^
  --name "荣耀笔记工具箱" ^
  --hidden-import=docx ^
  --icon=app_icon.ico ^
  --add-data "app_icon.png;." ^
  honor_toolbox.py

if errorlevel 1 (
  echo.
  echo 打包失败，请检查 pyinstaller 是否安装：pip install pyinstaller
  pause
  exit /b 1
)

echo.
echo 打包完成：dist\荣耀笔记工具箱.exe
pause
