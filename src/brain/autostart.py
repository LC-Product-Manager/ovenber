# -*- coding: utf-8 -*-
"""开机自启管理（三级降级）：
1) 启动文件夹 .lnk（标准方案）
2) 启动文件夹 .cmd（无 pywin32/lnk 被拒）
3) 写入项目 tools/ 下的「手动自启包」+ 返回手动指引（本机策略锁死系统自启区时的兜底）
"""
from __future__ import annotations

import os

STARTUP_DIR = os.path.join(
    os.environ.get("APPDATA", ""),
    r"Microsoft\Windows\Start Menu\Programs\Startup",
)


def _lnk_path() -> str:
    return os.path.join(STARTUP_DIR, "小桌Agent.lnk")


def _cmd_path() -> str:
    return os.path.join(STARTUP_DIR, "XiaoZhuoAgent.cmd")


def autostart_get() -> bool:
    return os.path.exists(_lnk_path()) or os.path.exists(_cmd_path())


def _write_lnk(script: str, project_root: str) -> bool:
    try:
        import pythoncom
        from win32com.client import Dispatch

        pythoncom.CoInitialize()
        shell = Dispatch("WScript.Shell")
        sc = shell.CreateShortCut(_lnk_path())
        sc.TargetPath = "powershell.exe"
        sc.Arguments = f'-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{script}"'
        sc.WorkingDirectory = project_root
        sc.WindowStyle = 7
        sc.Description = "小桌 Agent 开机静默启动"
        sc.Save()
        return True
    except Exception:
        return False


def _write_cmd(script: str) -> bool:
    try:
        with open(_cmd_path(), "w", encoding="utf-8") as f:
            f.write(
                "@echo off\r\n"
                f'powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{script}"\r\n'
            )
        return True
    except Exception:
        return False


def autostart_set(enabled: bool, project_root: str) -> tuple[bool, str]:
    """开=尽力落自启（三级降级）；关=清理所有已落痕迹。返回 (ok, note)。ok=False 仅当完全失败。"""
    script = os.path.join(project_root, "start_quiet.ps1")
    if not enabled:
        removed = []
        for p in (_lnk_path(), _cmd_path()):
            if os.path.exists(p):
                try:
                    os.remove(p)
                    removed.append(os.path.basename(p))
                except Exception:
                    pass
        return True, "已移除开机自启（" + ("、".join(removed) if removed else "无残留") + "）"
    if not os.path.exists(script):
        return False, "start_quiet.ps1 不存在"
    if _write_lnk(script, project_root):
        return True, "已开启开机自启（启动文件夹 .lnk；登录即静默拉起，说「小弟」唤醒）"
    if _write_cmd(script):
        return True, "已开启开机自启（启动文件夹 .cmd；登录即静默拉起，说「小弟」唤醒）"
    # 三级：本机策略锁死启动区 → 生成手动自启包
    try:
        pack = os.path.join(project_root, "tools", "开机自启-手动安装.cmd")
        os.makedirs(os.path.dirname(pack), exist_ok=True)
        with open(pack, "w", encoding="utf-8") as f:
            f.write(
                "@echo off\r\n"
                "chcp 65001 >nul\r\n"
                "echo 正在安装小桌 Agent 开机自启...\r\n"
                f'copy /Y "{script}" "%APPDATA%\\XiaoZhuoAgent-start_quiet.ps1" >nul\r\n'
                f'powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath(\'Startup\')+\'\\小桌Agent.lnk\');$s.TargetPath=\'powershell.exe\';$s.Arguments=\'-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"%APPDATA%\\XiaoZhuoAgent-start_quiet.ps1\"\';$s.WorkingDirectory=\'{project_root}\';$s.WindowStyle=7;$s.Save()"\r\n'
                "echo 完成！下次登录 Windows 小桌将静默启动（说「小弟」唤醒）。\r\n"
                "pause\r\n"
            )
        return True, ("本机策略限制了自动写入启动文件夹。已生成手动安装包：tools/开机自启-手动安装.cmd，"
                      "双击运行一次即可开启（右键以管理员身份运行更稳）。")
    except Exception as e:
        return False, f"自启完全失败：{e}"
