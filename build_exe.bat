@echo off
setlocal
pyinstaller --noconfirm --clean --onefile --windowed --name PixivFilter pixiv_filter.py
if errorlevel 1 exit /b %errorlevel%
echo Built: dist\PixivFilter.exe
