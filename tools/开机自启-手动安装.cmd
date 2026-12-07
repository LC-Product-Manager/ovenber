@echo off
chcp 65001 >nul
echo 正在安装小桌 Agent 开机自启...
copy /Y "E:\gongju\探索项目\xiaozhuo-agent\start_quiet.ps1" "%APPDATA%\XiaoZhuoAgent-start_quiet.ps1" >nul
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup')+'\小桌Agent.lnk');$s.TargetPath='powershell.exe';$s.Arguments='-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%APPDATA%\XiaoZhuoAgent-start_quiet.ps1"';$s.WorkingDirectory='E:\gongju\探索项目\xiaozhuo-agent';$s.WindowStyle=7;$s.Save()"
echo 完成！下次登录 Windows 小桌将静默启动（说「小弟」唤醒）。
pause
