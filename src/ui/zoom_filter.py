# 千寻影集 QianXun Album
# 版权所有 (C) 羡林i (Y_XianLin)，保留所有权利。

"""大图缩放的采样策略。

三件事在这里定，视图层只负责按结果画：

1. 取哪种插值。此前是一行 `SmoothPixmapTransform, self._scale < 2.0`：
   放大超过 200% 立刻切成最近邻，一个源像素铺成几乘几的色块，
   看起来就是「满屏颗粒」。现在按「一个源像素占几个设备像素」判断，
   而且三档模式可选。
2. 要不要走视口重采样。缩小时 Qt 的双线性明显不如 LANCZOS 锐利，
   「高质量」模式下对可见区域做一次重采样，按设备像素出图。
3. 可见区域对应原图的哪一块、目标位图多大。这段算术容易写错，
   单独拎出来可以用数值用例钉住。

全部为纯函数，不依赖 QWidget，可以直接跑单元测试。
"""
from __future__ import annotations

MODE_SMOOTH = "smooth"
MODE_PIXEL = "pixel"
MODE_QUALITY = "quality"

MODES = (MODE_SMOOTH, MODE_PIXEL, MODE_QUALITY)

MODE_LABELS = {
    MODE_SMOOTH: "平滑",
    MODE_PIXEL: "像素锐利",
    MODE_QUALITY: "高质量重采样",
}

MODE_HINTS = {
    MODE_SMOOTH: "默认。任何倍率都做平滑插值，放大后不会出现硬边色块。",
    MODE_PIXEL: "不做插值，一个源像素画成一个方块，适合核对细节与像素级瑕疵。",
    MODE_QUALITY: "对可见区域用 LANCZOS 重采样后按屏幕像素输出，最锐利，缩放时会多占一点 CPU。",
}

#: 一个源像素最多铺到几个设备像素仍按「平滑」处理。
#: 超过这个倍率还做双线性，画面会糊成一片，但也不会出现硬边色块，
#: 所以真正的分界线放在「要不要重新采样」，而不是「要不要平滑」。
SMOOTH_MAX_RATIO = 4.0

#: 目标位图像的像素上限。超过就放弃重采样，退回直接绘制：
#: 一张 4K 屏全屏的 RGB 位图已约 25MB，再往上没有收益只有卡顿。
RESAMPLE_MAX_PIXELS = 24_000_000

#: 与 1:1 的偏差小于这个比例视为恰好原尺寸，不必重采样（原样就是最清晰的）。
RESAMPLE_DEADBAND = 0.01


def normalize_mode(value) -> str:
    """把设置里的任意字符串收敛到合法模式。"""
    text = (value or "").strip().lower()
    return text if text in MODES else MODE_SMOOTH


def device_ratio(scale: float, dpr: float) -> float:
    """一个源像素占几个设备像素。

    dpr 必须算进来：系统缩放 150% 时，逻辑上 1:1 的绘制其实把
    一个源像素铺到了 1.5 个物理像素上，不折算就会低估放大倍率。
    """
    s = float(scale or 0.0)
    d = float(dpr or 1.0)
    return s * max(d, 0.1)


def should_smooth(mode: str, ratio: float) -> bool:
    """绘制时是否开启平滑插值。

    「像素锐利」恒关；其余两档恒开。放大倍率不再直接决定这个开关，
    因为「关掉平滑」正是颗粒感的来源，而重采样档会在放大时另外出图。
    """
    if mode == MODE_PIXEL:
        return False
    return ratio != 1.0


def needs_resample(mode: str, ratio: float) -> bool:
    """是否该为可见区域重新采样一张按设备像素的位图。"""
    if mode != MODE_QUALITY:
        return False
    return abs(ratio - 1.0) > RESAMPLE_DEADBAND


def visible_source_box(src_w: int, src_h: int, view_w: float, view_h: float,
                       scale: float, offset_x: float, offset_y: float) -> tuple[float, float, float, float]:
    """可见区域在原图上的矩形 (x, y, w, h)。

    绘制变换是「居中 + 平移 + 缩放」，控件逻辑尺寸除以 scale 就是原图上
    覆盖的尺寸；中心对齐后减去平移量即得左上角。结果不裁剪，
    越界由调用方按图片尺寸求交。
    """
    s = float(scale) or 1.0
    w = float(view_w) / s
    h = float(view_h) / s
    x = src_w / 2.0 - (view_w / 2.0 + offset_x) / s
    y = src_h / 2.0 - (view_h / 2.0 + offset_y) / s
    return x, y, w, h


def intersect(box, src_w: int, src_h: int):
    """把可见区域裁到图片内。完全不相交返回 None。"""
    x, y, w, h = box
    x0 = max(0.0, x)
    y0 = max(0.0, y)
    x1 = min(float(src_w), x + w)
    y1 = min(float(src_h), y + h)
    if x1 - x0 < 1.0 or y1 - y0 < 1.0:
        return None
    return x0, y0, x1 - x0, y1 - y0


def resample_plan(src_w: int, src_h: int, view_w: float, view_h: float,
                  scale: float, offset_x: float, offset_y: float, dpr: float):
    """重采样的完整计划：采样区域 + 目标像素尺寸 + 绘制位置。

    返回 dict 或 None（不需要 / 不值得重采样时）：

        src   原图上的裁剪矩形 (x, y, w, h)，整数像素
        size  目标位图尺寸 (w, h)，设备像素
        pos   在控件里绘制时的逻辑坐标 (x, y)

    尺寸为 0 或超过上限都返回 None，由调用方退回直接绘制。
    """
    box = intersect(visible_source_box(src_w, src_h, view_w, view_h,
                                       scale, offset_x, offset_y),
                    src_w, src_h)
    if box is None:
        return None
    x0, y0, bw, bh = box
    ratio = device_ratio(scale, dpr)
    tw = int(round(bw * ratio))
    th = int(round(bh * ratio))
    if tw < 1 or th < 1 or tw * th > RESAMPLE_MAX_PIXELS:
        return None

    # 采样区在控件里的位置：中心 + 平移 + (相对图片中心的偏移) × scale
    px = view_w / 2.0 + offset_x + (x0 - src_w / 2.0) * scale
    py = view_h / 2.0 + offset_y + (y0 - src_h / 2.0) * scale
    return {
        "src": (int(x0), int(y0), max(1, int(round(bw))), max(1, int(round(bh)))),
        "size": (tw, th),
        "pos": (px, py),
    }
