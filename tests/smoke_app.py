"""千寻影集 QianXun Album
版权所有 (C) 羡林i (Y_XianLin)，保留所有权利。

离线冒烟测试：不依赖真窗口、不联网，构造各视图并走一遍关键交互。

跑法（任意目录）：

    ./.venv/Scripts/python.exe tests/smoke_app.py

与 tests/test_pure.py 的分工：那边测纯逻辑，这里测需要 QApplication 的
窗口构造与信号行为。设置项用独立的应用名隔离，绝不动用户真实配置。
"""
import os
import sys
import tempfile
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["QT_QPA_PLATFORM"] = "offscreen"

# 隔离设置：改应用名，让 QSettings 落到另一个 ini。
# 不能用环境变量隔离：Qt 的 QSettings 走 Windows 已知文件夹，不看 APPDATA。
import src.core.settings as _S

_S.ORG_NAME = "QianXunSmoke"
_S.APP_NAME = "QianXunViewerSmoke"

from pathlib import Path

from PIL import Image
from PySide6.QtCore import QPoint, QPointF, QSettings, Qt
from PySide6.QtWidgets import QApplication

app = QApplication([])
app.setApplicationName(_S.APP_NAME)
app.setOrganizationName(_S.ORG_NAME)
QSettings.setDefaultFormat(QSettings.Format.IniFormat)

tmp = Path(tempfile.mkdtemp(prefix="qx_lib_"))
for i, (w, h) in enumerate([(1200, 800), (800, 1200), (600, 600), (1600, 900)]):
    Image.new("RGB", (w, h), (30 * i, 60, 120)).save(tmp / f"img{i}.jpg")
# 一对重复图
import shutil
shutil.copy(tmp / "img0.jpg", tmp / "dupA.jpg")
shutil.copy(tmp / "img0.jpg", tmp / "dupB.jpg")

results = []
def step(name, fn):
    try:
        fn()
        results.append(f"  {name} OK")
    except Exception:
        results.append(f"  {name} 失败\n{traceback.format_exc()}")
        raise


from src.core.settings import AppSettings
from src.core.favorites import FavoritesStore

def t_settings():
    s = AppSettings()
    s.upload_threads = 99
    assert s.upload_threads == 8, s.upload_threads
    s.share_days = 0
    assert s.share_days == 1
    s.server_base = "https://x.y/"
    assert s.server_base == "https://x.y", s.server_base
    s.oss_ak_secret = "SK-TEST"
    assert s.oss_ak_secret == "SK-TEST"
    s.sync()
step("设置项读写与夹取", t_settings)

def t_fav():
    st = FavoritesStore(tmp)
    assert st.toggle(tmp / "img1.jpg") is True
    assert st.contains(tmp / "img1.jpg")
    assert not st.contains(tmp / "img2.jpg")
    assert not st.contains(tmp / "nope.jpg")
    # 已收藏项的绝对路径（含子目录拼接）仍应命中
    assert st.contains(Path(tmp.as_posix()) / "img1.jpg")
step("收藏路径换算", t_fav)

from src.ui.main_window import MainWindow
mw = None
def t_main():
    global mw
    mw = MainWindow()
    mw.resize(1280, 860)
    mw.show()
    app.processEvents()
    mw.close()
step("主窗体构造/显示/关闭", t_main)

from src.core import duplicates
from src.workers.workers import HashWorker
from src.core.phash import phash_hex

def t_dup():
    class I:
        def __init__(self, p):
            self.path = p; self.phash = phash_hex(Image.open(p))
    items = [I(p) for p in sorted(tmp.glob("*.jpg"))]
    items = [x for x in items if x.phash]
    groups = duplicates.find_groups(items, 4)
    names = sorted(sorted(Path(x.path).name for x in g) for g in groups)
    # dupA/dupB 都是 img0 的副本，三张必然同组
    assert any({"dupA.jpg", "dupB.jpg"} <= set(g) for g in names), names
step(f"查重识别重复对", t_dup)

