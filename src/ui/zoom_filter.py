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
    """是否该为可见区域重新采样一张按设备像素的位图。

    缩小一律要重采样：Qt 的双线性在大倍率缩小时采样不足，细密纹理会被
    抽成粗黑带、斜线出现阶梯，这就是「锯齿感」的主要来源。放大则只有
    高质量档重采样，平滑档的双线性已经够用，还省一次计算。
    """
    if mode == MODE_PIXEL:
        return False
    if abs(ratio - 1.0) <= RESAMPLE_DEADBAND:
        return False
    if ratio < 1.0:
        return True                  # 缩小：任何档位都走重采样
    return mode == MODE_QUALITY      # 放大：只有高质量档重采样


#: 缩小倍率低于这个值时先做一次 BOX 预缩。
#: LANCZOS 直接从 1/10 缩到目标，核尺寸有限，抗锯齿不如先平均一次；
#: BOX 是纯平均，速度快，两段缩小的质量与一次性 LANCZOS 相当或更好。
PRESCALE_BELOW = 0.25


def prescale_step(ratio: float) -> int:
    """预缩倍数：返回 1 表示不预缩，2 表示先缩一半，4 表示先缩到四分之一。

    只取 2 的幂，PIL 的 BOX 在这些比例上正好整数平均，没有相位误差。
    """
    if ratio <= 0 or ratio >= PRESCALE_BELOW:
        return 1
    step = 1
    while step * 2 <= (1.0 / max(ratio, 1e-6)) / 2 and step < 8:
        step *= 2
    return step


def display_size(src_w: int, src_h: int, rotate: int) -> tuple[int, int]:
    """旋转后在屏幕上占的尺寸。90/270 度交换宽高。"""
    if int(rotate or 0) % 180 == 90:
        return src_h, src_w
    return src_w, src_h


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


def rotated_to_image_rect(box, src_w: int, src_h: int, rotate: int):
    """显示坐标系（旋转后）的矩形 → 原图坐标系的矩形。

    绘制链是 translate → scale → rotate，原图上的点 p 落到屏幕上是
    center + offset + s·R(θ)·(p - c)。反解时先把显示坐标减去显示中心，
    再按 R(-θ) 旋转，最后加回原图中心。θ 是 90 的整数倍时四角映射后
    仍是轴对齐矩形，取最小最大值即可。
    """
    theta = int(rotate or 0) % 360
    dw, dh = display_size(src_w, src_h, theta)
    x, y, w, h = box
    pts = []
    for rx, ry in ((x, y), (x + w, y), (x, y + h), (x + w, y + h)):
        dx, dy = rx - dw / 2.0, ry - dh / 2.0
        if theta == 90:
            ux, uy = dy, -dx
        elif theta == 180:
            ux, uy = -dx, -dy
        elif theta == 270:
            ux, uy = -dy, dx
        else:
            ux, uy = dx, dy
        pts.append((ux + src_w / 2.0, uy + src_h / 2.0))
    xs = [pt[0] for pt in pts]
    ys = [pt[1] for pt in pts]
    return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)


def image_to_rotated_rect(box, src_w: int, src_h: int, rotate: int):
    """原图坐标系的矩形 → 显示坐标系（旋转后）的矩形，上式的反向。

    裁剪取整之后要用它把「整数像素裁剪框」换回显示坐标：位置和尺寸
    都从同一个裁剪框推出来，两者才不会互相错开。
    """
    theta = int(rotate or 0) % 360
    dw, dh = display_size(src_w, src_h, theta)
    x, y, w, h = box
    pts = []
    for ix, iy in ((x, y), (x + w, y), (x, y + h), (x + w, y + h)):
        ux, uy = ix - src_w / 2.0, iy - src_h / 2.0
        if theta == 90:
            dx, dy = -uy, ux
        elif theta == 180:
            dx, dy = -ux, -uy
        elif theta == 270:
            dx, dy = uy, -ux
        else:
            dx, dy = ux, uy
        pts.append((dx + dw / 2.0, dy + dh / 2.0))
    xs = [pt[0] for pt in pts]
    ys = [pt[1] for pt in pts]
    return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)


def resample_plan(src_w: int, src_h: int, view_w: float, view_h: float,
                  scale: float, offset_x: float, offset_y: float, dpr: float,
                  rotate: int = 0):
    """重采样的完整计划：采样区域 + 目标像素尺寸 + 绘制位置。

    返回 dict 或 None（不需要 / 不值得重采样时）：

        src    原图上的裁剪矩形 (x, y, w, h)，整数像素
        size   目标位图尺寸 (w, h)，设备像素，已按旋转后的方向
        pos    在控件里绘制时的逻辑坐标 (x, y)
        rotate 本次旋转角，调用方要把位图转成同一方向

    顺序不能颠倒：裁剪先在显示坐标系里做完、换回原图坐标并取整，
    再由这个整数框反推位置与尺寸。混用取整前后的浮点值会让两者错开，
    实测偏差 2 像素。
    """
    theta = int(rotate or 0) % 360
    dw, dh = display_size(src_w, src_h, theta)

    bx, by, bw, bh = visible_source_box(dw, dh, view_w, view_h,
                                        scale, offset_x, offset_y)
    cx0 = max(0.0, bx)
    cy0 = max(0.0, by)
    cx1 = min(float(dw), bx + bw)
    cy1 = min(float(dh), by + bh)
    if cx1 - cx0 < 1.0 or cy1 - cy0 < 1.0:
        return None

    ix, iy, iw, ih = rotated_to_image_rect((cx0, cy0, cx1 - cx0, cy1 - cy0),
                                           src_w, src_h, theta)
    ix0 = max(0, min(src_w - 1, int(round(ix))))
    iy0 = max(0, min(src_h - 1, int(round(iy))))
    ix1 = min(src_w, ix0 + max(1, int(round(iw))))
    iy1 = min(src_h, iy0 + max(1, int(round(ih))))
    if ix1 - ix0 < 1 or iy1 - iy0 < 1:
        return None

    dx0, dy0, dwid, dhei = image_to_rotated_rect(
        (ix0, iy0, ix1 - ix0, iy1 - iy0), src_w, src_h, theta)
    ratio = device_ratio(scale, dpr)
    tw = int(round(dwid * ratio))
    th = int(round(dhei * ratio))
    if tw < 1 or th < 1 or tw * th > RESAMPLE_MAX_PIXELS:
        return None

    px = view_w / 2.0 + offset_x + (dx0 - dw / 2.0) * scale
    py = view_h / 2.0 + offset_y + (dy0 - dh / 2.0) * scale
    # 位图已经是设备像素级的成品，位置要对齐到设备像素网格：绘制时不开平滑，
    # Qt 会把非整数坐标取整，实测整幅画面会偏 1~1.5 像素。
    if dpr and dpr > 0:
        px = round(px * dpr) / dpr
        py = round(py * dpr) / dpr
    return {
        "src": (ix0, iy0, ix1 - ix0, iy1 - iy0),
        "size": (tw, th),
        "pos": (px, py),
        "rotate": theta,
    }
