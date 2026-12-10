"""光球渲染器 v4：透明玻璃球 + 谐波波纹环带 · 四状态驱动（2026-12-09 参考稿重制）。

视觉基准（参考《实时语音波纹可视化》设计稿）：
球体：透明玻璃质感——拟环面渐变描边环（conic 青→紫→粉）、内侧留亮、
      上部弧形高光反射（玻璃反光）+ 下部极淡折射光、内部近透明；
      深处保留极淡渐变防止球体“空透”。
波纹（说话/聆听主视觉）：极坐标闭合曲线环带——每条线在角度 θ 处半径 =
      base + i·gap + 谐波叠加（五瓣主叶 + 双重次涟漪），音量 lv 驱动振幅，
      外圈线起伏更大；线色沿角度取 青(#35e0ff)→紫(#7a5cff)→粉(#ff4fd8)；
      叠加混合发光（PIL 用 alpha_composite 近似加色）。
四状态（颜色 + 形态双通道；250ms ease-in-out 交叉淡入）：
    idle   冷灰蓝：玻璃球 + 刻度环慢转 + 内核呼吸
    listen 亮青蓝：波纹环带（外层）浅起 + 高亮窗加宽加速
    speak  青→紫→粉：波纹环带全开（谐波随电平放大）+ 高频脉动内核
    think  紫：粒子云（白芯亮点 + 连线）+ 刻度环反转

性能：波纹线 12 条×72 采样（PIL 版）、刻度/粒子 3x 超采样、流带/内核 2x、
      深空底/玻璃壳/外发光全部静态缓存；透明度逐元素 rgba。
球体边界铁律：所有动态元素不越球界 5%（半径 ≤ 62 / 球径 118）。
"""
from __future__ import annotations

import math as m
import random
import time as _t

# ---------------- 画布几何 ----------------
BALL = 168          # 窗口边长（物理像素；进程 DPI-aware）
C = BALL // 2       # 圆心
R = 59              # 球体边界半径（外环所在）
R_EDGE = 62         # 动态元素最大半径（球界 +5% 约束）
# 精细线条层超采样倍率（抗锯齿）：谱环/刻度/粒子 3x，流带/内核 2x
SS = 3
SS2 = 2

# ---------------- 状态定义 ----------------
IDLE, LISTEN, SPEAK, THINK = "idle", "listen", "speak", "think"

# 色表：dim(暗部-10°) / main(主色) / hi(高光+10°)；rgba 逐元素填色
_PAL = {
    IDLE:   {"dim": (108, 121, 142), "main": (148, 163, 184), "hi": (206, 217, 235),
             "ring": (100, 116, 139)},
    LISTEN: {"dim": (34, 82, 168), "main": (59, 130, 246), "hi": (156, 198, 255),
             "ring": (100, 116, 139)},
    SPEAK:  {"dim": (16, 158, 110), "main": (52, 208, 153), "hi": (186, 244, 220),
             "ring": (100, 116, 139)},
    THINK:  {"dim": (122, 62, 190), "main": (168, 85, 247), "hi": (228, 198, 255),
             "ring": (100, 116, 139)},
}
_GRAD_A = (16, 185, 129)    # 兼容色：说话渐变起（青绿 #10B981）
_GRAD_B = (168, 85, 247)    # 兼容色：说话渐变止（紫 #A855F7）
_NU = {"cyan": (53, 224, 255), "purple": (122, 92, 255), "pink": (255, 79, 216)}   # 参考稿三色

_WAVE_LINES = 12            # 波纹环带线数（PIL 版；参考稿26条太稠）
_WAVE_SEG = 60              # 每条线采样点

_TICK_SPEED = {IDLE: 7.0, LISTEN: 16.0, SPEAK: 26.0, THINK: -9.0}   # 刻度环相位（度/秒），思考反向
_TICK_TOTAL = 64
_BREATH = {IDLE: 3.5, LISTEN: 3.5, SPEAK: 0.8, THINK: 2.6}          # 内核呼吸周期（秒）
_SWITCH_MS = 0.25           # 状态切换交叉淡入时长（250ms ease-in-out）
_N_PARTICLES = 36           # 思考粒子（≤50）
_HIST_LEN = 64              # 谱环柱数


def _lerp(a, b, k):
    return a + (b - a) * k