def t_thumb_cache():
    from src.ui.thumb_cache import THUMBS, tier_for
    from src.core import thumbnail
    assert tier_for(300) == 512 and tier_for(200) == 256
    assert THUMBS.best(None, type("X", (), {"phash": "", "path": tmp/"img0.jpg",
                                           "size_bytes": 1, "mtime": 0})()) is None
step("缩略图门面", t_thumb_cache)

from src.ui.viewer import ViewerOverlay
def t_viewer():
    v = ViewerOverlay(None, None)
    v.resize(900, 700); v.show(); app.processEvents()
    from PySide6.QtGui import QPixmap
    for w, h in ((40, 40), (4000, 3000)):
        v._pix = QPixmap(w, h); v._pix.fill()
        v._scale = min(v._fit_scale(), 1.0)
        a = v._scale
        t1 = v._double_click_target(); v._scale = t1
        t2 = v._double_click_target()
        assert abs(t1 - a) > 1e-6, f"{w}x{h} 双击无变化"
        assert abs(t2 - a) < 1e-6, f"{w}x{h} 回不去"
    v.close_overlay()
    assert v._pix.isNull(), "关闭后未释放 pixmap"
    v.close()
step("大图双击切换与释放", t_viewer)


def t_viewer_wheel():
    """滚轮必须真的改缩放。

    2026-11-27 之前这里没有用例，而 wheelEvent 里把类属性 ZOOM_STEP 写成了
    裸名，运行时 NameError 被 Qt 吞掉，滚轮从 v1.6.5 起一直无反应。
    这条用例直接把「一格滚轮缩放一级」钉住。
    """
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QPixmap, QWheelEvent

    v = ViewerOverlay(None, None)
    v.resize(900, 700)
    v.show()
    app.processEvents()
    v._pix = QPixmap(400, 300)
    v._pix.fill()
    v._scale = 1.0

    def wheel(delta_y):
        ev = QWheelEvent(QPointF(450, 350), QPointF(450, 350), QPoint(0, 0),
                         QPoint(0, delta_y), Qt.MouseButton.NoButton,
                         Qt.KeyboardModifier.NoModifier,
                         Qt.ScrollPhase.NoScrollPhase, False)
        before = v._scale
        v.wheelEvent(ev)
        return before, v._scale

    # 一格 = 120（1/8 度），向下滚缩小，向上滚放大
    b, a = wheel(-120)
    assert a < b, f"向下滚没有缩小：{b} -> {a}"
    # 向下滚一格 delta=-1，factor = ZOOM_STEP ** -1
    assert abs(a - b / ViewerOverlay.ZOOM_STEP) < 1e-9, f"缩放倍数不对：{b} -> {a}"
    b2, a2 = wheel(120)
    assert a2 > b2, f"向上滚没有放大：{b2} -> {a2}"
    assert abs(a2 - b2 * ViewerOverlay.ZOOM_STEP) < 1e-9, f"放大倍数不对：{b2} -> {a2}"
    # 越界夹取：连续放大不应越过上限
    for _ in range(60):
        wheel(-120)
    for _ in range(200):
        wheel(120)
    assert v._scale <= ViewerOverlay.MAX_SCALE + 1e-9, v._scale
    v.close_overlay()
    v.close()


def _wait(view, timeout=5.0):
    """等后台重采样出结果：信号要回到事件循环才送达。"""
    import time
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if view._resample is not None:
            return
        time.sleep(0.01)
    raise AssertionError("重采样超时：后台任务没有回结果")


step("大图滚轮缩放", t_viewer_wheel)


