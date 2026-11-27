# 千寻影集 QianXun Album
# 版权所有 (C) 羡林i (Y_XianLin)，保留所有权利。

"""大图浏览器：全屏覆盖层。滚轮缩放(1%~800%) / 拖拽平移 / ←→ 切换 / Esc 返回 / F 收藏。

先显示 512 档缓存图，DecodeWorker 后台解码原图完成后无缝替换。
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QPushButton, QWidget
from .input import wheel_steps
from . import theme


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
        self._user_zoomed = False
        self._rotate = 0
        # 适应窗口但不放大超过 100%，避免小缓存图导致原图被拉得过大
        self._scale = min(self._fit_scale(), 1.0)
        self._offset = QPointF(0, 0)
        # 只解码仍在使用的那张：翻页/关闭后，排在队里的旧请求在下载与
        # 解码前各判一次，直接退出，不再白算一张全分辨率图
        self.controller.request_decode(
            item, self._on_decoded,
            should_cancel=lambda: (not self.isVisible()) or self._current_path() != str(item.path))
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
            if not self._user_zoomed:
                # 原图到达后按原图重新适应（仍不超 100%）
                self._scale = min(self._fit_scale(), 1.0)
                self._offset = QPointF(0, 0)
            self.update()

    # ---------------- 绘制 ----------------
    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(theme.BG_VIEWER))
        if not self._pix.isNull():
            p.translate(QPointF(self.rect().center()) + self._offset)
            p.scale(self._scale, self._scale)
            if self._rotate:
                p.rotate(self._rotate)
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, self._scale < 2.0)
            p.drawPixmap(QPoint(-self._pix.width() // 2, -self._pix.height() // 2), self._pix)
            p.resetTransform()
        if 0 <= self._index < len(self.controller.view_items):
            item = self.controller.view_items[self._index]
            star = "  ★" if item.favorite else ""
            text = (f"{item.path.name}{star}    "
                    f"{self._index + 1}/{len(self.controller.view_items)}    "
                    f"缩放 {self._scale * 100:.0f}%")
            # 先在文字下方铺一条半透明黑底：浅色/白色图片上纯白字几乎看不清
            fm = p.fontMetrics()
            tw = fm.horizontalAdvance(text)
            p.fillRect(QRect(0, 0, min(self.width(), tw + 24), 34),
                       QColor(theme.HUD_BG))
            p.setPen(QColor(theme.FG_PRIMARY))
            p.drawText(12, 24, text)
        p.end()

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
        # 无论从哪条路径隐藏（Esc、点击外部、父窗口关闭），都释放位图
        self._pix = QPixmap()

    def keyPressEvent(self, e) -> None:
        k = e.key()
        items = self.controller.view_items
        if k == Qt.Key.Key_Escape:
            self.close_overlay()
        elif k == Qt.Key.Key_Left:
            self.show_index(self._index - 1)
        elif k == Qt.Key.Key_Right:
            self.show_index(self._index + 1)
        elif k == Qt.Key.Key_F and 0 <= self._index < len(items):
            self.controller.toggle_favorite(items[self._index])
            self.update()
        elif k == Qt.Key.Key_R:
            self.rotate90()
        else:
            super().keyPressEvent(e)
