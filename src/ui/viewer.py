# 千寻影集 QianXun Album
# 版权所有 (C) 羡林i (Y_XianLin)，保留所有权利。

"""大图浏览器：全屏覆盖层。滚轮缩放(1%~800%) / 拖拽平移 / ←→ 切换 / Esc 返回 / F 收藏。

先显示 512 档缓存图，DecodeWorker 后台解码原图完成后无缝替换。
占位期间放大，画面是 512 档撑出来的，界面会标「预览中」，
同时把原图解码提到队首，避免用户误以为原图就这么糊。

缩放采样按 zoom_filter 的三档策略：平滑 / 像素锐利 / 高质量重采样。
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QPointF, QRect, Qt, QThreadPool, QTimer
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QPushButton, QWidget

from ..utils import memory
from .input import wheel_steps
from . import theme
from . import zoom_filter


class ViewerOverlay(QWidget):
    ZOOM_STEP = 1.15      # 一格滚轮的缩放倍数
    MIN_SCALE, MAX_SCALE = 0.01, 8.0

    def __init__(self, parent, controller):
        super().__init__(parent)
        self.controller = controller
        self._pix = QPixmap()
        self._scale = 1.0
        self._offset = QPointF(0, 0)
        self._index = -1
        self._drag_pos = None
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self._user_zoomed = False
        self._rotate = 0
        # 当前显示的是不是占位缩略图。放大时据此决定要不要标「预览中」、
        # 要不要把原图解码提前。
        self._preview = True
        # 高质量模式的重采样结果：(策略键, QImage, 绘制位置)
        self._resample = None
        self._resample_key = None
        # 防抖：缩放/拖动过程中先画快路径，停手后再重采样，避免每帧都算
        self._resample_timer = QTimer(self)
        self._resample_timer.setSingleShot(True)
        self._resample_timer.setInterval(90)
        self._resample_timer.timeout.connect(self._do_resample)
        # 已经为哪张图申请过「提高解码上限」，避免反复重解
        self._upgraded: set[str] = set()
        # 重采样固定在后台跑：单任务串行，新的请求覆盖旧的
        self._resample_pool = QThreadPool(self)
        self._resample_pool.setMaxThreadCount(1)
        self._resample_jobs: dict[str, tuple] = {}   # token -> (key, 绘制位置)
        self._resample_pending: str | None = None
        # 必须在算完之前持有 worker 的强引用：QRunnable 被回收会连带
        # 信号对象消失，表现为「回调永远不来」
        self._resample_workers: set = set()
        # 可见的操作按钮：上一张 / 下一张 / 旋转 / 退出
        self._btn_prev = QPushButton("‹", self)
        self._btn_next = QPushButton("›", self)
        self._btn_rotate = QPushButton("⟳", self)
        self._btn_close = QPushButton("✕", self)
        self._btn_prev.setToolTip("上一张 (←)")
        self._btn_next.setToolTip("下一张 (→)")
        self._btn_rotate.setToolTip("旋转 90° (R)")
        self._btn_close.setToolTip("退出 (Esc)")
        for b in (self._btn_prev, self._btn_next, self._btn_rotate, self._btn_close):
            b.setFixedSize(40, 40)
            # 关键：按钮不能抢焦点。否则点过一次「⟳」后焦点停在按钮上，
            # ViewerOverlay.keyPressEvent 不再收到按键，←/→/R/Esc 全部失效
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._btn_prev.clicked.connect(lambda: self.show_index(self._index - 1))
        self._btn_next.clicked.connect(lambda: self.show_index(self._index + 1))
        self._btn_rotate.clicked.connect(self.rotate90)
        self._btn_close.clicked.connect(self.hide)
        self.hide()

    # ---------------- 生命周期 ----------------
    def open_at(self, index: int) -> None:
        self.setGeometry(self.parentWidget().rect())
        self._place_buttons()
        self.show()
        self.raise_()
        self.setFocus()
        self.show_index(index)

    def _place_buttons(self) -> None:
        w = self.width()
        self._btn_close.move(w - 52, 12)
        self._btn_rotate.move(w - 96, 12)
        self._btn_next.move(w - 140, 12)
        self._btn_prev.move(w - 184, 12)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._place_buttons()

    def show_index(self, index: int) -> None:
        items = self.controller.view_items
        if not items:
            return
        self._index = max(0, min(index, len(items) - 1))
        item = items[self._index]
        self._pix = self.controller.fast_pixmap(item)   # 先 512 档缓存
        # 缓存可能缺档；拿到空位图也算占位状态，等解码结果替换
        self._preview = True
        self._resample = None
        self._resample_key = None
        self._resample_timer.stop()
        self._user_zoomed = False
        self._rotate = 0
        # 适应窗口但不放大超过 100%，避免小缓存图导致原图被拉得过大
        self._scale = min(self._fit_scale(), 1.0)
        self._offset = QPointF(0, 0)
        # 只解码仍在使用的那张：翻页/关闭后，排在队里的旧请求在下载与
        # 解码前各判一次，直接退出，不再白算一张全分辨率图
        self.controller.request_decode(
            item, self._on_decoded,
            should_cancel=lambda: (not self.isVisible()) or self._current_path() != str(item.path),
            priority=5)
        for d in (-1, 1):                                # 预加载前后各 1 张
            ni = self._index + d
            if 0 <= ni < len(items):
                self.controller.request_decode(items[ni], None)
        self.update()

    def _fit_scale(self) -> float:
        """适应窗口的缩放比；控件尚未布局（宽/高为 0）时返回 1.0。

        返回 0 会让 _scale=0，随后 wheelEvent 里的
        (mouse - center - offset) / _scale 直接除零；即使被 isNull 侥幸挡住，
        画面也会停在不可缩放的 0 倍状态。"""
        if self._pix.isNull():
            return 1.0
        r = self.rect()
        if r.width() <= 0 or r.height() <= 0:
            return 1.0
        pw, ph = self._pix.width(), self._pix.height()
        if self._rotate % 180 == 90:
            pw, ph = ph, pw
        if pw <= 0 or ph <= 0:
            return 1.0
        return min(r.width() / pw, r.height() / ph) * 0.95

    def rotate90(self) -> None:
        self._rotate = (self._rotate + 90) % 360
        if not self._user_zoomed:
            self._scale = min(self._fit_scale(), 1.0)
            self._offset = QPointF(0, 0)
        self.update()

    def _current_path(self) -> str:
        """当前应显示的那张图的路径；索引越界或没图时返回空串。"""
        try:
            items = self.controller.view_items
            if 0 <= self._index < len(items):
                return str(items[self._index].path)
        except Exception:
            pass
        return ""

    def _on_decoded(self, path_str, qimg) -> None:
        # 已经关闭：迟到的解码结果直接丢弃，否则刚释放的位图又被装回来
        if not self.isVisible():
            return
        # 重扫/换库后 view_items 会被替换或变短，索引可能越界；
        # 必须先校验，否则回调里直接取值会抛 IndexError
        items = self.controller.view_items
        if not (0 <= self._index < len(items)):
            return
        cur = items[self._index]
        if str(cur.path) == path_str:
            self._pix = QPixmap.fromImage(qimg)
            self._preview = False
            # 换图后旧的采样结果作废，否则画的是上一张的内容
            self._resample = None
            self._resample_key = None
            if not self._user_zoomed:
                # 原图到达后按原图重新适应（仍不超 100%）
                self._scale = min(self._fit_scale(), 1.0)
                self._offset = QPointF(0, 0)
            self.update()

    def _maybe_upgrade_decode(self) -> None:
        """放大后若原图曾被降采样，按真实分辨率重解一次。

        只对「用户真的在放大看」的那一张做，且先过内存判据。
        超上限的大图（全景、扫描件）原本只能看到降采样结果，
        这里把细节补回来；内存不够就保持降采样，不冒险。
        """
        ctl = self.controller
        if ctl is None or self._pix.isNull():
            return
        path = self._current_path()
        if not path or path in self._upgraded:
            return
        src, out = ctl.last_decoded_pixels.get(path, (0, 0))
        if not src or not out or src <= out:
            return                      # 没降采样过，或还没解出来
        if zoom_filter.device_ratio(self._scale, self._dpr()) < 1.05:
            return                      # 还没放大，全分辨率没有收益
        if not memory.decode_fits(src):
            return                      # 内存不够，留在降采样版本
        self._upgraded.add(path)
        items = ctl.view_items
        if not (0 <= self._index < len(items)):
            return
        ctl.request_decode(
            items[self._index], self._on_decoded,
            should_cancel=lambda: (not self.isVisible()) or self._current_path() != path,
            max_pixels=src, priority=10)

    # ---------------- 绘制 ----------------
    def _filter_mode(self) -> str:
        """当前采样模式。控制器可能为空（离屏构造/用例），退回默认值。"""
        ctl = self.controller
        settings = getattr(ctl, "settings", None) if ctl is not None else None
        if settings is None:
            return zoom_filter.MODE_SMOOTH
        return zoom_filter.normalize_mode(getattr(settings, "zoom_filter", None))

    def _dpr(self) -> float:
        dpr = self.devicePixelRatioF() if hasattr(self, "devicePixelRatioF") else 1.0
        return dpr if dpr and dpr > 0 else 1.0

    def _resample_plan_now(self):
        """按当前状态算重采样方案；不满足条件返回 None。"""
        if self._pix.isNull():
            return None
        mode = self._filter_mode()
        ratio = zoom_filter.device_ratio(self._scale, self._dpr())
        if not zoom_filter.needs_resample(mode, ratio):
            return None
        rotate = int(self._rotate or 0) % 360
        plan = zoom_filter.resample_plan(
            self._pix.width(), self._pix.height(), self.width(), self.height(),
            self._scale, self._offset.x(), self._offset.y(), self._dpr(),
            rotate=rotate)
        if plan is None:
            return None
        key = (self._current_path(), round(self._scale, 4),
               round(self._offset.x(), 1), round(self._offset.y(), 1),
               self.width(), self.height(), plan["src"], plan["size"],
               plan.get("rotate", 0))
        return key, plan

    def _schedule_resample(self) -> None:
        """安排一次重采样。已经在算同一套参数时不重复排。"""
        current = self._resample_plan_now()
        if current is None:
            return
        key, _plan = current
        if key == self._resample_key:
            return                     # 已有同参数结果，画的时候直接用
        if not self._resample_timer.isActive():
            self._resample_timer.start()

    def _do_resample(self) -> None:
        """把重采样排进后台线程。

        只处理可见区域，代价与窗口大小成正比，与原图多大无关。
        实测 4000x3000 缩到 1600x900 约 190ms，因此不能放在绘制里同步做。
        """
        current = self._resample_plan_now()
        if current is None:
            return
        key, plan = current
        if key == self._resample_key:
            return                        # 已有同参数结果
        token = str(hash(key))
        if token == self._resample_pending:
            return                        # 同一份已经在算
        from ..workers.workers import ResampleWorker
        ratio = zoom_filter.device_ratio(self._scale, self._dpr())
        worker = ResampleWorker(self._current_path(), plan["src"], plan["size"],
                                token, self._dpr(),
                                prescale=zoom_filter.prescale_step(ratio),
                                rotate=plan.get("rotate", 0))
        self._resample_jobs[token] = (key, plan["pos"])
        self._resample_pending = token
        self._resample_workers.add(worker)
        worker.signals.done.connect(self._on_resampled)
        worker.signals.failed.connect(self._on_resample_failed)
        self._resample_pool.start(worker)

    def _on_resampled(self, token: str, qimg) -> None:
        job = self._resample_jobs.pop(token, None)
        self._resample_workers = {w for w in self._resample_workers
                                  if getattr(w, "token", None) != token}
        if token == self._resample_pending:
            self._resample_pending = None
        if job is None or not self.isVisible():
            return                        # 已关闭或早已过期
        key, pos = job
        current = self._resample_plan_now()
        if current is None or current[0] != key:
            return                        # 用户已经缩放/拖到别处，丢弃
        self._resample = (qimg, pos)
        self._resample_key = key
        self.update()

    def _on_resample_failed(self, token: str) -> None:
        self._resample_jobs.pop(token, None)
        self._resample_workers = {w for w in self._resample_workers
                                  if getattr(w, "token", None) != token}
        if token == self._resample_pending:
            self._resample_pending = None

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        # p.end() 放在 finally：绘制途中任何异常（例如条目缺字段）都会让
        # QPainter 悬空，Qt 随后报「active painter」，整个控件持续画不出来。
        try:
            self._paint(p)
        finally:
            p.end()

    def _paint(self, p) -> None:
        p.fillRect(self.rect(), QColor(theme.BG_VIEWER))
        mode = self._filter_mode()
        ratio = zoom_filter.device_ratio(self._scale, self._dpr())
        if not self._pix.isNull():
            drawn_resampled = False
            if self._resample is not None:
                # 重采样结果与当前参数匹配才用，否则画快路径（避免错位）
                current = self._resample_plan_now()
                if current is not None and current[0] == self._resample_key:
                    qimg, pos = self._resample
                    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
                    p.drawImage(QPointF(pos[0], pos[1]), qimg)
                    drawn_resampled = True
            if not drawn_resampled:
                p.translate(QPointF(self.rect().center()) + self._offset)
                p.scale(self._scale, self._scale)
                if self._rotate:
                    p.rotate(self._rotate)
                # 是否平滑由模式与「一个源像素占几个设备像素」共同决定，
                # 不再一刀切在 200%：那正是放大后出现硬边色块的来源
                p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform,
                                zoom_filter.should_smooth(mode, ratio))
                p.drawPixmap(QPoint(-self._pix.width() // 2, -self._pix.height() // 2), self._pix)
                p.resetTransform()
                if zoom_filter.needs_resample(mode, ratio):
                    self._schedule_resample()
        try:
            items = self.controller.view_items
        except Exception:
            items = []
        if 0 <= self._index < len(items):
            item = items[self._index]
            star = "  ★" if getattr(item, "favorite", False) else ""
            # 占位期放大时明确写出来：此时画面来自 512 档缓存，
            # 颗粒感是缩略图撑出来的，与文件本身无关
            preview = "    预览中" if self._preview and ratio > 1.05 else ""
            name = getattr(getattr(item, "path", None), "name", "")
            text = (f"{name}{star}    "
                    f"{self._index + 1}/{len(items)}    "
                    f"缩放 {self._scale * 100:.0f}%{preview}")
            # 先在文字下方铺一条半透明黑底：浅色/白色图片上纯白字几乎看不清
            fm = p.fontMetrics()
            tw = fm.horizontalAdvance(text)
            p.fillRect(QRect(0, 0, min(self.width(), tw + 24), 34),
                       QColor(theme.HUD_BG))
            p.setPen(QColor(theme.FG_PRIMARY))
            p.drawText(12, 24, text)

    # ---------------- 交互 ----------------
    def wheelEvent(self, e) -> None:
        if self._pix.isNull() or not self._scale:
            self._scale = self._fit_scale() or 1.0
        # 统一量纲：wheel_steps 返回格数，鼠标与触控板走同一套换算。
        # 此前这里直接拿 pixelDelta 与 angleDelta 混用且不折算，
        # 同一块触控板在图片墙与大图页的手感差 3 倍。
        delta = wheel_steps(e)
        if not delta:
            return
        # 统一量纲：一格滚轮 = 一级缩放，与图片墙用同一套换算
        #
        # ZOOM_STEP 是类属性，必须走 self 取。2026-11-27 修复：
        # 这里原先裸写 ZOOM_STEP，运行时抛 NameError，而 Qt 会吞掉
        # Python 重写方法里抛出的异常（只往 stderr 打一段 traceback），
        # 于是滚轮**完全没有反应**，且打包版没有控制台，连那段 traceback
        # 都看不到。从 v1.6.5 起一直是坏的，六个版本没人发现。
        factor = self.ZOOM_STEP ** delta
        new_scale = max(self.MIN_SCALE, min(self.MAX_SCALE, self._scale * factor))
        if new_scale == self._scale:
            return
        center = QPointF(self.rect().center())
        mouse = QPointF(e.position())
        world = (mouse - center - self._offset) / self._scale   # 锚定鼠标位置
        self._offset = mouse - center - world * new_scale
        self._scale = new_scale
        self._user_zoomed = True
        self._maybe_upgrade_decode()     # 放大到需要细节时，补一次全分辨率解码
        self.update()

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = e.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, e) -> None:
        if self._drag_pos is not None:
            self._offset += e.position() - self._drag_pos
            self._drag_pos = e.position()
            self.update()

    def mouseReleaseEvent(self, e) -> None:
        self._drag_pos = None
        self.setCursor(Qt.CursorShape.ArrowCursor)

    def _double_click_target(self) -> float:
        """双击后应处的缩放，只在两个稳定状态之间切换。

        A「适应窗口」：min(fit, 1.0)，大图缩进窗口，小图保持 100%
        B「看清细节」：大图到 100%；小图铺到窗口大小（上限 MAX_SCALE）

        早先的实现把 B 也写成 min(fit, 1.0)，对小图 B 与 A 恒等，
        双击后画面一点不动。40×40 的图在 1000px 窗口里 fit 约 25，
        A 与 B 都算成 1.0，这就是「小图双击失灵」的全部原因。
        """
        if self.width() <= 0 or self.height() <= 0:
            return self._scale        # 控件尚未布局，无从计算
        fit = self._fit_scale()
        a = min(fit, 1.0)
        b = 1.0 if fit < 1.0 else min(fit, self.MAX_SCALE)
        if abs(b - a) <= 1e-6:
            # fit 恰好 1.0 时两态重合，给一个明确的放大档而不是空操作
            b = min(a * 2.0, self.MAX_SCALE)
        return b if abs(self._scale - a) <= abs(self._scale - b) else a

    def mouseDoubleClickEvent(self, e) -> None:
        # 双击在「适应窗口」与「看清细节」之间切换
        if self._pix.isNull():
            return
        target = self._double_click_target()
        if abs(target - self._scale) <= 1e-6:
            return                      # 已经是目标状态，不产生无意义的重绘
        self._scale = max(self.MIN_SCALE, min(self.MAX_SCALE, target))
        self._offset = QPointF(0, 0)
        self._user_zoomed = True
        self._maybe_upgrade_decode()
        self.update()

    def close_overlay(self) -> None:
        """关闭并释放整幅原图。

        原实现只 hide()，全分辨率 QPixmap 一直挂在对象上：
        看过一张 6000×4000 的图后关闭，进程常驻多占约 96MB，
        长时间浏览内存曲线呈阶梯上升。
        """
        self.hide()
        self._pix = QPixmap()

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        # 无论从哪条路径隐藏（Esc、点击外部、父窗口关闭），都释放位图。
        # 重采样结果也要一起放：高质量档下它最大 2400 万像素（约 96MB），
        # 只清 _pix 的话关掉大图后内存仍挂着上一张的副本。
        self._pix = QPixmap()
        self._resample = None
        self._resample_key = None
        self._resample_timer.stop()
        self._resample_pending = None
        self._resample_jobs.clear()

    def keyPressEvent(self, e) -> None:
        k = e.key()
        items = self.controller.view_items
        if k == Qt.Key.Key_Escape:
            self.close_overlay()
        elif k == Qt.Key.Key_Left:
            # 已在首张时不动：show_index 会把索引夹回同一张，
            # 但副作用是缩放复位、旋转清零、占位缩略图重新闪一次
            if self._index > 0:
                self.show_index(self._index - 1)
        elif k == Qt.Key.Key_Right:
            if 0 <= self._index < len(items) - 1:
                self.show_index(self._index + 1)
        elif k == Qt.Key.Key_F and 0 <= self._index < len(items):
            self.controller.toggle_favorite(items[self._index])
            self.update()
        elif k == Qt.Key.Key_R:
            self.rotate90()
        else:
            super().keyPressEvent(e)