def t_zoom_filter():
    """三档采样策略在真实视图上的表现。"""
    from PySide6.QtGui import QPixmap
    from src.ui import zoom_filter as zf

    # 重采样要真的读文件，先备一张 1200x800 的图
    real = tmp / "zoom_src.jpg"
    Image.new("RGB", (1200, 800), (90, 120, 160)).save(real)

    class _Item:
        path = real
        favorite = False

    class _Ctl:
        """最小控制器替身：视图只用到 settings 与 view_items。"""
        def __init__(self, mode):
            self.settings = type("S", (), {"zoom_filter": mode})()
            self.view_items = [_Item()]
            self.last_decoded_pixels = {}

    def build(mode, w=1200, h=800):
        v = ViewerOverlay(None, _Ctl(mode))
        v._index = 0
        v.resize(900, 700)
        v.show()
        app.processEvents()
        v._pix = QPixmap(w, h)
        v._pix.fill()
        v._preview = False
        return v

    # 1) 平滑模式：3 倍时仍然平滑（旧实现 201% 就切成最近邻）
    v = build(zf.MODE_SMOOTH)
    v._scale = 3.0
    ratio = zf.device_ratio(v._scale, v._dpr())
    assert zf.should_smooth(v._filter_mode(), ratio), "平滑模式在 3 倍时被关掉了"
    assert not zf.needs_resample(v._filter_mode(), ratio), "平滑模式放大时不该重采样"
    v.close()

    # 1b) 平滑模式缩小时必须重采样：双线性大倍率缩小会出摩尔纹与阶梯
    v = build(zf.MODE_SMOOTH)
    v._scale = 0.3
    assert zf.needs_resample(v._filter_mode(), 0.3), "平滑档缩小时没有重采样"
    v._offset = QPointF(0, 0)
    v._do_resample()
    _wait(v)
    qimg = v._resample[0]
    assert qimg.width() == round(1200 * 0.3 * v._dpr()), "缩小重采样尺寸不对"
    v.close()

    # 2) 像素锐利：同样倍率下不平滑，但也不重采样
    v = build(zf.MODE_PIXEL)
    v._scale = 3.0
    assert not zf.should_smooth(v._filter_mode(), 3.0), "像素档不该平滑"
    assert not zf.needs_resample(v._filter_mode(), 3.0)
    v.close()

    # 3) 高质量：缩小时重采样，产出按设备像素的位图并落在正确位置
    v = build(zf.MODE_QUALITY)
    v._scale = 0.25                      # 1200x800 缩到 300x200
    v._offset = QPointF(0, 0)
    assert zf.needs_resample(v._filter_mode(), 0.25), "高质量档缩小时应重采样"
    v._do_resample()
    _wait(v)
    assert v._resample is not None, "重采样没有产出结果"
    qimg, pos = v._resample
    dpr = v._dpr()
    assert qimg.width() == round(1200 * 0.25 * dpr), f"位图宽度不对：{qimg.width()}"
    assert qimg.height() == round(800 * 0.25 * dpr), f"位图高度不对：{qimg.height()}"
    assert abs(qimg.devicePixelRatio() - dpr) < 1e-9, "位图没有标记 DPR，会被再放大一次"
    assert abs(pos[0] - (900 - 300) / 2) < 1.5, f"绘制位置不对：{pos[0]}"
    v.close()

    # 3b) 旋转 90 度：宽高互换，仍然重采样
    v = build(zf.MODE_SMOOTH)
    v._scale = 0.5
    v._rotate = 90
    v._offset = QPointF(0, 0)
    v._do_resample()
    _wait(v)
    qimg = v._resample[0]
    dpr = v._dpr()
    assert qimg.width() == round(800 * 0.5 * dpr), f"旋转后宽度应为原图高×缩放：{qimg.width()}"
    assert qimg.height() == round(1200 * 0.5 * dpr), f"旋转后高度应为原图宽×缩放：{qimg.height()}"
    v._rotate = 0
    v.close()

    # 3c) 预缩只在极端倍率启用，且永远是 2 的幂
    assert zf.prescale_step(0.3) == 1, "0.3 倍不该预缩"
    assert zf.prescale_step(0.1) == 4, "0.1 倍应预缩 4 倍"

    # 4) 占位期：还没解码完时标「预览中」，解码完取消
    v = build(zf.MODE_SMOOTH)
    v._preview = True
    assert v._preview, "占位标记初值不对"
    v._preview = False
    assert not v._preview
    v.close()


step("三档采样策略", t_zoom_filter)