def _mix(c1, c2, k):
    return tuple(int(round(_lerp(c1[i], c2[i], k))) for i in range(3))


def _mix_sat(c1, c2, k):
    """高饱和插值：中段提起（向上先转 HSV 饱和度拉伸再回），避免渐变中发灰"""
    base = _mix(c1, c2, k)
    # 中段提饱和：对每个通道向外拉离灰心
    ma = max(c1[i] for i in range(3)) + max(c2[i] for i in range(3))
    mi = min(c1[i] for i in range(3)) + min(c2[i] for i in range(3))
    mid = tuple((base[i] - (ma + mi) / 4) * 1.18 + (ma + mi) / 4 for i in range(3))
    return tuple(int(max(0, min(255, round(v)))) for v in mid)


def _ease(t):
    return t * t * (3 - 2 * t)


class BallRenderer:
    """有状态渲染器：假频谱环 / 粒子系统 / 刻度相位 / 状态过渡 / 静态缓存。
    状态与电平由 anim_loop 每帧喂入；线程模型——单动画线程独占调用。"""

    def __init__(self):
        self._hist: list[float] = []      # 电平历史（保留给淡出判断等）
        self._particles: list[dict] | None = None
        self._tick_phase = 0.0            # 刻度高亮窗相位（度）
        self._band_main = 0.0             # 主流带相位（弧度）
        self._band_sub = 2.1              # 副流带相位（独立，避免同频共振）
        self._spec_phase = 0.0            # 谱环旋转相位
        self._state = IDLE
        self._prev_state = IDLE
        self._switch_t = -10.0            # 最近切换时刻（monotonic）
        self._t_last = _t.monotonic()
        # 缓存
        self._bg = None                                  # 深空底 + 噪点（一张）
        self._glow_cache: dict[tuple, object] = {}       # 外发光/光核 分档缓存

    # ---------------- 外部入口 ----------------

    def render(self, state: str, level: float, text: str, flash: float = 0.0,
               hover: bool = False, t: float | None = None):
        """state: idle/listen/speak/think；level 0~1（说话音量）；
        text 球下文字；flash 唤醒闪亮；hover 悬停增强发光。"""
        from PIL import Image, ImageDraw

        now = t if t is not None else _t.monotonic()
        dt = min(0.2, max(0.001, now - self._t_last))
        self._t_last = now

        if state != self._state:
            self._prev_state, self._state = self._state, state
            self._switch_t = now
        k_sw = _ease(min(1.0, (now - self._switch_t) / _SWITCH_MS))   # 过渡进度

        # 颜色通道：状态主色 250ms 插值（不硬切）
        col_main = _mix(_PAL[self._prev_state]["main"], _PAL[state]["main"], k_sw)
        col_hi = _mix(_PAL[self._prev_state]["hi"], _PAL[state]["hi"], k_sw)

        lv = max(0.0, min(1.0, level))

        # 相位推进
        self._tick_phase = (self._tick_phase + _TICK_SPEED[state] * dt) % 360
        band_v = 0.55 + lv * 1.9             # 流带速度随音量
        self._band_main = (self._band_main + band_v * dt) % (2 * m.pi)
        self._band_sub = (self._band_sub + band_v * 0.65 * dt) % (2 * m.pi)   # 副带 0.65x
        self._spec_phase = (self._spec_phase + 14 * dt) % 360
        self._hist.append(lv)
        if len(self._hist) > _HIST_LEN:
            del self._hist[0]

        # ① 球底：透明玻璃壳（缓存）
        img = self._glass_layer().copy()

        # ② 波纹环带（说话/聆听主视觉；谐波叠加，音量驱动；叠层发光）
        if state in (SPEAK, LISTEN) or (self._prev_state in (SPEAK, LISTEN) and k_sw < 1.0):
            amp_scale = 1.0 if state in (SPEAK, LISTEN) else (1.0 - k_sw)
            if state == LISTEN and self._prev_state != LISTEN:
                amp_scale = k_sw * 0.55                       # 聆听态浅起
            elif state == LISTEN:
                amp_scale = 0.55
            img = Image.alpha_composite(img, self._wave_layer(now, lv, amp_scale))

        # ③ 说话态内层谱环（保留轻量版）：内侧密集细纹增加"频谱"细节
        if state == SPEAK or (self._prev_state == SPEAK and k_sw < 1.0):
            fade = k_sw if state == SPEAK else (1.0 - k_sw)
            img = Image.alpha_composite(img, self._innerspec_layer(lv, fade))

        # ④ 思考粒子（x,y,vx,vy,life；白芯亮点 + 近邻连线；3x）
        if state == THINK:
            img = Image.alpha_composite(img, self._particles_layer(dt))
        elif self._prev_state == THINK and k_sw < 1.0:
            img = Image.alpha_composite(img, self._particles_layer(dt, fade=1.0 - k_sw))

        # ⑤ 能量弧带（idle/listen 点缀，2 条圆周渐变弧）
        img = Image.alpha_composite(img, self._bands_layer(state, lv, k_sw, col_hi))

        # ⑥ 内核（呼吸脉动；说话高频）
        img = Image.alpha_composite(img, self._core_layer(state, lv, flash, now, col_main))

        # ⑦ HUD 刻度环（玻璃球外缘，最上层结构感）
        img = Image.alpha_composite(img, self._ring_layer(state, col_main, col_hi))

        # ⑨ 提示文字（球下，色随状态主色亮化）
        if text:
            d = ImageDraw.Draw(img)
            f = _font()
            tw2 = d.textlength(text, font=f)
            txt_col = tuple(min(255, int(c * 1.1) + 30) for c in col_main)
            d.text((C - tw2 / 2, BALL - 17), text, font=f, fill=txt_col + (240,))

        return img

    # ---------------- 分层实现 ----------------

    def _glass_layer(self):
        """透明玻璃球壳（缓存一次）：
        ①拟环面渐变描边环（青→紫→粉，粗实连续弧而非点状）
        ②内侧留亮（玻璃厚度棱线）
        ③上部弧形高光带（清透玻璃反光，锐亮不雾）
        ④内部漫射大幅减淡（清透感：α 从 0.32→0.10），底部折射光保留"""
        if self._bg is not None:
            return self._bg
        from PIL import Image, ImageDraw

        S = BALL
        layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))

        # ④ 内部冷色漫射（清透感基底）：中心淡冷紫雾 + 边缘一圈极淡暗膜（白底托底用）
        try:
            import numpy as np

            yy, xx = np.mgrid[0:S, 0:S].astype(np.float32)
            dist = np.hypot(xx - C + 0.5, yy - C + 0.5)
            k = np.clip(dist / (R - 6), 0, 1) ** 1.6
            c_in = np.array([88, 82, 136], dtype=np.float32)      # 淡冷紫
            alpha_f = (1 - k) * 0.12                              # 中心 α~0.12 清透
            # 边环暗膜：球体内侧 0~0.6 处不加水，只在 r∈[0.60,0.98] 加暗蓝灰 α~0.30
            edge = np.clip((dist / R - 0.60) / 0.38, 0, 1) * 0.30 * (1 - np.clip((dist - R) / 3, 0, 1))
            arr = np.dstack([np.broadcast_to(c_in[None, None], (S, S, 3)),
                             alpha_f * 255]).astype(np.float32)
            fog = Image.fromarray(arr.astype(np.uint8), "RGBA")
            dark = Image.new("RGBA", (S, S), (0, 0, 0, 0))
            dd = ImageDraw.Draw(dark)
            dd.ellipse([C - R + 1, C - R + 1, C + R - 1, C + R - 1], fill=(10, 12, 22, 0))
            # 环形暗膜（两圆相减近似）：大圆实心 → 内圆抠除
            dd.ellipse([C - R + 1, C - R + 1, C + R - 1, C + R - 1], fill=(16, 20, 36, 90))
            dd.ellipse([C - int(R * 0.60), C - int(R * 0.60),
                        C + int(R * 0.60), C + int(R * 0.60)], fill=(16, 20, 36, 0))
            layer = Image.alpha_composite(layer, fog)
            layer = Image.alpha_composite(layer, dark.filter(_blur(2.5)))
        except Exception:
            d0 = ImageDraw.Draw(layer)
            d0.ellipse([C - R + 12, C - R + 12, C + R - 12, C + R - 12],
                       fill=(88, 78, 130, 22))

        fine = Image.new("RGBA", (S * SS2, S * SS2), (0, 0, 0, 0))
        fd = ImageDraw.Draw(fine)
        c2 = C * SS2

        # ① 拟环面渐变描边环（青→紫→粉 三色闭环，首尾色一致保证无缝；粗实锐利弧）
        ring_r = R * SS2
        seg_n = 72
        # 三段弧：青(180°→300°)→紫(300°→60°)→粉(60°→180°)，每段内部再线性过渡
        # 色带定角度（PIL arc 0°在3点钟方向，逆时针为正）
        stops = [  # (start_deg, end_deg, colorA, colorB)
            (180, 300, _NU["cyan"], _NU["purple"]),
            (300, 420, _NU["purple"], _NU["pink"]),
            (60, 180, _NU["pink"], _NU["cyan"]),
        ]
        for a0, a1, ca, cb in stops:
            n_seg = max(2, int((a1 - a0) / 10))              # 每 10° 一小段
            for i in range(n_seg):
                kk = i / (n_seg - 1) if n_seg > 1 else 0
                col = _mix_sat(ca, cb, kk)
                s0, s1 = a0 + (a1 - a0) * i / n_seg, a0 + (a1 - a0) * (i + 1) / n_seg
                fd.arc([c2 - ring_r, c2 - ring_r, c2 + ring_r, c2 + ring_r],
                       s0, s1, fill=col + (240,), width=3 * SS2)
        # 描边环发光（轻柔光，外扩不出 5px）
        bloom = fine.copy().filter(_blur(2.6))

        # ② 内侧留亮棱线（玻璃厚度，双侧）+ 实线锐利描边（叠在 bloom 之上保锐）
        in_r = (R - 3.5) * SS2
        fd.ellipse([c2 - in_r, c2 - in_r, c2 + in_r, c2 + in_r],
                   outline=(225, 242, 255, 110), width=SS2)
        core_ring = fine.copy()                                   # 纯锐线版（无 blur）

        fine2 = Image.alpha_composite(fine, bloom.reduce_opacity if False else bloom)
        # 锐线压顶（bloom 之上叠回无模糊版：锐为主、光为晕）
        fine2 = Image.alpha_composite(fine2, core_ring)
        # ③ 上部弧形高光带（清透反光：锐亮弧线 + 柔晕）
        hl = Image.new("RGBA", (S * SS2, S * SS2), (0, 0, 0, 0))
        hd = ImageDraw.Draw(hl)
        hr = (R - 8) * SS2
        hd.arc([c2 - hr, c2 - hr, c2 + hr, c2 + hr], 198, 292,
               fill=(240, 250, 255, 230), width=2 * SS2 + 1)
        hd.arc([c2 - (hr - 7 * SS2), c2 - (hr - 7 * SS2),
                c2 + (hr - 7 * SS2), c2 + (hr - 7 * SS2)], 214, 276,
               fill=(235, 248, 255, 120), width=2 * SS2)
        hl_s = hl.resize((S, S), Image.BILINEAR)
        soft = hl_s.filter(_blur(2.2))

        layer = Image.alpha_composite(layer, fine2.resize((S, S), Image.BILINEAR))
        layer = Image.alpha_composite(layer, hl_s)
        layer = Image.alpha_composite(layer, soft)

        # 底部折射聚焦光束（清透玻璃聚光特征）
        btm = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        bd = ImageDraw.Draw(btm)
        br = R - 6
        bd.arc([C - br, C - br, C + br, C + br], 25, 115,
               fill=(160, 220, 255, 110), width=4)
        layer = Image.alpha_composite(layer, btm.filter(_blur(2.0)))

        self._bg = layer
        return layer

    def _wave_layer(self, now: float, lv: float, amp_scale: float = 1.0):
        """谐波波纹环带（参考稿核心视觉）：极坐标闭合曲线 ×14 条；
        每条线在角度 θ 处半径 = base + i·gap + 谐波(五瓣+双次涟漪·不对称波数)；
        音量驱动振幅、外圈起伏更大；线色沿角度 青→紫→粉 渐变；
        叠层自发光。3x 超采样（曲线是主体，给最高清晰度）。"""
        from PIL import Image, ImageDraw

        t = now
        L = Image.new("RGBA", (BALL * SS, BALL * SS), (0, 0, 0, 0))
        d = ImageDraw.Draw(L)
        c2 = C * SS
        base = 22 * SS                    # 内圈基准半径
        gap = 1.7 * SS                    # 线间距
        # 电平平滑（取近期均值，免高频抖动）
        vs = self._hist[-8:] if self._hist else [0.0]
        v = sum(vs) / len(vs)
        drive = 0.08 + v * 0.92           # 空闲也留微纹（活体感）
        drive *= amp_scale

        for i in range(_WAVE_LINES):
            band = i / _WAVE_LINES                        # 0 内 → 1 外
            pts = []
            for s in range(_WAVE_SEG):
                th = s / _WAVE_SEG * 2 * m.pi
                lobe = m.sin(th * 5 + t * 0.5 + i * 0.10)             # 五瓣主轮廓
                ripple = m.sin(th * 9 - t * 1.1 + i * 0.30) * 0.45 \
                       + m.sin(th * 3 + t * 0.8 + i * 0.55) * 0.55    # 次级涟漪
                # 非对称谱形：每条线内置随线序错开的频谱包络（不同方向不同高低）
                spec_env = 0.62 + 0.38 * m.sin(th * 2 + i * 0.9) \
                                     + 0.22 * m.sin(th * 7 - i * 1.3 + t * 0.35)
                # 音量驱动的瞬时错落（时间抖动让每帧形状都不同）
                live = (m.sin(th * 4 + t * 6.5 + i) * 0.4
                        + m.sin(th * 11 - t * 4.2 + i * 2.0) * 0.25) * v
                wobble = (lobe * 0.9 + ripple) * spec_env * (0.25 + band * 0.85) + live
                r = base + i * gap + wobble * (3.0 + drive * 22.5) * SS
                r = min(r, (R_EDGE - 6) * SS)
                pts.append((c2 + m.cos(th) * r, c2 + m.sin(th) * r))
            # 闭合 + 分段渐变着色（内浓外淡浓度梯度 + 内粗外细；沿角度青→紫→粉循环）
            a_base = int((0.38 + 0.55 * (1 - band)) * 255 * (0.65 + 0.35 * min(1.0, 0.25 + v)))
            lw = max(2, int((3.0 - 1.0 * band) * SS))
            step = 4
            for s in range(0, _WAVE_SEG, step):
                # 角→色：0~240° 青→紫→粉，240°~360° 粉→青（平滑闭环）
                hue = (s / _WAVE_SEG) * 360
                hue = (hue + i * 12) % 360                # 线序相位错开 → 多彩层叠
                if hue < 120:
                    col = _mix_sat(_NU["cyan"], _NU["purple"], hue / 120)
                elif hue < 240:
                    col = _mix_sat(_NU["purple"], _NU["pink"], (hue - 120) / 120)
                else:
                    col = _mix_sat(_NU["pink"], _NU["cyan"], (hue - 240) / 120)
                mid_pts = [pts[(s + q) % _WAVE_SEG] for q in range(0, step)]
                d.line(mid_pts + [pts[(s + step) % _WAVE_SEG] if s + step < _WAVE_SEG else pts[0]],
                       fill=col + (a_base,), width=lw)
        L = L.resize((BALL, BALL), Image.BILINEAR)
        # 三层合成：中心亮雾（大 blur）+ 中间柔光（中 blur）+ 顶部锐线
        halo = L.filter(_blur(7))
        glow = L.filter(_blur(2.0))
        out = Image.alpha_composite(halo, glow)
        out = Image.alpha_composite(out, L)
        return out

    def _innerspec_layer(self, lv: float, fade: float = 1.0):
        from PIL import Image, ImageDraw

        layer = Image.new("RGBA", (BALL * SS, BALL * SS), (0, 0, 0, 0))
        sd = ImageDraw.Draw(layer)
        tw = self._spec_phase
        for i in range(_HIST_LEN):
            f = 0.45 + 0.35 * m.sin(i * 0.55 + tw * 0.031) \
                + 0.25 * m.sin(i * 0.23 - tw * 0.019)
            amp = max(0.03, lv * max(0.05, f))
            ang = m.radians(i * 360 / _HIST_LEN + self._spec_phase)
            h = 1.5 + amp * 13.0
            r0, r1 = 20, min(20 + h, 30)
            co, si = m.cos(ang), m.sin(ang)
            col = _mix(_NU["cyan"], _NU["pink"], i / _HIST_LEN)
            sd.line([(C + r0 * co) * SS, (C + r0 * si) * SS,
                     (C + r1 * co) * SS, (C + r1 * si) * SS],
                    fill=col + (max(28, min(200, int((0.50 + 0.5 * amp) * 255 * fade))),),
                    width=SS)
        return layer.resize((BALL, BALL), Image.BILINEAR)

    def _core_blob(self, r: float, a: int):
        """光核（呼吸值量化到档）预渲染缓存：省每帧 blur。"""
        key = ("core", int(r * 2), a // 10)
        got = self._glow_cache.get(key)
        if got is not None:
            return got
        from PIL import Image, ImageDraw

        layer = Image.new("RGBA", (BALL, BALL), (0, 0, 0, 0))
        ImageDraw.Draw(layer).ellipse(
            [C - r, C - r, C + r, C + r], fill=(244, 250, 255, a))
        layer = layer.filter(_blur(3.5))
        self._cache_put(key, layer)
        return layer

    def _glow_layer(self, col: tuple, radius: float, alpha: int):
        """外发光晕（离屏缓存分级；发光用高光色（+10°），主再 ×1.18 提亮）。"""
        from PIL import Image, ImageDraw

        hi = tuple(min(255, int(c * 1.18)) for c in col)
        key = ("glow", hi, int(radius // 3), int(alpha // 12))
        got = self._glow_cache.get(key)
        if got is not None:
            return got
        layer = Image.new("RGBA", (BALL, BALL), (0, 0, 0, 0))
        r = R - 18
        ImageDraw.Draw(layer).ellipse([C - r, C - r, C + r, C + r], fill=hi + (alpha,))
        layer = layer.filter(_blur(max(8.0, radius)))
        self._cache_put(key, layer)
        return layer

    def _cache_put(self, key, layer):
        if len(self._glow_cache) > 90:
            self._glow_cache.clear()
        self._glow_cache[key] = layer

    def _bands_layer(self, state: str, lv: float, k_sw: float, col_hi):
        """2 条圆周流光带：主带（宽 4、α 高）+ 副带（0.65 倍速、独立相位）；2x 超采样。"""
        from PIL import Image, ImageDraw

        layer = Image.new("RGBA", (BALL * SS2, BALL * SS2), (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        speak_grad = state == SPEAK or (self._prev_state == SPEAK and k_sw < 1.0)
        cx = C * SS2

        def _band(phase, radius, span_deg, width, base_a):
            a0 = m.degrees(phase)
            n_seg = 16
            rr = radius * SS2
            for i in range(n_seg):
                s0 = a0 + span_deg * i / n_seg
                s1 = a0 + span_deg * (i + 1) / n_seg
                kk = i / (n_seg - 1)
                col = _mix(_GRAD_A, _GRAD_B, kk) if speak_grad else col_hi
                a = int(base_a * (0.30 + 0.70 * m.sin(m.pi * kk)))   # 弧两端淡出
                if a <= 8:
                    continue
                d.arc([cx - rr, cx - rr, cx + rr, cx + rr],
                      s0 % 360, s1 % 360, fill=col + (a,), width=max(2, width * SS2 - 1))

        speed_boost = 1.0 + lv * 0.8
        if speak_grad:
            _band(self._band_main * speed_boost, 51, 252, 4, 210)     # 主带：青绿→紫快流动
            _band(-self._band_sub * speed_boost, 45, 200, 3, 128)     # 副带：反向低透明
        else:
            _band(self._band_main, 51, 240, 4, 160)
            _band(-self._band_sub, 45, 190, 3, 104)
        layer = layer.resize((BALL, BALL), Image.BILINEAR)
        return layer.filter(_blur(0.5))

    def _particles_layer(self, dt: float, fade: float = 1.0):
        """思考态粒子云：独立 x,y,vx,vy,life；阻尼 0.97/帧 + 噪声驱动；白芯亮点；
        近邻(<30px)连线；3x 超采样。"""
        from PIL import Image, ImageDraw

        if self._particles is None:
            self._particles = []
            for _ in range(_N_PARTICLES):
                ang = random.uniform(0, 2 * m.pi)
                rr = random.uniform(5, 47)
                self._particles.append({
                    "x": C + rr * m.cos(ang), "y": C + rr * m.sin(ang),
                    "vx": random.uniform(-15, 15), "vy": random.uniform(-15, 15),
                    "life": random.uniform(0.3, 1.0), "max": random.uniform(0.9, 1.7),
                })
        pal = _PAL[THINK]
        layer = Image.new("RGBA", (BALL * SS, BALL * SS), (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        LINK = 30.0
        pts = []
        for p in self._particles:
            # 运动：阻尼 0.97/帧 + 微噪声（防停滞），圆形边界反弹
            p["vx"] = p["vx"] * (0.97 ** (dt * 30)) + random.uniform(-1, 1) * 7 * dt
            p["vy"] = p["vy"] * (0.97 ** (dt * 30)) + random.uniform(-1, 1) * 7 * dt
            p["x"] += p["vx"] * dt
            p["y"] += p["vy"] * dt
            rr = m.hypot(p["x"] - C, p["y"] - C)
            if rr > 48:
                nx, ny = (p["x"] - C) / rr, (p["y"] - C) / rr
                p["x"], p["y"] = C + nx * 48, C + ny * 48
                dot = p["vx"] * nx + p["vy"] * ny
                p["vx"] -= 1.7 * dot * nx
                p["vy"] -= 1.7 * dot * ny
            # 生命周期：消散（α 曲线前慢后快）→ 复活
            p["life"] -= dt
            if p["life"] <= 0:
                ang = random.uniform(0, 2 * m.pi)
                rr2 = random.uniform(5, 47)
                p.update({"x": C + rr2 * m.cos(ang), "y": C + rr2 * m.sin(ang),
                          "vx": random.uniform(-15, 15), "vy": random.uniform(-15, 15),
                          "life": p["max"]})
            k = max(0.0, p["life"] / p["max"])
            a = 0.60 + 0.40 * (k ** 1.5)
            # 双层亮点：紫色光晕底（宽）+ 白色芯（尖）
            r_h = (2.2 + a * 1.8) * SS
            col = _mix(pal["main"], pal["hi"], a)
            px, py = p["x"] * SS, p["y"] * SS
            pts.append((px, py, a))
            d.ellipse([px - r_h, py - r_h, px + r_h, py + r_h],
                      fill=col + (int(230 * a * fade),))
            r_c = 0.9 * SS
            d.ellipse([px - r_c, py - r_c, px + r_c, py + r_c],
                      fill=pal["hi"] + (int(235 * a * fade),))
        # 近邻连线（亮紫，α 随距离衰减）
        n = len(pts)
        for i in range(n):
            for j in range(i + 1, n):
                dx, dy = pts[i][0] - pts[j][0], pts[i][1] - pts[j][1]
                dist = m.hypot(dx, dy)
                if dist < LINK * SS:
                    ka = (1 - dist / (LINK * SS)) * min(pts[i][2], pts[j][2])
                    a = int(158 * ka * fade)
                    if a > 14:
                        d.line([pts[i][0], pts[i][1], pts[j][0], pts[j][1]],
                               fill=pal["hi"] + (a,), width=SS)
        return layer.resize((BALL, BALL), Image.BILINEAR)

    def _core_layer(self, state: str, lv: float, flash: float, now: float, col_main):
        """内核：呼吸脉动（idle 3.5s；speak 0.8s 高频+增亮）+ 核心分界环（2x 超采样）。"""
        from PIL import Image, ImageDraw

        period = _BREATH[state]
        phase = m.sin(2 * m.pi * now / period)
        breathe = 0.95 + 0.10 * (0.5 + 0.5 * phase)        # 0.95x~1.05x
        r = 12.5 * breathe + lv * 4.0 + flash * 5.0
        a = int(min(255, 170 + lv * 70 + flash * 90))
        layer = Image.new("RGBA", (BALL, BALL), (0, 0, 0, 0))
        # 核心分界环（主色）
        fine = Image.new("RGBA", (BALL * SS2, BALL * SS2), (0, 0, 0, 0))
        fd = ImageDraw.Draw(fine)
        ring_r = 22 + lv * 3.0
        c2 = C * SS2
        fd.ellipse([c2 - ring_r * SS2, c2 - ring_r * SS2, c2 + ring_r * SS2, c2 + ring_r * SS2],
                   outline=col_main + (165,), width=SS2)
        layer = Image.alpha_composite(layer, fine.resize((BALL, BALL), Image.BILINEAR))
        # 光核（白；呼吸值量化分档缓存）
        layer = Image.alpha_composite(layer, self._core_blob(r, a))
        # 内芯点（亮白）
        fine2 = Image.new("RGBA", (BALL * SS2, BALL * SS2), (0, 0, 0, 0))
        r_in = max(4.5, r * 0.5)
        ImageDraw.Draw(fine2).ellipse(
            [c2 - r_in * SS2, c2 - r_in * SS2, c2 + r_in * SS2, c2 + r_in * SS2],
            fill=(255, 255, 255, min(255, a + 30)))
        layer = Image.alpha_composite(layer, fine2.resize((BALL, BALL), Image.BILINEAR))
        return layer

    def _ring_layer(self, state: str, col_main, col_hi):
        """外环结构层：细金属环 + 78 段刻度 + 高亮旋转窗（彗尾渐变）；3x 超采样。"""
        from PIL import Image, ImageDraw

        layer = Image.new("RGBA", (BALL * SS, BALL * SS), (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        ring_col = _PAL[state]["ring"]
        c2, r2, rr2 = C * SS, R * SS, 56.5 * SS
        # 细金属环（球径边界）
        d.ellipse([c2 - r2, c2 - r2, c2 + r2, c2 + r2], outline=ring_col + (205,), width=2 * SS)
        # 刻度段：64 段断续弧（段 2.9° / 缺口 2.7°，小块下更疏更亮）
        seg, gap = 2.9, 2.7
        hl_center = self._tick_phase
        half = 44 if state in (LISTEN, SPEAK) else 30
        for i in range(_TICK_TOTAL):
            a0 = i * (seg + gap)
            da = (a0 - hl_center) % 360
            if da > 180:
                da = 360 - da
            if da < half:
                # 高亮窗：窗心最亮，余弦衰减（彗尾感）
                kk = 0.5 + 0.5 * m.cos(m.pi * da / half)
                col = _mix(ring_col, col_hi, 0.5 + 0.5 * kk)
                alpha = int(128 + 92 * kk)
                d.arc([c2 - rr2, c2 - rr2, c2 + rr2, c2 + rr2],
                      a0, a0 + seg, fill=col + (alpha,), width=3 * SS - 2)
            else:
                d.arc([c2 - rr2, c2 - rr2, c2 + rr2, c2 + rr2],
                      a0, a0 + seg, fill=(140, 158, 188, 148), width=2 * SS - 1)
        return layer.resize((BALL, BALL), Image.BILINEAR)


# ---------------- 小工具 ----------------

_sat_enabled = True


def _saturate(img, sat: float = 1.35, gain: float = 1.06):
    """全局饱和度/亮度增益（numpy；失败原样返回）。清透不灰蒙的关键工序。"""
    if not _sat_enabled:
        return img
    try:
        import numpy as np

        arr = np.asarray(img).astype(np.float32)
        rgb = arr[..., :3]
        gray = rgb.mean(axis=2, keepdims=True)
        arr[..., :3] = np.clip(((rgb - gray) * sat + gray) * gain, 0, 255)
        # α 不动，纯预乘归一
        from PIL import Image

        return Image.fromarray(arr.astype(np.uint8), "RGBA")
    except Exception:
        return img


_blur_cache_r: dict[float, object] = {}


def _blur(radius: float):
    """ImageFilter.GaussianBlur 对象缓存（避免每帧构建）"""
    from PIL import ImageFilter

    f = _blur_cache_r.get(radius)
    if f is None:
        f = ImageFilter.GaussianBlur(radius)
        _blur_cache_r[radius] = f
    return f


_FONT = None
_TEXT_FONT_SIZE = 12


def _font():
    global _FONT
    if _FONT is None:
        from PIL import ImageFont

        for p in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\msyhboot.ttc",
                  r"C:\Windows\Fonts\simhei.ttf"):
            try:
                _FONT = ImageFont.truetype(p, _TEXT_FONT_SIZE)
                break
            except Exception:
                continue
        if _FONT is None:
            _FONT = ImageFont.load_default()
    return _FONT

