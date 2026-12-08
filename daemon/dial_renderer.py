"""Oscar Orbit 原生 CoreGraphics 满屏像素风 466×466 圆屏渲染器。

核心技法：
- 在 233×233 虚拟像素画布上关闭抗锯齿精准绘制，再以 kCGInterpolationNone 最近邻 2× 锐利放大至 466×466；
- 外圈状态弧直贴物理玻璃最外缘（物理 r=220..231，零黑边浪费），内圈大字、3D 街机像素按钮、5×7 像素数字与 8-bit 闪电电量全部撑开；
- Mac 网页控制台与 C152 真机 AMOLED 100% 像素同源。
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
from functools import lru_cache
import math
import threading
import time
from typing import Any

import AppKit
import Foundation
import Quartz

try:
    import objc
except Exception:  # pragma: no cover
    objc = None  # type: ignore[assignment]

_RENDER_LOCK = threading.Lock()


def _autorelease_pool():
    return objc.autorelease_pool() if objc is not None else nullcontext()

SIZE = 466
VSIZE = 233
CX = 233.0
CY = 233.0
VCX = 116.5
VCY = 116.5
OUTER_RING_HIT_RADIUS = 178.0

# 5×7 经典复古像素数字与常用符号字模
PIXEL_GLYPHS: dict[str, list[str]] = {
    "0": ["01110", "10001", "10011", "10101", "11001", "10001", "01110"],
    "1": ["00100", "01100", "00100", "00100", "00100", "00100", "01110"],
    "2": ["01110", "10001", "00001", "00110", "01000", "10000", "11111"],
    "3": ["11110", "00001", "00001", "01110", "00001", "00001", "11110"],
    "4": ["00010", "00110", "01010", "10010", "11111", "00010", "00010"],
    "5": ["11111", "10000", "11110", "00001", "00001", "10001", "01110"],
    "6": ["01110", "10000", "11110", "10001", "10001", "10001", "01110"],
    "7": ["11111", "00001", "00010", "00100", "01000", "01000", "01000"],
    "8": ["01110", "10001", "10001", "01110", "10001", "10001", "01110"],
    "9": ["01110", "10001", "10001", "01111", "00001", "00010", "01100"],
    ":": ["000", "010", "010", "000", "010", "010", "000"],
    "%": ["11001", "11010", "00100", "01000", "10110", "00110", "00000"],
    "/": ["00001", "00010", "00100", "00100", "01000", "10000", "00000"],
    " ": ["000", "000", "000", "000", "000", "000", "000"],
}

BOLT_SPRITE = [
    "0001100",
    "0011000",
    "0110000",
    "1111110",
    "0001110",
    "0011000",
    "0110000",
    "1100000",
    "1000000",
]

PLAY_SPRITE = [
    "100000",
    "110000",
    "111000",
    "111100",
    "111000",
    "110000",
    "100000",
]

CHECK_SPRITE = [
    "0000001",
    "0000011",
    "0000110",
    "1001100",
    "1111000",
    "0110000",
]


def sector_index_from_point(x: float, y: float, total: int) -> int | None:
    """若落点位于外圈边缘环形选区（r >= 178px），返回对应的 0..min(total,12)-1 弧段序号；否则返回 None。"""
    ring_n = min(int(total), 12)
    if ring_n <= 0:
        return None
    dx = float(x) - CX
    dy = float(y) - CY
    if math.hypot(dx, dy) < OUTER_RING_HIT_RADIUS:
        return None
    angle_deg = (math.degrees(math.atan2(dx, -dy)) + 360.0) % 360.0
    seg_deg = 360.0 / ring_n
    idx = int(angle_deg // seg_deg)
    return min(ring_n - 1, max(0, idx))


def _rgba(r: int, g: int, b: int, a: float = 1.0) -> AppKit.NSColor:
    return AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(r / 255.0, g / 255.0, b / 255.0, a)


# 复古 OLED 深林绿像素色板
C_BG = _rgba(7, 14, 10)
C_GRID = _rgba(16, 30, 21)
C_SURFACE = _rgba(16, 31, 22)
C_BORDER = _rgba(52, 84, 58)
C_TEXT = _rgba(236, 242, 220)
C_SECONDARY = _rgba(154, 184, 146)
C_MUTED = _rgba(98, 128, 100)
C_GREEN = _rgba(102, 232, 152)
C_GREEN_DK = _rgba(20, 62, 36)
C_BOLT = _rgba(196, 255, 216)
C_AMBER = _rgba(255, 200, 92)
C_RED = _rgba(255, 114, 114)
C_BLUE = _rgba(96, 186, 255)
C_RING_IDLE_DIM = _rgba(50, 76, 56)
C_RING_INNER_HILITE = _rgba(244, 248, 232)
C_FB_OK_FG = _rgba(7, 24, 12)
C_FB_OK_SHADOW = _rgba(46, 132, 78)
C_FB_ERR_FG = _rgba(28, 8, 8)
C_FB_ERR_SHADOW = _rgba(152, 52, 52)

STATUS_STYLE = {
    1: {
        "label": "等你回复",
        "cta": "立即处理",
        "color": _rgba(255, 200, 92),
        "badge_bg": _rgba(54, 38, 12),
        "cta_bg": _rgba(255, 200, 92),
        "cta_fg": _rgba(24, 16, 4),
        "cta_shadow": _rgba(156, 112, 34),
    },
    2: {
        "label": "执行异常",
        "cta": "立即排查",
        "color": _rgba(255, 114, 114),
        "badge_bg": _rgba(56, 18, 18),
        "cta_bg": _rgba(255, 114, 114),
        "cta_fg": _rgba(28, 8, 8),
        "cta_shadow": _rgba(152, 52, 52),
    },
    3: {
        "label": "子代理并行",
        "cta": "直达终端",
        "color": _rgba(196, 152, 255),
        "badge_bg": _rgba(36, 24, 58),
        "cta_bg": _rgba(236, 242, 220),
        "cta_fg": _rgba(7, 14, 10),
        "cta_shadow": _rgba(116, 136, 106),
    },
    4: {
        "label": "正在运行",
        "cta": "直达终端",
        "color": _rgba(96, 186, 255),
        "badge_bg": _rgba(16, 38, 56),
        "cta_bg": _rgba(236, 242, 220),
        "cta_fg": _rgba(7, 14, 10),
        "cta_shadow": _rgba(116, 136, 106),
    },
    5: {
        "label": "已交付待看",
        "cta": "去验收",
        "color": _rgba(102, 232, 152),
        "badge_bg": _rgba(16, 52, 30),
        "cta_bg": _rgba(102, 232, 152),
        "cta_fg": _rgba(7, 24, 12),
        "cta_shadow": _rgba(46, 132, 78),
    },
    6: {
        "label": "当前待命",
        "cta": "直达终端",
        "color": _rgba(116, 142, 122),
        "badge_bg": _rgba(18, 32, 23),
        "cta_bg": _rgba(236, 242, 220),
        "cta_fg": _rgba(7, 14, 10),
        "cta_shadow": _rgba(116, 136, 106),
    },
}


def _fill_px(x: float, y: float, w: float, h: float, col: AppKit.NSColor) -> None:
    col.setFill()
    AppKit.NSBezierPath.fillRect_(((int(round(x)), int(round(y))), (int(round(w)), int(round(h)))))


def _draw_sprite(sprite: list[str], x0: float, y0: float, col: AppKit.NSColor, scale: int = 1) -> None:
    col.setFill()
    ix0, iy0 = int(round(x0)), int(round(y0))
    for r, row in enumerate(sprite):
        for c, ch in enumerate(row):
            if ch == "1":
                AppKit.NSBezierPath.fillRect_(((ix0 + c * scale, iy0 + r * scale), (scale, scale)))


def _measure_pixel_text(text: str, scale: int = 1, gap: int = 1) -> int:
    w = 0
    for idx, ch in enumerate(text):
        g = PIXEL_GLYPHS.get(ch, PIXEL_GLYPHS[" "])
        w += len(g[0]) * scale + (gap * scale if idx + 1 < len(text) else 0)
    return w


def _draw_pixel_text(text: str, x0: float, y0: float, col: AppKit.NSColor, scale: int = 1, gap: int = 1) -> None:
    x = int(round(x0))
    y = int(round(y0))
    for ch in text:
        g = PIXEL_GLYPHS.get(ch, PIXEL_GLYPHS[" "])
        _draw_sprite(g, x, y, col, scale=scale)
        x += (len(g[0]) + gap) * scale


def _draw_pixel_box(
    x: float,
    y: float,
    w: float,
    h: float,
    fill_col: AppKit.NSColor | None,
    border_col: AppKit.NSColor | None,
    shadow_col: AppKit.NSColor | None = None,
    notch: int = 2,
) -> None:
    """绘制纯正阶梯切角像素框（支持 3D 底部厚度阴影）。"""
    ix, iy, iw, ih = int(round(x)), int(round(y)), int(round(w)), int(round(h))
    if shadow_col is not None:
        _fill_px(ix + notch, iy + ih, iw - notch * 2, 3, shadow_col)
        _fill_px(ix + 1, iy + ih - 1, iw - 2, 2, shadow_col)
    if fill_col is not None:
        _fill_px(ix + notch, iy, iw - notch * 2, ih, fill_col)
        _fill_px(ix, iy + notch, iw, ih - notch * 2, fill_col)
        if notch >= 2:
            _fill_px(ix + 1, iy + 1, iw - 2, ih - 2, fill_col)
    if border_col is not None:
        _fill_px(ix + notch, iy, iw - notch * 2, 1, border_col)
        _fill_px(ix + notch, iy + ih - 1, iw - notch * 2, 1, border_col)
        _fill_px(ix, iy + notch, 1, ih - notch * 2, border_col)
        _fill_px(ix + iw - 1, iy + notch, 1, ih - notch * 2, border_col)
        if notch >= 2:
            _fill_px(ix + 1, iy + 1, 1, 1, border_col)
            _fill_px(ix + iw - 2, iy + 1, 1, 1, border_col)
            _fill_px(ix + 1, iy + ih - 2, 1, 1, border_col)
            _fill_px(ix + iw - 2, iy + ih - 2, 1, 1, border_col)


@lru_cache(maxsize=32)
def _font(size: float, bold: bool = True) -> AppKit.NSFont:
    name = "PingFangSC-Semibold" if bold else "PingFangSC-Regular"
    f = AppKit.NSFont.fontWithName_size_(name, size)
    if f is not None:
        return f
    return AppKit.NSFont.boldSystemFontOfSize_(size) if bold else AppKit.NSFont.systemFontOfSize_(size)


def _draw_crisp_text(
    text: str,
    y_top: float,
    width: float,
    height: float,
    size: float,
    color: AppKit.NSColor,
    cx: float = VCX,
    bold: bool = True,
    max_lines: int = 1,
    line_spacing: float = 2.0,
) -> None:
    """在 233×233 虚拟像素网格上关闭抗锯齿绘制中文，2× 放大后呈现锐利像素字。"""
    style = AppKit.NSMutableParagraphStyle.alloc().init()
    style.setAlignment_(AppKit.NSTextAlignmentCenter)
    style.setLineBreakMode_(
        AppKit.NSLineBreakByCharWrapping if max_lines > 1 else AppKit.NSLineBreakByTruncatingTail
    )
    style.setLineSpacing_(line_spacing)
    attrs = {
        AppKit.NSFontAttributeName: _font(size, bold=bold),
        AppKit.NSForegroundColorAttributeName: color,
        AppKit.NSParagraphStyleAttributeName: style,
    }
    attr_str = Foundation.NSAttributedString.alloc().initWithString_attributes_(text or "", attrs)
    rect = ((cx - width / 2.0, y_top), (width, height))
    attr_str.drawWithRect_options_(
        rect,
        AppKit.NSStringDrawingUsesLineFragmentOrigin | AppKit.NSStringDrawingTruncatesLastVisibleLine,
    )


def _draw_pixel_battery(cx: float, cy: float, pct: int, charging: bool) -> None:
    """绘制像素风电量胶囊：充电态带翠绿像素框+8-bit闪电，拔电态无框极简。"""
    pct_c = max(0, min(100, int(pct)))
    label = f"{pct_c}%"
    txt_w = _measure_pixel_text(label, scale=1, gap=1)
    bw = 14  # 12px 主体 + 2px 电极

    if charging:
        col = C_GREEN
        bolt_w = 7
        inner_w = bolt_w + 3 + bw + 3 + txt_w
        box_w = inner_w + 10
        _draw_pixel_box(cx - box_w / 2.0, cy - 8, box_w, 17, C_GREEN_DK, C_GREEN, notch=2)
        x = int(round(cx - inner_w / 2.0))
        _draw_sprite(BOLT_SPRITE, x, cy - 4, C_BOLT, scale=1)
        x += bolt_w + 3
        # 像素电池
        _fill_px(x, cy - 3, 12, 7, col)
        _fill_px(x + 1, cy - 2, 10, 5, C_GREEN_DK)
        fill_w = max(2, int(round(8 * pct_c / 100.0)))
        _fill_px(x + 2, cy - 1, fill_w, 3, col)
        _fill_px(x + 12, cy - 1, 2, 3, col)
        _draw_pixel_text(label, x + bw + 3, cy - 3, col, scale=1, gap=1)
    else:
        col = C_RED if pct_c <= 15 else (C_AMBER if pct_c <= 25 else C_SECONDARY)
        inner_w = bw + 4 + txt_w
        x = int(round(cx - inner_w / 2.0))
        _fill_px(x, cy - 3, 12, 7, col)
        _fill_px(x + 1, cy - 2, 10, 5, C_BG)
        fill_w = max(2, int(round(8 * pct_c / 100.0)))
        _fill_px(x + 2, cy - 1, fill_w, 3, col)
        _fill_px(x + 12, cy - 1, 2, 3, col)
        _draw_pixel_text(label, x + bw + 4, cy - 3, col, scale=1, gap=1)


def _draw_dot_matrix_bg(inner_r: float = 104.0) -> None:
    _fill_px(0, 0, VSIZE, VSIZE, C_BG)
    for gx in range(4, VSIZE, 8):
        for gy in range(4, VSIZE, 8):
            if math.hypot(gx - VCX, gy - VCY) < inner_r:
                _fill_px(gx, gy, 1, 1, C_GRID)


def _draw_pixel_ring_fullbleed(sessions: list[dict[str, Any]], cur_idx: int) -> None:
    """贴到玻璃最外缘的 360° 像素弧环（逻辑 r=109..114.5 → 物理 r=218..230，几乎零外边距）。"""
    ring_n = min(len(sessions), 12)
    if ring_n <= 0:
        # 空闲态给一圈暗绿像素边框
        for k in range(180):
            rad = math.radians(k * 2.0 - 90.0)
            _fill_px(VCX + 112.5 * math.cos(rad), VCY + 112.5 * math.sin(rad), 2, 2, C_BORDER)
        return

    gap_deg = 4.6 if ring_n > 1 else 0.0
    seg_deg = 360.0 / ring_n
    for i in range(ring_n):
        st = int(sessions[i].get("st") or 6)
        is_cur = (i == cur_idx)
        style_col = STATUS_STYLE.get(st, STATUS_STYLE[6])["color"]
        if st == 6:
            base_col = C_TEXT if is_cur else C_RING_IDLE_DIM
        else:
            base_col = style_col

        a0 = i * seg_deg + gap_deg / 2.0
        a1 = (i + 1) * seg_deg - gap_deg / 2.0
        if a1 <= a0:
            a1 = a0 + 2.0

        r_outer = 114.0
        r_inner = 107.5 if is_cur else 110.0
        steps = max(24, int((a1 - a0) * 2.2))
        for k in range(steps + 1):
            deg = a0 + (a1 - a0) * (k / steps)
            rad = math.radians(deg - 90.0)
            ca, sa = math.cos(rad), math.sin(rad)
            rr = r_inner
            while rr <= r_outer:
                px = int(round(VCX + rr * ca))
                py = int(round(VCY + rr * sa))
                col = C_RING_INNER_HILITE if (is_cur and rr <= r_inner + 1.1) else base_col
                _fill_px(px, py, 1, 1, col)
                rr += 0.9


def _draw_clock_face(snap: dict[str, Any], now_ts: float) -> None:
    """满屏复古像素待机表盘（带 ±2 逻辑像素 AMOLED 防烧屏漂移）。"""
    drift = (now_ts % 120.0) / 120.0 * math.pi * 2.0
    ox = int(round(math.cos(drift) * 2.0))
    oy = int(round(math.sin(drift) * 2.0))
    cx = VCX + ox
    cy = VCY + oy

    _draw_dot_matrix_bg(102.0)

    # 60 满屏像素表盘刻度（直抵最外缘 r=114.5 → 物理 r=230！）
    for i in range(60):
        rad = math.radians(i * 6.0 - 90.0)
        card = (i % 15) == 0
        maj = (i % 5) == 0
        r1 = 103.0 if card else (107.5 if maj else 111.5)
        r2 = 114.5
        col = C_TEXT if card else (C_GREEN if maj else C_BORDER)
        rr = r1
        while rr <= r2:
            _fill_px(cx + rr * math.cos(rad), cy + rr * math.sin(rad), 2 if card else 1, 2 if card else 1, col)
            rr += 0.85

    dt = datetime.fromtimestamp(now_ts)
    week_cn = ["一", "二", "三", "四", "五", "六", "日"][dt.weekday()]
    date_str = f"{dt.month}月{dt.day}日 周{week_cn}"
    time_str = dt.strftime("%H:%M")

    # 顶部像素电量胶囊
    dev = snap.get("device") or {}
    batt = dev.get("batt")
    if batt is not None:
        _draw_pixel_battery(cx, 44.0 + oy, int(batt), bool(dev.get("chg")))
    else:
        _draw_crisp_text("OSCAR ORBIT", 38 + oy, 110, 14, 8.5, C_MUTED, cx=cx, bold=True)

    # 超大粗犷像素时钟（scale=5，视觉极爽）
    tw = _measure_pixel_text(time_str, scale=5, gap=1)
    _draw_pixel_text(time_str, cx - tw / 2.0, 74 + oy, C_TEXT, scale=5, gap=1)

    # 清晰日期（10pt 逻辑 = 20px 物理）
    _draw_crisp_text(date_str, 122 + oy, 140, 16, 10.0, C_SECONDARY, cx=cx, bold=False)

    # 底部像素待命条
    total = int(snap.get("total") or 0)
    pill_txt = f"{total} 个会话待命" if total > 0 else "安静待机"
    _draw_pixel_box(cx - 58, 152 + oy, 116, 22, C_SURFACE, C_BORDER, notch=2)
    _draw_crisp_text(pill_txt, 156 + oy, 108, 15, 9.5, C_GREEN, cx=cx, bold=True)


def _draw_focus_card(snap: dict[str, Any], now_ts: float) -> None:
    """满屏像素风焦点大卡（外圈贴满玻璃边缘，大字标题 + 3D 街机按钮全撑开）。"""
    sessions = snap.get("allSessions") or []
    total = len(sessions)
    selected_key = snap.get("selectedKey") or ""

    cur_idx = 0
    for idx, item in enumerate(sessions):
        if item.get("key") == selected_key:
            cur_idx = idx
            break
    cur = sessions[cur_idx] if sessions else None
    cur_st = int(cur["st"]) if cur else 6
    style = STATUS_STYLE.get(cur_st, STATUS_STYLE[6])

    _draw_dot_matrix_bg(106.0)
    _draw_pixel_ring_fullbleed(sessions, cur_idx)

    # 1. 顶部时间 + 像素电量（收在内圈 r<175 安全区内，点此切纯时钟）
    dt = datetime.fromtimestamp(now_ts)
    time_str = dt.strftime("%H:%M")
    dev = snap.get("device") or {}
    batt = dev.get("batt")
    tw = _measure_pixel_text(time_str, scale=2, gap=1)
    if batt is not None:
        is_chg = bool(dev.get("chg"))
        _draw_pixel_text(time_str, VCX - tw - (3 if is_chg else 1), 33, C_TEXT, scale=2, gap=1)
        _draw_pixel_battery(VCX + (36 if is_chg else 28), 40.0, int(batt), is_chg)
    else:
        _draw_pixel_text(time_str, VCX - tw / 2.0, 33, C_TEXT, scale=2, gap=1)

    # 全局概览（清晰 9pt 像素中文）
    busy = int(snap.get("busy") or 0)
    att = int(snap.get("attention") or 0)
    if total == 0:
        top_sub, top_col = "暂无运行中的会话", C_MUTED
    elif att > 0 and busy > 0:
        top_sub, top_col = f"{att} 待处理 · {busy} 运行中", C_AMBER
    elif att > 0:
        top_sub, top_col = f"{att} 待处理 · 共 {total}", C_AMBER
    elif busy > 0:
        top_sub, top_col = f"{busy} 运行中 · 共 {total}", C_BLUE
    else:
        top_sub, top_col = f"{total} 个会话待命", C_SECONDARY
    _draw_crisp_text(top_sub, 52, 150, 14, 9.0, top_col, bold=False)

    # 2. 中央大卡片区
    if cur is None:
        _draw_crisp_text("全部空闲", 96, 170, 26, 16.0, C_TEXT, bold=True)
        _draw_crisp_text("在终端或 Orca 启动即现", 128, 176, 16, 9.5, C_SECONDARY, bold=False)
    else:
        # 像素状态标签框
        st_col = style["color"]
        elapsed_txt = cur.get("elapsedText") or ""
        if cur_st == 3 and int(cur.get("agents") or 0) > 0:
            badge_txt = f"{cur['agents']} 子代理并行"
        elif cur_st in (1, 2, 4, 5) and elapsed_txt:
            badge_txt = f"{style['label']} · {elapsed_txt}"
        else:
            badge_txt = style["label"]
        bw = min(132, max(82, len(badge_txt) * 9 + 24))
        _draw_pixel_box(VCX - bw / 2.0, 68, bw, 18, style["badge_bg"], st_col, notch=2)
        _fill_px(VCX - bw / 2.0 + 7, 74, 5, 5, st_col)
        _draw_crisp_text(badge_txt, 70, bw - 18, 14, 9.2, st_col, cx=VCX + 4.0, bold=True)

        # 满屏超大像素中文标题（撑满 194 逻辑宽 = 388 物理像素，绝不浪费空间！）
        title = cur.get("fullTitle") or cur.get("title") or "未命名会话"
        est_two = len(title) > 10
        title_size = 17.0 if len(title) <= 11 else (15.5 if len(title) <= 18 else 14.0)
        title_y = 92.0 if est_two else 101.0
        _draw_crisp_text(title, title_y, 194.0, 46.0, title_size, C_TEXT, bold=True, max_lines=2, line_spacing=2.5)

        # 副标题 + 终端来源（清晰 9.5pt）
        term = cur.get("term") or ""
        term_label = (
            "Orca"
            if term == "orca"
            else ("iTerm2" if term == "iterm" else ("Ghostty" if term == "ghostty" else "终端"))
        )
        sub = cur.get("sub") or style["label"]
        _draw_crisp_text(f"{sub} · {term_label}", 138.0, 182.0, 15.0, 9.2, C_SECONDARY, bold=False)

        # 3D 街机像素大按钮「▶ 直达终端 / 直达 Orca」
        fb_txt = snap.get("focusFeedback") or ""
        if fb_txt:
            ok_fb = fb_txt.startswith("✓")
            cta_bg = C_GREEN if ok_fb else C_RED
            cta_fg = C_FB_OK_FG if ok_fb else C_FB_ERR_FG
            cta_shadow = C_FB_OK_SHADOW if ok_fb else C_FB_ERR_SHADOW
            cta_label = fb_txt.lstrip("✓ ").strip() or "已直达"
            sprite = CHECK_SPRITE
        else:
            cta_bg = style["cta_bg"]
            cta_fg = style["cta_fg"]
            cta_shadow = style["cta_shadow"]
            cta_label = "直达 Orca" if (term == "orca" and style["cta"] == "直达终端") else style["cta"]
            sprite = PLAY_SPRITE

        btn_w = 132
        _draw_pixel_box(VCX - btn_w / 2.0, 156, btn_w, 28, cta_bg, cta_bg, shadow_col=cta_shadow, notch=2)
        _draw_sprite(sprite, VCX - 42, 166, cta_fg, scale=1)
        _draw_crisp_text(cta_label, 161, 86, 20, 11.8, cta_fg, cx=VCX + 7.0, bold=True)

    # 3. 内圈底部像素序号（留出 6 点钟外圈弧段给边缘直选）
    if total > 0:
        cnt = f"{cur_idx + 1}/{total}"
        cw = _measure_pixel_text(cnt, scale=1, gap=1)
        _draw_pixel_text(cnt, VCX - cw / 2.0, 193, C_MUTED, scale=1, gap=1)


def _new_bitmap_rep(size: int) -> AppKit.NSBitmapImageRep:
    return AppKit.NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
        None, size, size, 8, 4, True, False, AppKit.NSCalibratedRGBColorSpace, 0, 0
    )


def _encode_jpeg(rep: AppKit.NSBitmapImageRep, quality: float = 0.72) -> bytes:
    """用 Foundation getBytes_length_ 提取 JPEG 字节，避开 Python 3.14 + PyObjC 下 bytes(NSData) 泄漏整段缓冲的问题。"""
    data = rep.representationUsingType_properties_(
        AppKit.NSBitmapImageFileTypeJPEG,
        {AppKit.NSImageCompressionFactor: quality, AppKit.NSImageProgressive: False},
    )
    if data is None:
        return b""
    length = int(data.length())
    if length <= 0:
        return b""
    buf = bytearray(length)
    data.getBytes_length_(buf, length)
    return bytes(buf)


def render_dial_frames(snap: dict[str, Any], now_ts: float | None = None) -> tuple[bytes, bytes]:
    """233×233 虚拟像素网格锐利绘制 → 最近邻 2× 放大至 466×466，同时输出正向图与 C152 180° 推屏图。"""
    ts = now_ts if now_ts is not None else time.time()

    # 串行化 AppKit 绘制并包裹 autorelease_pool，防止后台常驻线程里 ObjC/CoreGraphics 对象永久堆积泄漏
    with _RENDER_LOCK, _autorelease_pool():
        # 1. 在 233×233 虚拟像素画布上关闭抗锯齿渲染
        vrep = _new_bitmap_rep(VSIZE)
        vctx = AppKit.NSGraphicsContext.graphicsContextWithBitmapImageRep_(vrep)
        vcg = vctx.CGContext()
        Quartz.CGContextSetAllowsAntialiasing(vcg, False)
        Quartz.CGContextSetShouldAntialias(vcg, False)
        Quartz.CGContextSetShouldSmoothFonts(vcg, False)
        Quartz.CGContextTranslateCTM(vcg, 0.0, float(VSIZE))
        Quartz.CGContextScaleCTM(vcg, 1.0, -1.0)

        flipped_ctx = AppKit.NSGraphicsContext.graphicsContextWithCGContext_flipped_(vcg, True)
        AppKit.NSGraphicsContext.saveGraphicsState()
        try:
            AppKit.NSGraphicsContext.setCurrentContext_(flipped_ctx)
            if snap.get("mode") == "clock":
                _draw_clock_face(snap, ts)
            else:
                _draw_focus_card(snap, ts)
        finally:
            AppKit.NSGraphicsContext.restoreGraphicsState()

        # 2. 最近邻 2× 锐利放大到 466×466 正向图（供浏览器控制台显示）
        up_rep = _new_bitmap_rep(SIZE)
        up_ctx = AppKit.NSGraphicsContext.graphicsContextWithBitmapImageRep_(up_rep)
        up_cg = up_ctx.CGContext()
        Quartz.CGContextSetInterpolationQuality(up_cg, Quartz.kCGInterpolationNone)
        Quartz.CGContextDrawImage(up_cg, Quartz.CGRectMake(0.0, 0.0, float(SIZE), float(SIZE)), vrep.CGImage())
        upright_jpg = _encode_jpeg(up_rep)

        # 3. 整张 466×466 成品旋转 180° 输出给 C152（保持最近邻像素刀刻边缘）
        rot_rep = _new_bitmap_rep(SIZE)
        rot_ctx = AppKit.NSGraphicsContext.graphicsContextWithBitmapImageRep_(rot_rep)
        rot_cg = rot_ctx.CGContext()
        Quartz.CGContextSetInterpolationQuality(rot_cg, Quartz.kCGInterpolationNone)
        Quartz.CGContextTranslateCTM(rot_cg, float(SIZE), float(SIZE))
        Quartz.CGContextRotateCTM(rot_cg, math.pi)
        Quartz.CGContextDrawImage(rot_cg, Quartz.CGRectMake(0.0, 0.0, float(SIZE), float(SIZE)), up_rep.CGImage())
        device_jpg = _encode_jpeg(rot_rep)

        return upright_jpg, device_jpg