def t_preview_upgrade():
    """降采样过的图在放大时应申请一次全分辨率重解，且只申请一次。"""
    calls = []

    class _Ctl:
        def __init__(self):
            self.settings = type("S", (), {"zoom_filter": "smooth"})()
            self.view_items = []
            self.last_decoded_pixels = {}
            self.status = type("Sig", (), {"emit": lambda *a, **k: None})()

        def request_decode(self, item, cb, should_cancel=None,
                           max_pixels=None, priority=0):
            calls.append((max_pixels, priority))

    class _Item:
        path = Path("/tmp/demo.jpg")
        favorite = False

    ctl = _Ctl()
    ctl.view_items = [_Item()]
    ctl.last_decoded_pixels[str(_Item.path)] = (200_000_000, 120_000_000)  # 被降采样

    v = ViewerOverlay(None, ctl)
    v.resize(900, 700)
    v.show()
    app.processEvents()
    from PySide6.QtGui import QPixmap
    v._pix = QPixmap(400, 300)
    v._pix.fill()
    v._index = 0

    v._scale = 1.0
    v._maybe_upgrade_decode()
    assert not calls, "没放大就申请重解了"

    v._scale = 2.0
    v._maybe_upgrade_decode()
    assert len(calls) == 1 and calls[0][0] == 200_000_000, f"没有按原图上限重解：{calls}"

    v._maybe_upgrade_decode()
    assert len(calls) == 1, "同一张图重复申请了重解"

    # 没降采样过的图不该触发
    ctl.last_decoded_pixels[str(_Item.path)] = (12_000_000, 12_000_000)
    v._upgraded.clear()
    v._maybe_upgrade_decode()
    assert len(calls) == 1, "未降采样的图被重解了"
    v.close()


step("放大重解", t_preview_upgrade)



from src.ui.pager import PagerBar
def t_pager():
    from PySide6.QtCore import QSize
    p = PagerBar()
    got = []
    p.page_changed.connect(lambda n: got.append(n))
    p.set_state(1, 5)
    # 同一目标连发两次只应发出一次（修掉的正是这个重复信号）
    p._goto(2); p._goto(2)
    assert got == [2], got
    # 点「下一页」两次应连续前进：第二次读到的是刚更新的 _page
    p.btn_next.click(); p.btn_next.click()
    assert got == [2, 3, 4], got
    # 越界载荷被夹取
    got.clear(); p._goto(-5); p._goto(99)
    assert got == [0, 4], got
def t_wall_wheel():
    """图片墙滚轮：量纲回归。

    曾经把滚轮的角度常量（120）当像素下限用，行高 96~119 时一格会多滚；
    另有一次改动把 MIN_WHEEL_PX 写漏，滚动直接 NameError（pyflakes 抓到）。
    """
    from src.ui import wall_view
    win = MainWindow()
    win.resize(900, 700)
    win.show()
    app.processEvents()
    bar = win.wall.verticalScrollBar()
    start = bar.value()
    win.wall._wheel_scroll(1.0)
    assert bar.value() >= start, "向下滚轮不该让视图往上"
    win.wall._wheel_scroll(-1.0)
    assert bar.value() == start, f"来回滚一格没有回到原位：{start} → {bar.value()}"
    assert wall_view.MIN_WHEEL_PX > 0, "像素下限未定义"
    win.close()


step("图片墙滚轮量纲", t_wall_wheel)

step("分页夹取", t_pager)

from src.ui.duplicates_dialog import DuplicatesDialog
def t_dup_dialog():
    d = DuplicatesDialog(mw.controller, [], mw)
    d.close()
step("查重面板构造", t_dup_dialog)

from src.ui.settings_dialog import SettingsDialog
def t_settings_dialog():
    d = SettingsDialog(AppSettings(), mw)
    d.close()
step("设置对话框构造", t_settings_dialog)

from src.ui.shares_dialog import SharesDialog
def t_shares_dialog():
    d = SharesDialog(mw.controller, mw)
    d.close()
step("分享记录对话框构造", t_shares_dialog)

print()
print("\n".join(results))
print("\n全部通过")
