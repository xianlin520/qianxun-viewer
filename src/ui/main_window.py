# 千寻影集 QianXun Album
# 版权所有 (C) 羡林i (Y_XianLin)，保留所有权利。

"""主窗体：工具栏 / 网格 / 分页 / 状态栏 / 快捷键 / 状态恢复。"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut, QIcon, QActionGroup
from PySide6.QtWidgets import (QApplication, QComboBox, QFileDialog, QLabel,
                               QLineEdit, QMenu, QMessageBox, QPlainTextEdit,
                               QPushButton, QSlider, QStatusBar, QTextEdit,
                               QToolBar, QVBoxLayout, QWidget)

from .. import meta
from ..controllers import ASPECT_PRESETS, SORT_MODES, LibraryController
from ..core import netguard
from ..core.settings import AppSettings
from ..utils import file_ops
from ..utils.paths import base_dir
from . import theme
from .async_call import AsyncCaller
from .cache_dialog import CacheDialog
from .duplicates_dialog import DuplicatesDialog
from .grid_view import GridView, ImageModel, ThumbDelegate
from .oss_dialogs import OssConfigDialog, UploadDialog
from .shares_dialog import SharesDialog
from .pager import PagerBar
from .settings_dialog import SettingsDialog
from .viewer import ViewerOverlay
from .wall_view import WallView

ASSETS = base_dir() / "assets"


class MainWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.settings = AppSettings()
        self.setWindowTitle("千寻影集")
        self.setWindowIcon(QIcon(str(ASSETS / "logo.png")))
        self.resize(1280, 720)
        geo = self.settings.window_geo
        if geo:
            self.restoreGeometry(geo)
        self.setAcceptDrops(True)

        self.model = ImageModel(self)
        self.delegate = ThumbDelegate(self)
        self.delegate.thumb_size = self.settings.thumb_size
        self.view = GridView(self)
        self.view.setModel(self.model)
        self.view.setItemDelegate(self.delegate)
        self.view.setGridSize(self.delegate.card_size())
        self.pager = PagerBar(self)
        self.view.pager = self.pager
        self.pager.hide()
        self.wall = WallView(self)
        self._hint = QLabel("点击「打开目录」或将文件夹拖拽到窗口\n加载图片目录", self)
        self._hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._hint.setStyleSheet(theme.muted(font_size="15px"))

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self._build_toolbar(lay)
        lay.addWidget(self.wall, 1)
        lay.addWidget(self.view, 1)
        lay.addWidget(self.pager, 0)
        self._status = QStatusBar(self)
        # 常驻角标：一眼看清当前是否联网。本地模式是默认状态，
        # 用户不该靠记忆判断「刚才那次上传到底有没有出机器」。
        self._lbl_net = QLabel()
        self._lbl_net.setStyleSheet(theme.muted())
        self._status.addPermanentWidget(self._lbl_net)
        lay.addWidget(self._status, 0)

        self.controller = LibraryController(self.model, self.view,
                                            self.delegate, self.settings)
        self.viewer = ViewerOverlay(self, self.controller)
        self._last_click_key: tuple | None = None
        self._ratio_hinted = False
        self._wire()
        self._restore_state()
        self._refresh_net_badge()
        # 启动后延迟静默检测新版本：不阻塞启动，有新版本才提示。
        # 本地模式下 check_latest() 会被闸门拦下，这里提前判一次，省得白跑线程。
        if self.settings.check_updates and not netguard.is_local_only():
            QTimer.singleShot(3000, lambda: self._check_update(manual=False))

    def _refresh_net_badge(self) -> None:
        """角标文案跟着设置走：本地模式 / 已联网。"""
        if netguard.is_local_only():
            self._lbl_net.setText("本地模式 · 不联网")
            self._lbl_net.setToolTip("所有出网请求都被拦下，内容不会离开本机。"
                                     "可在「设置 → 隐私」关闭。")
        else:
            self._lbl_net.setText("已联网")
            self._lbl_net.setToolTip("上传、短链、收藏同步、更新检查会真正连网。"
                                     "每次出网记在本地 egress.log。")

    # ---------------- 构建 ----------------
    def _build_toolbar(self, lay) -> None:
        tb = QToolBar("工具栏")
        tb.setMovable(False)
        tb.setFloatable(False)
        lay.addWidget(tb)

        self.btn_open = QPushButton("打开目录")
        tb.addWidget(self.btn_open)

        self.combo_sort = QComboBox()
        for _key, label in SORT_MODES:
            self.combo_sort.addItem(label)
        tb.addWidget(self.combo_sort)

        self.btn_reseed = QPushButton("重新随机")
        tb.addWidget(self.btn_reseed)

        tb.addWidget(QLabel(" 缩略图 "))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(96, 320)
        self.slider.setFixedWidth(140)
        tb.addWidget(self.slider)

        self.edit_search = QLineEdit()
        self.edit_search.setPlaceholderText("搜索文件名…")
        self.edit_search.setClearButtonEnabled(True)
        self.edit_search.setFixedWidth(160)
        tb.addWidget(self.edit_search)

        self.combo_folder = QComboBox()
        self.combo_folder.setFixedWidth(140)
        self.combo_folder.setToolTip("按子文件夹筛选（含其子树）")
        tb.addWidget(self.combo_folder)

        self.btn_mode = QPushButton("分页模式")
        self.btn_mode.setCheckable(True)
        tb.addWidget(self.btn_mode)

        self.btn_online = QPushButton("在线库")
        self.btn_online.setCheckable(True)
        tb.addWidget(self.btn_online)

        self.btn_more = QPushButton("更多 ▾")
        tb.addWidget(self.btn_more)

        # ---- 「更多」菜单：收纳低频操作，工具栏保持精简 ----
        self.menu_more = QMenu(self)
        self.act_refresh = self.menu_more.addAction("刷新 (F5)")
        self.act_dup = self.menu_more.addAction("查找重复")
        self.act_fav = self.menu_more.addAction("仅看最爱")
        self.act_fav.setCheckable(True)
        self.menu_aspect = self.menu_more.addMenu("长宽比筛选")
        self._aspect_group = QActionGroup(self)
        self._aspect_group.setExclusive(True)
        for p in ASPECT_PRESETS:
            a = self.menu_aspect.addAction(p)
            a.setCheckable(True)
            self._aspect_group.addAction(a)
            a.triggered.connect(lambda _=False, t=p: self._apply_aspect(t))
        self.menu_aspect.addSeparator()
        self._aspect_custom_act = None
        self.menu_aspect.addAction("自定义…").triggered.connect(
            self._custom_aspect)
        self.menu_more.addSeparator()
        self.act_trash = self.menu_more.addAction("垃圾桶")
        self.act_trash.setCheckable(True)
        self.act_upload = self.menu_more.addAction("上传到云")
        self.act_shares = self.menu_more.addAction("分享记录")
        self.act_fav_sync = self.menu_more.addAction("同步收藏到云端")
        self.menu_more.addSeparator()
        self.act_cache = self.menu_more.addAction("缓存管理")
        self.act_settings = self.menu_more.addAction("设置")
        self.act_update = self.menu_more.addAction("检查更新")
        self.act_about = self.menu_more.addAction("关于")
        self.btn_more.setMenu(self.menu_more)

    def _wire(self) -> None:
        self.btn_open.clicked.connect(self._open_dir)
        self.act_refresh.triggered.connect(self.controller.reload_current)
        self.combo_sort.currentIndexChanged.connect(
            lambda i: self.controller.set_sort(SORT_MODES[i][0]))
        self.btn_reseed.clicked.connect(self.controller.reseed)
        self.slider.valueChanged.connect(self.controller.set_thumb_size)
        self.act_fav.toggled.connect(self.controller.set_fav_only)
        self.act_fav.toggled.connect(lambda _on: self._sync_more_badge())
        self.act_dup.triggered.connect(
            lambda: self.controller.find_duplicates(True))
        self.btn_mode.toggled.connect(
            lambda on: self.controller.set_view_mode("page" if on else "scroll"))
        self.btn_mode.toggled.connect(lambda _on: self._sync_mode_ui())
        self.act_settings.triggered.connect(self._open_settings)
        self.act_about.triggered.connect(self._show_about)
        self.act_update.triggered.connect(lambda: self._check_update(manual=True))
        self.act_cache.triggered.connect(self._show_cache)
        self.act_upload.triggered.connect(self._show_upload)
        self.act_shares.triggered.connect(self._show_shares)
        self.act_fav_sync.triggered.connect(self._sync_favorites)
        self.btn_online.toggled.connect(self._on_online_toggled)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(
            lambda: self.controller.set_filter(self.edit_search.text()))
        self.edit_search.textChanged.connect(lambda _t: self._search_timer.start())
        self.combo_folder.currentIndexChanged.connect(self._on_folder_changed)
        self.controller.scan_done.connect(self._refresh_folders)

        self.view.visible_range_changed.connect(self.controller.ensure_visible_thumbs)
        self.view.geometry_changed.connect(self.controller.on_view_resized)
        self.view.customContextMenuRequested.connect(self._context_menu)
        self.view.clicked.connect(self._on_clicked)
        self.view.card_action.connect(self._on_card_action)
        self.pager.page_changed.connect(self.controller.set_page)

        self.wall.visible_range_changed.connect(self.controller.ensure_visible_thumbs)
        self.wall.item_clicked.connect(lambda i: self.viewer.open_at(i))
        self.wall.customContextMenuRequested.connect(self._wall_context)
        self.controller.wall_update.connect(self.wall.update)
        self.act_trash.toggled.connect(self._on_trash_toggled)
        self.act_trash.toggled.connect(lambda _on: self._sync_more_badge())
        self.slider.valueChanged.connect(self._on_slider)

        self.controller.status.connect(
            lambda m, t: self._status.showMessage(m, t))
        self.controller.title_changed.connect(self.setWindowTitle)
        self.controller.dups_ready.connect(self._show_dups)
        self.controller.view_reset.connect(self._on_view_reset)
        self.controller.scan_done.connect(self._restore_scroll)

        # 全局快捷键在大图浏览器打开时一律让位（_guard 检查 viewer 可见性）。
        # QShortcut 属窗口级快捷键，其匹配先于 viewer.keyPressEvent 派发，
        # 因此必须在这里屏蔽：否则大图内按 R 会同时触发"还原选中项"，
        # 按 F / Del / Ctrl+C 也会误作用到列表选择。
        _g = self._guard
        QShortcut(QKeySequence("F11"), self, self._toggle_fullscreen)
        # F5 也要守卫：大图开着时刷新会重建 view_items，而 viewer 仍按旧索引
        # 解释新列表——HUD 显示另一张图的名字，此时按 F 会把「最爱」写到
        # 另一张图上（错误的文件被改）。
        QShortcut(QKeySequence("F5"), self, _g(self.controller.reload_current))
        QShortcut(QKeySequence("R"), self, _g(
            lambda: self.controller.trash_mode and [
                self.controller.restore_item(i) for i in self._selected_items()]))
        QShortcut(QKeySequence("F"), self, _g(
            lambda: [self.controller.toggle_favorite(i)
                     for i in self._selected_items()]))
        QShortcut(QKeySequence("Del"), self, _g(
            lambda: self._confirm_remove(self._selected_items()) and [
                self.controller.remove_item(i)
                for i in self._selected_items()]))
        QShortcut(QKeySequence("Ctrl+S"), self, _g(
            lambda: self._selected_items() and self._save(
                self._selected_items()[0])))
        QShortcut(QKeySequence("Ctrl+C"), self, _g(
            lambda: self._selected_items() and self.controller.copy_item(
                self._selected_items()[0])))
        QShortcut(QKeySequence("Ctrl+O"), self, _g(
            lambda: self._selected_items() and self.controller.reveal_item(
                self._selected_items()[0])))

    def _guard(self, fn):
        """全局快捷键守卫：大图打开或正在输入框里时一律让位。

        - QShortcut 是窗口级快捷键，匹配先于控件自身按键处理；
        - QLineEdit 只遮挡普通字符键，不遮挡 Ctrl+S / Ctrl+O 这类组合键，
          结果在搜索框里按 Ctrl+S 会对着旧选择静默另存一张图。"""
        def wrapper():
            if self.viewer.isVisible():
                return
            fw = QApplication.focusWidget()
            if isinstance(fw, (QLineEdit, QTextEdit, QPlainTextEdit)):
                return
            fn()
        return wrapper

    # ---------------- 视图模式 / 垃圾桶 ----------------
    def _on_view_reset(self) -> None:
        self.wall.image_root = self.controller.cache_root
        self.wall.set_items(self.controller.view_items)
        self._update_hint()
        if self.controller.view_mode == "page":
            self.controller.ensure_visible_thumbs(*self.view.visible_range())
        else:
            self.controller.ensure_visible_thumbs(*self.wall.visible_range())

    def _sync_mode_ui(self) -> None:
        page = self.controller.view_mode == "page"
        self.wall.setVisible(not page)
        self.view.setVisible(page)
        self.delegate.show_buttons = page
        self.view.buttons_enabled = page
        self.view.setGridSize(self.delegate.card_size())
        if page:
            self.controller.ensure_visible_thumbs(*self.view.visible_range())
        else:
            self.controller.ensure_visible_thumbs(*self.wall.visible_range())

    def _on_slider(self, value: int) -> None:
        self.wall.row_height = value
        # 拖动滑块会连续触发 valueChanged：合并成一次重排，
        # 否则每次移动都跑一遍全量 justified 贪心（2 万张约 103ms）
        self.wall._relayout_timer.start()

    def _on_folder_changed(self, idx: int) -> None:
        if idx <= 0:
            self.controller.set_folder_filter("")
        else:
            self.controller.set_folder_filter(self.combo_folder.currentText())

    def _refresh_folders(self) -> None:
        cur = self.combo_folder.currentText()
        self.combo_folder.blockSignals(True)
        self.combo_folder.clear()
        self.combo_folder.addItem("全部文件夹")
        self.combo_folder.addItems(self.controller.available_folders())
        i = self.combo_folder.findText(cur)
        self.combo_folder.setCurrentIndex(i if i >= 0 else 0)
        self.combo_folder.blockSignals(False)
        # 下拉与真实筛选状态对齐：原来的目录消失时，这里必须把 filter 清空，
        # 否则界面上显示「全部文件夹」但仍在按已不存在的路径过滤（结果为空）
        if i > 0:
            if self.controller.folder_filter != cur:
                self.controller.set_folder_filter(cur)
        elif self.controller.folder_filter:
            self.controller.set_folder_filter("")

    def _sync_more_badge(self) -> None:
        """「更多」按钮上以 ● 提示菜单内有生效中的状态。"""
        act = self._aspect_group.checkedAction()
        aspect_on = act is not None and act.text() not in ("", ASPECT_PRESETS[0])
        active = (self.act_fav.isChecked() or self.act_trash.isChecked()
                  or aspect_on)
        self.btn_more.setText("更多 ●" if active else "更多 ▾")

    def _apply_aspect(self, text: str) -> None:
        self.controller.set_aspect(text)
        self._sync_more_badge()

    def _custom_aspect(self) -> None:
        from PySide6.QtWidgets import QInputDialog
        cur = ""
        if self._aspect_custom_act is not None:
            cur = self._aspect_custom_act.text().replace("自定义 ", "")
        text, ok = QInputDialog.getText(
            self, "自定义长宽比",
            "输入比例如 1.5:3，或单个浮点（宽÷高）：", text=cur)
        if not ok or not text.strip():
            return
        t = text.strip()
        if self._aspect_custom_act is None:
            a = self.menu_aspect.addAction("")
            a.setCheckable(True)
            self._aspect_group.addAction(a)
            a.triggered.connect(
                lambda _=False: self._apply_aspect(
                    self._aspect_custom_act.text().replace("自定义 ", "")))
            self._aspect_custom_act = a
        self._aspect_custom_act.setText(f"自定义 {t}")
        self._aspect_custom_act.setChecked(True)
        self._apply_aspect(t)

    def _on_online_toggled(self, on: bool) -> None:
        if on and not self.controller.oss_configured():
            OssConfigDialog(self.settings, self).exec()
        if on and not self.controller.oss_configured():
            self.btn_online.blockSignals(True)
            self.btn_online.setChecked(False)
            self.btn_online.blockSignals(False)
            return
        if on:
            # 在线库与垃圾桶互斥：先收起垃圾桶，避免 delegate 仍显示「还原」按钮
            if self.act_trash.isChecked():
                self.act_trash.blockSignals(True)
                self.act_trash.setChecked(False)
                self.act_trash.blockSignals(False)
            self.delegate.trash_mode = False
        ok = self.controller.set_online(on)
        if not ok:
            self.btn_online.blockSignals(True)
            self.btn_online.setChecked(False)
            self.btn_online.blockSignals(False)
            # set_online 在「未配置 OSS」等分支提前返回，上面已经把垃圾桶
            # 取消勾选并关掉了 delegate 的还原按钮，这里按控制器真实状态回填，
            # 否则菜单与按钮会各说一套
            self.act_trash.blockSignals(True)
            self.act_trash.setChecked(bool(self.controller.trash_mode))
            self.act_trash.blockSignals(False)
            self.delegate.trash_mode = bool(self.controller.trash_mode)
        self._sync_mode_ui()

    def _on_trash_toggled(self, on: bool) -> None:
        self.act_fav.blockSignals(True)
        self.act_fav.setChecked(False)
        self.act_fav.blockSignals(False)
        self.controller.set_fav_only(False)
        if on:
            # 垃圾桶与在线库互斥：先关在线库，否则 delegate/菜单状态会打架
            self._leave_online()
        self.delegate.trash_mode = on
        self.controller.set_trash_mode(on)
        self._sync_mode_ui()

    def _leave_online(self) -> None:
        """把在线库状态彻底复位（按钮 + delegate + controller）。"""
        if self.btn_online.isChecked():
            self.btn_online.blockSignals(True)
            self.btn_online.setChecked(False)
            self.btn_online.blockSignals(False)
        if self.controller.online_mode:
            self.controller.set_online(False)
        self.delegate.trash_mode = False

    def _update_hint(self) -> None:
        """空态提示：未打开目录 / 目录无图 / 筛选后 0 结果 都要给反馈。"""
        c = self.controller
        if c.root is None:
            self._hint.setText("点击「打开目录」或将文件夹拖拽到窗口\n加载图片目录")
            self._hint.show()
        elif not c.all_items:
            if c.trash_mode:
                self._hint.setText("垃圾桶是空的")
            elif not c._scan_finished:
                self._hint.setText("正在扫描…")
            else:
                self._hint.setText("该目录下没有图片")
            self._hint.show()
        elif not c.view_items:
            # 有图但被筛选/排序后为空：明确说是筛选导致，避免误以为库坏了
            if not c._scan_finished:
                self._hint.setText("正在扫描…")
            else:
                self._hint.setText("当前筛选条件下没有匹配的图片\n"
                                   "（清空搜索、文件夹或长宽比筛选可恢复）")
            self._hint.show()
        else:
            self._hint.hide()
        self._hint.raise_()

    def _show_about(self) -> None:
        QMessageBox.about(
            self, f"关于 {meta.APP_NAME}",
            f"<b>{meta.APP_NAME}</b> {meta.APP_EN} v{meta.VERSION}<br><br>"
            f"缩略图优先 · 全程异步 · 无损操作<br><br>{meta.COPYRIGHT}")

    def _check_update(self, manual: bool = False) -> None:
        """检测新版本。

        manual=False 为启动后的静默检测：失败不打扰，已被忽略的版本也不提示。
        manual=True 为用户主动点「检查更新」：无论结果都给反馈。

        网络请求放后台线程。此前在 GUI 线程同步 urlopen(timeout=12)，
        Gitee 慢或被拦时启动 3 秒后窗口无响应最长 12 秒，用户会以为程序挂了。
        """
        from ..core import updater

        if not hasattr(self, "_update_async"):
            self._update_async = AsyncCaller(self)
        self._update_async.run(
            lambda: updater.check_latest(),
            on_done=lambda result: self._on_update_result(result, manual),
            on_fail=lambda exc: self._on_update_error(exc, manual),
        )

    def _on_update_error(self, exc, manual: bool) -> None:
        if manual:
            QMessageBox.information(
                self, "检查更新", f"暂时无法获取版本信息。\n\n{exc}")

    def _on_update_result(self, result, manual: bool) -> None:
        info, err = result

        if info is None:
            if manual:
                QMessageBox.information(
                    self, "检查更新",
                    f"暂时无法获取版本信息。\n\n{err}")
            return

        if not info.is_newer_than(meta.VERSION):
            if manual:
                QMessageBox.information(
                    self, "检查更新",
                    f"当前已是最新版本 v{meta.VERSION}。")
            return

        # 用户已对该版本点过「稍后再说」：静默模式不再提示
        if not manual and self.settings.skipped_version == info.version:
            return

        from .update_dialog import UpdateDialog
        dlg = UpdateDialog(info, self)
        dlg.exec()
        if dlg.skipped:
            self.settings.skipped_version = info.version
            self.settings.sync()

    # ---------------- 拖拽加载 ----------------
    def dragEnterEvent(self, e) -> None:
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dragMoveEvent(self, e) -> None:
        """必须重写：QWidget 默认的 dragMoveEvent 不 accept，
        Qt 会据此取消整次拖拽，导致 dropEvent 永远不被派发
        （表现为：拖进来有可放置光标，松手却什么都没发生）。"""
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e) -> None:
        for url in e.mimeData().urls():
            p = Path(url.toLocalFile())
            if p.is_dir():
                if self.act_trash.isChecked():
                    self.act_trash.blockSignals(True)
                    self.act_trash.setChecked(False)
                    self.act_trash.blockSignals(False)
                    self.delegate.trash_mode = False
                self.controller.load_directory(p)
                e.acceptProposedAction()
                return

    # ---------------- 状态恢复 ----------------
    def _restore_state(self) -> None:
        s = self.settings
        self.btn_mode.blockSignals(True)
        self.btn_mode.setChecked(s.view_mode == "page")
        self.btn_mode.blockSignals(False)
        self.controller.set_view_mode(s.view_mode or "scroll", persist=False)

        keys = [k for k, _ in SORT_MODES]
        mode = s.sort_mode if s.sort_mode in keys else "random"
        self.combo_sort.blockSignals(True)
        self.combo_sort.setCurrentIndex(keys.index(mode))
        self.combo_sort.blockSignals(False)
        self.controller.sort_mode = mode

        self.slider.blockSignals(True)
        self.slider.setValue(self.delegate.thumb_size)
        self.slider.blockSignals(False)
        self.controller.set_thumb_size(self.delegate.thumb_size)
        self.wall.row_height = self.delegate.thumb_size

        # 不能直接赋 page：首批扫描常常只够 1 页，控制器的夹取会把它压成 0
        # 且再也回不来。restore_page 会等总页数够大再落地。
        self.controller.restore_page(s.last_page)
        self._sync_mode_ui()
        start = s.default_open_dir or (
            s.last_dir if s.auto_load_last else "")
        if start and Path(start).is_dir():
            self.controller.load_directory(Path(start))

    def _restore_scroll(self) -> None:
        """仅在滚动模式恢复纵向位置；分页模式按页码恢复，两者别混用。"""
        root = self.controller.root
        if (root and str(root) == self.settings.last_dir
                and self.controller._scroll_restored_for != str(root)):
            self.controller._scroll_restored_for = str(root)
            if self.controller.view_mode != "page":
                self.wall.verticalScrollBar().setValue(self.settings.last_scroll)

    def closeEvent(self, e) -> None:
        s = self.settings
        # 垃圾桶模式下 root 指向 <库>/Remove，不能当作"上次浏览的库"记下来，
        # 否则下次启动会把 Remove 目录当成普通图库加载
        if self.controller.trash_mode and self.controller.main_root is not None:
            s.last_dir = str(self.controller.main_root)
        elif self.controller.main_root is not None:
            s.last_dir = str(self.controller.main_root)
        elif self.controller.root:
            s.last_dir = str(self.controller.root)
        s.view_mode = self.controller.view_mode
        s.sort_mode = self.controller.sort_mode
        s.thumb_size = self.delegate.thumb_size
        s.last_page = self.controller.page
        s.last_scroll = self.wall.verticalScrollBar().value()   # 滚动模式的位置
        s.window_geo = self.saveGeometry()
        s.sync()
        # 通知工作线程取消并等待线程池收尾，
        # 避免网络 IO 任务在解释器退出时阻塞进程（后台残留）
        self.controller.request_cancel()
        self.controller.pool.waitForDone(4000)
        self.controller.move_pool.waitForDone(2000)
        super().closeEvent(e)

    # ---------------- 交互 ----------------
    def _open_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择图片目录",
                                             str(self.controller.main_root or self.controller.root or ""))
        if d:
            if self.act_trash.isChecked():
                self.act_trash.blockSignals(True)
                self.act_trash.setChecked(False)
                self.act_trash.blockSignals(False)
                self.delegate.trash_mode = False
            self.controller.load_directory(Path(d))

    def _open_settings(self) -> None:
        SettingsDialog(self.settings, self).exec()

    def _selected_items(self) -> list:
        if self.controller.view_mode == "page":
            rows = sorted({i.row() for i in self.view.selectedIndexes()})
            items = self.model.items()
            return [items[r] for r in rows if r < len(items)]
        vi = self.controller.view_items
        return [vi[i] for i in sorted(self.wall.selection) if i < len(vi)]

    def _on_clicked(self, index) -> None:
        """再次点击同一张（且它是唯一选中项）才进大图。

        必须用「路径 + 当前页码」而不是行号记忆：翻页/换目录/改排序后
        行号会指向另一张图，用行号会导致第 2 页点第一张就直接开图。"""
        if index is None or not index.isValid():
            # 点空白等于放弃「刚才点过哪张」：否则取消选择后再单击同一张，
            # 会被当成第二次点击直接开大图
            self._last_click_key = None
            return
        rows = {i.row() for i in self.view.selectedIndexes()}
        if rows != {index.row()}:
            self._last_click_key = None      # 多选或点空：不进入
            return
        items = self.model.items()
        if index.row() >= len(items):
            return
        key = (str(items[index.row()].path), self.controller.page,
               self.controller.view_mode)
        if self._last_click_key == key:
            self._last_click_key = None
            self._open_viewer_at(index.row())
        else:
            self._last_click_key = key

    def _open_viewer_at(self, model_row: int) -> None:
        items = self.model.items()
        if model_row >= len(items):
            return
        item = items[model_row]
        try:
            vi = self.controller.view_items.index(item)
        except ValueError:
            return
        self.viewer.open_at(vi)

    def _context_menu(self, pos) -> None:
        items = self._selected_items()
        if not items:
            return
        menu, acts = self._build_menu(items)
        self._run_menu_action(menu.exec(self.view.mapToGlobal(pos)), acts, items)

    def _wall_context(self, pos) -> None:
        idx = self.wall.index_at(pos)
        if idx < 0 or idx >= len(self.controller.view_items):
            return
        items = self._selected_items() or [self.controller.view_items[idx]]
        menu, acts = self._build_menu(items)
        self._run_menu_action(menu.exec(self.wall.mapToGlobal(pos)), acts, items)

    def _build_menu(self, items) -> tuple:
        menu = QMenu(self)
        acts = {}
        # 短链优先（服务端启用时），否则回退为直连签名外链
        if self.controller.share_server() is not None:
            acts["share"] = menu.addAction("复制分享短链（可撤销）")
            acts["share_revoke"] = menu.addAction("撤销该图的分享短链")
        else:
            acts["share"] = menu.addAction("复制外链（限时签名）")
        acts["share_perm"] = menu.addAction("复制永久链接（对象公共读）")
        acts["revoke_perm"] = menu.addAction("撤回永久公开")
        if self.controller.online_mode:
            acts["copy"] = menu.addAction("复制图片")
            return menu, acts
        if self.controller.trash_mode:
            acts["restore"] = menu.addAction("还原")
            acts["reveal"] = menu.addAction("打开所在位置 (Ctrl+O)")
            acts["copy"] = menu.addAction("复制图片 (Ctrl+C)")
        else:
            acts["fav"] = menu.addAction("切换最爱 (F)")
            acts["save"] = menu.addAction("另存为 (Ctrl+S)")
            acts["copy"] = menu.addAction("复制图片 (Ctrl+C)")
            acts["copyfile"] = menu.addAction("复制文件")
            acts["reveal"] = menu.addAction("打开所在位置 (Ctrl+O)")
            acts["remove"] = menu.addAction("移出图片 (Del)")
        return menu, acts

    def _confirm_remove(self, items) -> bool:
        """批量移出前确认：多选时 Del 一按就动一批文件，风险太高。"""
        if len(items) <= 1:
            return True
        if self.controller.trash_mode:
            return True
        ans = QMessageBox.question(
            self, "确认移出",
            f"将把选中的 {len(items)} 张图片移入 Remove/（可随时还原）。继续？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        return ans == QMessageBox.StandardButton.Yes

    def _run_menu_action(self, act, acts, items) -> None:
        if act is None:
            return
        dispatch = {
            "share": lambda: self._copy_share_link(items[0]),
            "share_revoke": lambda: self._revoke_short_links(items[0]),
            "share_perm": lambda: self._copy_share_link(items[0], True),
            "revoke_perm": lambda: self._revoke_share(items[0]),
            "fav": lambda: [self.controller.toggle_favorite(i) for i in items],
            "save": lambda: self._save(items[0]),
            "copy": lambda: self.controller.copy_item(items[0]),
            "copyfile": lambda: file_ops.copy_file(items[0].path),
            "reveal": lambda: self.controller.reveal_item(items[0]),
            "remove": lambda: self._confirm_remove(items) and [
                self.controller.remove_item(i) for i in items],
            "restore": lambda: [self.controller.restore_item(i) for i in items],
        }
        for key, action in acts.items():
            if action == act:
                dispatch[key]()
                return

    def _on_card_action(self, action, index) -> None:
        items = self.model.items()
        if index.row() >= len(items):
            return
        item = items[index.row()]
        if action == "fav":
            self.controller.toggle_favorite(item)
        elif action == "save":
            self._save(item)
        elif action == "copy":
            self.controller.copy_item(item)
        elif action == "reveal":
            self.controller.reveal_item(item)
        elif action == "remove":
            self.controller.remove_item(item)
        elif action == "restore":
            self.controller.restore_item(item)

    def _copy_share_link(self, item, permanent: bool = False) -> None:
        """复制分享链接。

        优先走服务端可撤销短链；未配置/失败时回退到直连签名外链。
        permanent=True（永久直链）始终走 OSS 公共读，不经服务端。"""
        if (self.controller.oss_configured() and not item.remote_key
                and not self.controller.resolve_cloud_key(item)):
            ans = QMessageBox.question(
                self, "未上传到云",
                "该图片尚未上传到云，是否立即上传并获取链接？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes)
            if ans != QMessageBox.StandardButton.Yes:
                return
            if not self.controller.upload_one(item):
                return

        # 1) 服务端短链（可撤销）
        if not permanent and self.controller.share_server() is not None:
            short = self.controller.share_short_link(item)
            if short:
                from PySide6.QtWidgets import QApplication
                QApplication.clipboard().setText(short)
                self._status.showMessage(
                    f"已复制短链（可随时撤销）：{short}", 6000)
                return
            err = self.controller.share_error or "未知原因"
            ans = QMessageBox.question(
                self, "短链生成失败",
                f"分享服务端没有返回短链：\n{err}\n\n"
                "是否改为复制直连签名外链（≤7 天，不可撤销）？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes)
            if ans != QMessageBox.StandardButton.Yes:
                return

        # 2) 回退：直连签名 / 永久直链
        link = self.controller.share_link(item, permanent)
        if link:
            from PySide6.QtWidgets import QApplication
            QApplication.clipboard().setText(link)
            msg = ("已复制永久链接（对象已设公共读）" if permanent
                   else "已复制签名外链（限时有效，不可撤销）")
            self._status.showMessage(msg, 3000)
            return
        if permanent and self.controller.share_blocked:
            days = self.controller.settings.share_days
            ans = QMessageBox.question(
                self, "无法生成永久链接",
                "该 Bucket 开启了「阻止公共访问」，对象不能设为公共读，"
                "因此拿不到永久直链。\n\n"
                f"是否改为复制限时签名外链（{days} 天有效）？\n\n"
                "如需真正的永久直链：OSS 控制台 → 该 Bucket → 权限管理 → 关闭"
                "「阻止公共访问」（OSS 全局的同类开关也需关闭）。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes)
            if ans == QMessageBox.StandardButton.Yes:
                self._copy_share_link(item)

    def _revoke_short_links(self, item) -> None:
        """撤销该图片的所有短链（服务端）。"""
        if self.controller.share_server() is None:
            self._status.showMessage("未启用分享服务端", 3000)
            return
        ans = QMessageBox.question(
            self, "撤销分享链接",
            f"将撤销「{item.path.name}」的全部分享短链，之后打开会显示 410 已失效。\n\n"
            "已发出的链接无法恢复，需要重新创建。继续？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ans != QMessageBox.StandardButton.Yes:
            return
        n = self.controller.revoke_short_links(item)
        if n:
            self._status.showMessage(f"已撤销 {n} 条短链", 4000)
        else:
            self._status.showMessage("没有可撤销的有效短链", 3000)

    def _revoke_share(self, item) -> None:
        if self.controller.revoke_share(item):
            self._status.showMessage("已撤回永久公开（恢复私有）", 3000)

    def _save(self, item) -> None:
        if not self.controller.save_item(item):
            d = QFileDialog.getExistingDirectory(self, "选择保存目录")
            if d:
                try:
                    dst = file_ops.save_as(item.path, Path(d))
                    self._status.showMessage(f"已保存：{dst.name}", 3000)
                except Exception as exc:
                    self._status.showMessage(f"保存失败：{exc}", 5000)

    def _show_dups(self, groups) -> None:
        # 保持引用：非模态对话框若只由局部变量持有，会被 GC 立即回收而闪退
        self._dlg_dups = DuplicatesDialog(self.controller, groups, self)
        self._dlg_dups.show()

    def _show_cache(self) -> None:
        self._dlg_cache = CacheDialog(self.controller, self)
        self._dlg_cache.show()

    def _show_upload(self) -> None:
        self._dlg_upload = UploadDialog(self.controller, self)
        self._dlg_upload.show()

    def _show_shares(self) -> None:
        # 非模态，保持引用避免 GC
        self._dlg_shares = SharesDialog(self.controller, self)
        self._dlg_shares.show()

    def _sync_favorites(self) -> None:
        """手动触发收藏双向同步。"""
        if self.controller.share_server() is None:
            QMessageBox.information(
                self, "未启用分享服务端",
                "请先在「设置」里启用分享服务端并填写地址与密钥。")
            return
        if self.controller.favorites is None:
            QMessageBox.information(self, "提示", "当前没有加载图片目录。")
            return
        self._status.showMessage("正在同步收藏…", 3000)
        self.controller.sync_favorites(notify=True)

    def _toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        if self.viewer.isVisible():
            self.viewer.setGeometry(self.rect())
        self._hint.setGeometry(self.wall.geometry())
        if not self._ratio_hinted and self.height() > 0:
            if abs(self.width() / self.height() - 2.0) > 0.6:
                self._ratio_hinted = True
                self._status.showMessage("提示：最佳窗口比例约为 2:1", 4000)
