"""桌宠常驻进程 v2：原生 Win32 透明光球 + pywebview 对话窗 + 托盘 + 守护（2026-12-08）。

启动：python -m src.pet.main    （start.ps1 自动拉起，开机自启随行）
架构（pywebview 在 Windows 做不出真透明窗——子窗口不吃 color key，实测黑块，
遂改原生）：
1. 光球：Win32 分层窗（UpdateLayeredWindow 逐像素 alpha）+ PIL 渲染，
   真透明悬浮：只剩光球+一行字。可拖动、单击弹对话、右键菜单。
2. 对话窗：pywebview（不透明深色面板，隐藏待命），点光球弹出。
3. SSE 消费线程：直连 /api/events，拿 tts_start 音量包络驱动光球光环扩散/聚拢。
4. 托盘（pystray）：常驻右下角；菜单 = 打开控制台 / 显示桌宠 / 重启服务 / 退出。
5. 守护（watchdog 线程）：大脑每 30s 探活，挂了自动杀尸重启；感知端掉线补拉。
6. 配置轮询：每 5s 读 /api/pet/state，控制台改开关 → 光球即时显隐。

设计原则：pet 与大脑解耦（纯 HTTP/SSE），大脑死掉时 pet 必须活着救它。
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

RUN_DIR = os.path.join(PROJECT_ROOT, "data", "run")
PET_HTML = os.path.join(PROJECT_ROOT, "src", "pet", "pet.html")
VENV_PY = os.path.join(PROJECT_ROOT, ".venv", "Scripts", "python.exe")

CHAT_W, CHAT_H = 380, 600

# 进程 DPI 感知：坐标/渲染统一走物理像素（高分屏不糊）
try:
    ctypes.windll.user32.SetProcessDPIAware()
except Exception:
    pass


def log(msg: str) -> None:
    line = f"[{time.strftime('%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)


def _read_host_port() -> tuple[str, int]:
    host, port = "127.0.0.1", 8100
    try:
        with open(os.path.join(PROJECT_ROOT, "config", "config.yaml"), encoding="utf-8") as f:
            for line in f:
                m = re.match(r"^\s*host:\s*(\S+)", line)
                if m:
                    host = m.group(1)
                m = re.match(r"^\s*port:\s*(\d+)", line)
                if m:
                    port = int(m.group(1))
    except Exception:
        pass
    return host, port


HOST, PORT = _read_host_port()
BASE = f"http://{HOST if HOST != '0.0.0.0' else '127.0.0.1'}:{PORT}"


# ---------------- HTTP 小工具 ----------------

def _req(path: str, method: str = "GET", body: dict | None = None, timeout: float = 3.0):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_ok(timeout: float = 3.0) -> bool:
    try:
        _req("/api/health", timeout=timeout)
        return True
    except Exception:
        return False


# ---------------- 进程管理（watchdog 的手） ----------------

def _pid_file(name: str) -> str:
    return os.path.join(RUN_DIR, f"{name}.pid")


def _read_pid(name: str) -> int | None:
    try:
        with open(_pid_file(name), encoding="utf-8") as f:
            return int(f.read().strip())
    except Exception:
        return None


def _write_pid(name: str, pid: int) -> None:
    os.makedirs(RUN_DIR, exist_ok=True)
    with open(_pid_file(name), "w", encoding="utf-8") as f:
        f.write(str(pid))


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        import psutil

        return psutil.pid_exists(pid)
    except Exception:
        return False


def _kill_pid_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                   capture_output=True, timeout=15)


def _scan_kill(marker: str) -> int:
    n = 0
    try:
        import psutil

        for p in psutil.process_iter(["pid", "cmdline"]):
            try:
                cmd = " ".join(p.info.get("cmdline") or [])
                if marker in cmd and "src.pet.main" not in cmd:
                    _kill_pid_tree(p.info["pid"])
                    n += 1
            except Exception:
                pass
    except Exception:
        pass
    return n


def _popen(args: list[str], log_name: str):
    os.makedirs(RUN_DIR, exist_ok=True)
    lf = open(os.path.join(RUN_DIR, log_name), "ab")
    return subprocess.Popen(
        [VENV_PY] + args, cwd=PROJECT_ROOT, stdout=lf, stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
    )


def start_brain() -> int:
    p = _popen(["-m", "uvicorn", "src.brain.server:app", "--host", HOST, "--port", str(PORT)], "brain-auto.log")
    _write_pid("brain", p.pid)
    log(f"大脑已拉起 pid={p.pid}")
    return p.pid


def start_sensor() -> int:
    p = _popen(["-m", "src.sensor.main"], "sensor-auto.log")
    _write_pid("sensor", p.pid)
    log(f"感知端已拉起 pid={p.pid}")
    return p.pid


def wait_health(seconds: float = 30.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < seconds:
        if http_ok(timeout=2):
            return True
        time.sleep(1.5)
    return False


def revive_all(reason: str) -> None:
    log(f"守护动作触发：{reason}")
    for pid in filter(pid_alive, [_read_pid("brain"), _read_pid("sensor")]):
        _kill_pid_tree(pid)
    _scan_kill("src.brain.server")
    _scan_kill("src.sensor.main")
    time.sleep(2)
    start_brain()
    ok = wait_health(30)
    log("大脑重启" + ("成功" if ok else "仍不健康（30s 后下轮再试）"))
    start_sensor()
    try:
        if ICON:
            ICON.notify("检测到服务掉线，已自动恢复。", "小桌 · 守护")
    except Exception:
        pass


# ---------------- 全局状态 ----------------

class State:
    config_enabled: bool | None = None
    ball_visible: bool = False
    chat_visible: bool = False
    brain_alive: bool = False
    # 光球动效状态（SSE 线程写，动画线程读）
    level: float = 0.0          # 感知端实时播放电平 0~1（含限幅+平滑，30Hz）
    level_ts: float = 0.0        # 最近一次电平时间戳（断流保护用）
    speaking: bool = False       # tts_start/tts_stop 状态信号
    speak_ts: float = 0.0        # 最近一次 tts_start 时刻（无显式 stop 的兜底）
    thinking: bool = False       # 生成中（think_start/think_stop）
    wake_flash: float = 0.0
    awake: bool = False


def _current_visual_state() -> str:
    """四态推断（优先级：说话 > 思考 > 聆听 > 空闲）。
    speaking 兼容無显式 stop 的链路：电平活跃优先，超 0.8s 无电平且 tts_start 超时则退出。"""
    now = time.monotonic()
    level_active = now - State.level_ts < 0.6 and State.level > 0.03
    if State.speaking or level_active:
        return "speak"
    if State.thinking:
        return "think"
    if State.awake:
        return "listen"
    return "idle"


BALL = None      # BallWindow 实例
CHAT = None      # pywebview 对话窗
ICON = None      # 托盘
BALL_SIZE = 0    # 球窗边长（main() 里赋值；吸附用）


# ---------------- 对话窗（pywebview） ----------------

class PetApi:
    """pet.html 可调用的原生能力"""

    def ping(self) -> str:
        return "pong"

    def brain_base(self) -> str:
        return BASE

    def move_by(self, dx: float, dy: float) -> bool:
        try:
            CHAT.move(CHAT.x + int(dx), CHAT.y + int(dy))
            return True
        except Exception:
            return False

    def hide_chat(self) -> bool:
        """收起对话窗（球不变）"""
        try:
            CHAT.hide()
            State.chat_visible = False
            return True
        except Exception:
            return False

    def open_console(self) -> bool:
        webbrowser.open(BASE)
        return True


def _dpi_scale() -> float:
    """系统 DPI 缩放（125% 屏=1.25）。pet 进程已 DPI-aware：Win32 用物理像素，
    pywebview move/resize 收逻辑像素——两套坐标换算全靠这个系数（实测踩坑）。"""
    try:
        user32 = ctypes.windll.user32
        try:
            dpi = user32.GetDpiForSystem()
        except Exception:
            dpi = 0
        if not dpi:
            hdc = user32.GetDC(None)
            dpi = ctypes.windll.gdi32.GetDeviceCaps(hdc, 88)  # LOGPIXELSX
            user32.ReleaseDC(None, hdc)
        return max(1.0, dpi / 96.0)
    except Exception:
        return 1.0


def _show_chat_near_ball() -> None:
    """对话窗在光球左上方弹出，不出屏。
    坐标铁律：原生球窗用物理像素；pywebview 的 move/尺寸吃逻辑像素（内部会 ×DPI）
    ——两套体系必须先换算，否则 125% 缩放屏上弹窗直接飞出屏幕（实测踩坑）。"""
    try:
        user32 = ctypes.windll.user32
        try:
            dpi = user32.GetDpiForSystem()
        except Exception:
            dpi = 96
        scale = max(1.0, (dpi or 96) / 96.0)
        sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)   # 物理
        bx, by = BALL.position                                            # 物理
        swl, shl = sw / scale, sh / scale                                  # 逻辑
        bxl, byl = bx / scale, by / scale
        ballw = BALL.size / scale                                          # 球窗逻辑宽
        x = min(max(8, bxl - (CHAT_W - ballw) / 2), swl - CHAT_W - 8)
        y = min(max(8, byl - CHAT_H + ballw), shl - CHAT_H - 16)
        CHAT.move(int(x), int(y))
        CHAT.show()
        State.chat_visible = True
    except Exception as e:
        log(f"对话窗弹出失败：{e}")


def _on_ball_click() -> None:
    """点光球：开/收 对话窗"""
    if State.chat_visible:
        try:
            CHAT.hide()
            State.chat_visible = False
        except Exception:
            pass
    else:
        _show_chat_near_ball()


def _on_ball_menu(action: str) -> None:
    if action == "打开对话":
        _show_chat_near_ball()
    elif action == "打开管理控制台":
        webbrowser.open(BASE)
    elif action == "隐藏悬浮球":
        try:
            _req("/api/pet/set", method="PUT", body={"enabled": False}, timeout=5)
            State.config_enabled = False
            log("光球右键：隐藏悬浮球")
        except Exception as e:
            log(f"右键隐藏失败：{e}")


def _save_pos() -> None:
    try:
        with open(os.path.join(RUN_DIR, "pet.pos"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"v": 2, "x": BALL.position[0], "y": BALL.position[1]}))
    except Exception:
        pass


def _load_pos() -> tuple[int | None, int | None]:
    """v2=物理像素；v1(旧)=逻辑像素，×1.25 迁移；无文件返回 None"""
    try:
        with open(os.path.join(RUN_DIR, "pet.pos"), encoding="utf-8") as f:
            d = json.loads(f.read())
        x, y = int(d["x"]), int(d["y"])
        if d.get("v") != 2:
            user32 = ctypes.windll.user32
            sw = user32.GetSystemMetrics(0)
            if sw:  # 旧逻辑坐标 → 物理等比
                x, y = int(x * sw / 1536), int(y * sw / 1536)
        return x, y
    except Exception:
        return None, None


def _default_pos() -> tuple[int, int]:
    user32 = ctypes.windll.user32
    w, h = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    return max(8, w - 200 - 24), max(8, h - 200 - 56)


def _make_icon_img():
    from PIL import Image, ImageDraw

    s = 64
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    cx = cy = s // 2
    for r, col, a in ((30, (59, 130, 246), 60), (26, (38, 198, 218), 110), (20, (38, 198, 218), 170)):
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col + (a,))
    d.ellipse([cx - 9, cy - 9, cx + 9, cy + 9], fill=(242, 250, 255, 255))
    return img


# ---------------- 光球诊断统计（每 10s 一条，排查 ULW 不上屏用；稳定后可拆） ----------------

def stats_loop() -> None:
    while True:
        time.sleep(10)
        try:
            s = BALL._stats if BALL else {}
            log(f"光球统计: post={s.get('post', 0)} proc={s.get('proc', 0)} ok={s.get('ok', 0)} "
                f"fail={s.get('fail', 0)} dib_fail={s.get('dib_fail', 0)} last_err={s.get('last_err', 0)} | "
                f"开关={State.config_enabled} 球可见={BALL.visible if BALL else '-'} "
                f"对话={State.chat_visible} 大脑活={State.brain_alive}")
        except Exception as e:
            log(f"统计线程异常: {e}")


# ---------------- SSE 消费：驱动光球光环 ----------------

def sse_loop() -> None:
    """直连大脑 /api/events：tts_start 音量包络 → 光球光环；wake → 闪亮"""
    import requests

    while True:
        try:
            with requests.get(BASE + "/api/events", stream=True, timeout=(3, None)) as r:
                buf = {}
                for line in r.iter_lines(decode_unicode=True):
                    if line is None:
                        continue
                    if line.startswith("data:"):
                        try:
                            msg = json.loads(line[5:].strip())
                        except Exception:
                            continue
                        t, d = msg.get("type"), msg.get("data") or {}
                        if t == "level":
                            State.level = float(d.get("v") or 0.0)
                            State.level_ts = time.monotonic()
                        elif t == "tts_start":
                            State.speaking = True
                            State.speak_ts = time.monotonic()
                        elif t == "tts_stop":
                            State.speaking = False
                        elif t == "think_start":
                            State.thinking = True
                        elif t == "think_stop":
                            State.thinking = False
                        elif t == "wake":
                            State.wake_flash = 1.0
                        elif t == "pet_config":
                            State.config_enabled = bool(d.get("enabled"))
        except Exception:
            pass
        time.sleep(3)


# ---------------- 动画线程：状态机帧率驱动 ----------------

def _status_text(vis_state: str) -> str:
    if not State.brain_alive:
        return "连接大脑中… 点击查看"
    if vis_state == "speak":
        return "正在说话…"
    if vis_state == "think":
        return "思考中…"
    if vis_state == "listen":
        return "在听你说… · 单击打开对话"
    return "待机中 · 说「小弟」唤醒"


def _snap_to_edge(x: int, y: int) -> None:
    """松手吸附：弹向左右屏幕边（留 12px 边距），300ms ease-out tween。"""
    try:
        user32 = ctypes.windll.user32
        sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        target_x = 12 if x + 84 < sw // 2 else sw - BALL_SIZE - 12
        target_y = min(max(8, y), sh - BALL_SIZE - 8)

        def _tween():
            sx, sy = x, y
            for k in range(1, 7):
                kk = k / 6
                e = 1 - (1 - kk) * (1 - kk)              # ease-out
                if BALL and BALL.dragging:               # 又拖上了就放弃吸附
                    return
                BALL.move_to(sx + (target_x - sx) * e, sy + (target_y - sy) * e)
                time.sleep(0.05)

        threading.Thread(target=_tween, daemon=True).start()
    except Exception:
        pass


def anim_loop() -> None:
    from src.pet.ball_render import BallRenderer

    renderer = BallRenderer()
    last_status = ""
    frame = 0
    while True:
        t0 = time.monotonic()
        try:
            # 实时电平（感知端 30Hz 上报，已含限幅+attack/release 平滑）；
            # 断流 0.6s 保护：大脑/感知端挂了光环不卡死在最大值
            level = State.level
            if time.monotonic() - State.level_ts > 0.6:
                level = 0.0
            level = max(0.0, min(1.0, level))

            # 无显式 tts_stop 的兜底：安静超 0.8s 且开嗓超 12s → 退出说话态
            if State.speaking and time.monotonic() - State.level_ts > 0.8 \
                    and time.monotonic() - State.speak_ts > 12:
                State.speaking = False

            flash = State.wake_flash
            if flash > 0:
                State.wake_flash = max(0.0, flash - 1 / 24 / 0.9)

            vis_state = _current_visual_state()

            # 拖拽降级：拖动中不重渲染（静态帧，松手后自然恢复）
            if BALL and not BALL.dragging:
                status = _status_text(vis_state)
                hover = bool(BALL.hover)
                img = renderer.render(vis_state, level, status, flash, hover=hover)
                if hover:
                    # 悬停 1.05x：放大居中裁切（球心不动）
                    big = img.resize((BALL_SIZE + 9, BALL_SIZE + 9))
                    img = big.crop((4, 4, 4 + BALL_SIZE, 4 + BALL_SIZE))
                BALL.paint(img)
                last_status = status
            frame += 1
        except Exception as e:
            log(f"渲染异常：{e}")
            time.sleep(1)
        # 帧率策略：说话/聆听 30fps，空闲/思考 20fps（渲染耗时补偿）
        cost = time.monotonic() - t0
        fps = 30 if _current_visual_state() in ("speak", "listen") else 20
        time.sleep(max(0.004, 1 / fps - cost))


# ---------------- 后台线程：watchdog + 配置轮询 + 状态轮询 ----------------

def watchdog_loop() -> None:
    time.sleep(12)
    while True:
        try:
            alive = http_ok()
            State.brain_alive = alive
            if not alive:
                revive_all("大脑探活失败（30s 一轮）")
            elif not pid_alive(_read_pid("sensor")):
                log("感知端进程不在 → 补拉")
                start_sensor()
        except Exception as e:
            log(f"watchdog 异常：{e}")
        time.sleep(30)


def config_loop() -> None:
    while True:
        try:
            if http_ok(timeout=2):
                enabled = bool(_req("/api/pet/state").get("enabled"))
                State.config_enabled = enabled
                if enabled and not BALL.visible:
                    BALL.show()
                    State.ball_visible = True
                elif not enabled and BALL.visible:
                    BALL.hide()
                    if State.chat_visible:
                        CHAT.hide()
                        State.chat_visible = False
                    State.ball_visible = False
        except Exception:
            pass
        time.sleep(5)


def status_loop() -> None:
    """感知端待机/活跃 → 光球状态文字"""
    while True:
        try:
            if http_ok(timeout=2):
                j = _req("/api/status", timeout=4)
                st = ((j.get("devices") or [{}])[0].get("st") or {})
                State.awake = st.get("audio") in ("awake", "running")
        except Exception:
            pass
        time.sleep(3)


# ---------------- 托盘（pystray） ----------------

def tray_toggle(_item=None) -> None:
    new = not bool(State.config_enabled)
    try:
        _req("/api/pet/set", method="PUT", body={"enabled": new}, timeout=5)
        State.config_enabled = new
        log(f"托盘切桌宠开关 → {new}")
    except Exception as e:
        log(f"托盘切换失败：{e}")


def tray_restart(_item=None) -> None:
    threading.Thread(target=revive_all, args=("托盘手动重启",), daemon=True).start()


def tray_quit(_item=None) -> None:
    log("托盘退出：停止全部服务")
    for pid in filter(pid_alive, [_read_pid("brain"), _read_pid("sensor")]):
        _kill_pid_tree(pid)
    _scan_kill("src.brain.server")
    _scan_kill("src.sensor.main")
    try:
        if ICON:
            ICON.stop()
    except Exception:
        pass
    os._exit(0)


def start_tray() -> None:
    global ICON
    import pystray

    menu = pystray.Menu(
        pystray.MenuItem("打开管理控制台", lambda _i: webbrowser.open(BASE), default=True),
        pystray.MenuItem("显示桌宠（桌面悬浮）", tray_toggle, checked=lambda _i: bool(State.config_enabled)),
        pystray.MenuItem("重启服务（大脑+感知端）", tray_restart),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出（停止全部）", tray_quit),
    )
    ICON = pystray.Icon("xiaozhuo", _make_icon_img(), "小桌 · 待命中（说「小弟」唤醒）", menu)
    ICON.run_detached()
    log("托盘图标已常驻")


# ---------------- 主流程 ----------------

def single_instance_ok() -> bool:
    old = _read_pid("pet")
    me, parent = os.getpid(), os.getppid()
    if old and old not in (me, parent) and pid_alive(old):
        try:
            import psutil

            p = psutil.Process(old)
            if "src.pet.main" in " ".join(p.cmdline()):
                print("已有桌宠进程在跑，本次静默退出", flush=True)
                return False
        except Exception:
            pass
    os.makedirs(RUN_DIR, exist_ok=True)
    _write_pid("pet", me)
    return True


def main() -> None:
    if not single_instance_ok():
        return

    from src.pet.ball_render import BALL as BALL_SIZE, BallRenderer
    from src.pet.ball_window import BallWindow

    x, y = _load_pos()
    if x is None:
        x, y = _default_pos()

    global BALL, CHAT, BALL_SIZE
    BALL = BallWindow(BALL_SIZE, (x, y), on_click=_on_ball_click,
                      on_menu={"打开对话": lambda: _on_ball_menu("打开对话"),
                               "打开管理控制台": lambda: _on_ball_menu("打开管理控制台"),
                               "隐藏悬浮球": lambda: _on_ball_menu("隐藏悬浮球")},
                      on_drag_end=lambda px, py: _snap_to_edge(px, py))

    # 对话窗：pywebview 隐藏待命（不透明深色面板；与 transparent 无关）
    import webview

    CHAT = webview.create_window(
        "小桌对话", PET_HTML, js_api=PetApi(),
        width=CHAT_W, height=CHAT_H,
        frameless=True, on_top=True, easy_drag=False,
        background_color="#0d1224", hidden=True,
    )

    boot_show = False
    try:
        if http_ok(timeout=2):
            boot_show = bool(_req("/api/pet/state").get("enabled"))
    except Exception:
        pass

    BALL.start()
    BALL.paint(BallRenderer().render("idle", 0.0, "正在连接大脑…"))
    if boot_show:
        BALL.show()
        State.ball_visible = True
    log(f"桌宠就绪：大脑 {BASE} · boot_show={boot_show}")

    threading.Thread(target=watchdog_loop, daemon=True).start()
    threading.Thread(target=config_loop, daemon=True).start()
    threading.Thread(target=status_loop, daemon=True).start()
    threading.Thread(target=sse_loop, daemon=True).start()
    threading.Thread(target=anim_loop, daemon=True).start()
    threading.Thread(target=stats_loop, daemon=True).start()

    def _stats_loop():
        # 光球渲染链路诊断（排查 ULW 不上屏用；稳定后可移除）
        while True:
            time.sleep(10)
            s = BALL._stats
            print(f"[光球诊断] post={s['post']} proc={s['proc']} ok={s['ok']} "
                  f"fail={s['fail']} dib_fail={s['dib_fail']} last_err={s['last_err']}", flush=True)

    threading.Thread(target=_stats_loop, daemon=True).start()
    start_tray()

    # 拖动结束持久化位置（低频采样）
    def _pos_saver():
        lx, ly = BALL.position
        while True:
            time.sleep(2)
            cx, cy = BALL.position
            if (cx, cy) != (lx, ly):
                lx, ly = cx, cy
                _save_pos()

    threading.Thread(target=_pos_saver, daemon=True).start()

    try:
        webview.start(gui="edgechrom")
    except Exception as e:
        log(f"EdgeChromium 后端不可用（{e}），回退默认后端")
        webview.start()
    log("窗口循环结束（进程退出）")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"桌宠进程异常退出：{type(e).__name__}: {e}")
        raise
