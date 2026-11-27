# 千寻影集 QianXun Album
# 版权所有 (C) 羡林i (Y_XianLin)，保留所有权利。

"""OSS 配置与上传到云对话框。"""
from __future__ import annotations

from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout,
                               QHBoxLayout, QLabel, QLineEdit, QProgressBar,
                               QPushButton, QVBoxLayout)

from .async_call import AsyncCaller


class OssConfigDialog(QDialog):
    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("OSS 在线配置")
        self.settings = settings
        form = QFormLayout(self)
        self.ed_endpoint = QLineEdit(settings.oss_endpoint)
        self.ed_endpoint.setPlaceholderText("https://oss-cn-hangzhou.aliyuncs.com")
        self.ed_bucket = QLineEdit(settings.oss_bucket)
        self.ed_ak = QLineEdit(settings.oss_ak_id)
        self.ed_sk = QLineEdit(settings.oss_ak_secret)
        self.ed_sk.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("Endpoint", self.ed_endpoint)
        form.addRow("Bucket", self.ed_bucket)
        form.addRow("AccessKey ID", self.ed_ak)
        form.addRow("AccessKey Secret", self.ed_sk)
        self.lbl = QLabel("AK/SK 仅保存在本机用户目录，不上传不入库")
        self.lbl.setWordWrap(True)
        form.addRow(self.lbl)
        row = QHBoxLayout()
        btn_test = QPushButton("测试连接")
        self.btn_test = btn_test
        btn_test.clicked.connect(self._test)
        row.addWidget(btn_test)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        row.addWidget(buttons)
        form.addRow(row)

    def _collect(self):
        return (self.ed_endpoint.text().strip(), self.ed_bucket.text().strip(),
                self.ed_ak.text().strip(), self.ed_sk.text().strip())

    def _test(self) -> None:
        """测试 OSS 连接。

        网络请求放后台线程，否则地址写错时模态框会冻结到超时，
        Windows 标「未响应」，用户连取消都点不动。
        """
        from ..core.oss_service import OssLibrary

        e, b, a, s = self._collect()
        if not (e and b and a and s):
            self.lbl.setText("请先填写完整四项")
            return

        def job():
            lib = OssLibrary(e, b, a, s)
            return lib.test(), bool(lib.region)

        if getattr(self, "_test_async", None) is None:
            self._test_async = AsyncCaller(self)
        self.btn_test.setEnabled(False)
        self.lbl.setText("正在连接…")
        self._test_async.run(job, on_done=self._on_tested,
                             on_fail=self._on_test_failed)

    def _on_tested(self, result) -> None:
        name, is_v4 = result
        self.btn_test.setEnabled(True)
        ver = "V4" if is_v4 else "V1"
        self.lbl.setText(f"连接成功：{name}（{ver} 签名）")

    def _on_test_failed(self, exc) -> None:
        from ..core.oss_service import friendly_error

        self.btn_test.setEnabled(True)
        try:
            detail = friendly_error(exc)
        except Exception:                      # noqa: BLE001
            detail = f"{type(exc).__name__}: {exc}"
        self.lbl.setText(f"连接失败：{detail}")

    def _save(self) -> None:
        st = self.settings
        e, b, a, s = self._collect()
        st.oss_endpoint = e
        st.oss_bucket = b
        st.oss_ak_id = a
        st.oss_ak_secret = s
        st.sync()
        self.accept()


class UploadDialog(QDialog):
    def __init__(self, controller, parent=None):
        super().__init__(parent)
        self.setWindowTitle("上传到云")
        self.controller = controller
        lay = QVBoxLayout(self)
        self.lbl = QLabel()
        lay.addWidget(self.lbl)
        self.bar = QProgressBar()
        lay.addWidget(self.bar)
        row = QHBoxLayout()
        btn_cfg = QPushButton("配置 OSS")
        btn_cfg.clicked.connect(self._config)
        self.btn_start = QPushButton("开始增量上传")
        self.btn_start.clicked.connect(self._start)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.accept)
        row.addWidget(btn_cfg)
        row.addWidget(self.btn_start)
        row.addWidget(btn_close)
        lay.addLayout(row)
        self._running = False
        self._refresh()

    def _config(self) -> None:
        OssConfigDialog(self.controller.settings, self).exec()
        self._refresh()          # 保存后刷新状态，否则仍显示「未配置 OSS」

    def _refresh(self) -> None:
        self.lbl.setText("已配置 OSS" if self.controller.oss_configured()
                         else "未配置 OSS，请先点击「配置 OSS」")

    def _start(self) -> None:
        self._refresh()
        if not self.controller.oss_configured():
            return
        # 互斥标志放在控制器上：对话框每次都是新实例，实例级标志挡不住
        # 「关掉对话框再打开」后并发跑两个上传 worker
        if getattr(self.controller, "upload_running", False):
            self.lbl.setText("已有上传任务在跑，请等它结束")
            return
        self.controller.upload_running = True
        w, total, skipped = self.controller.create_upload_worker()
        if w is None:
            self.lbl.setText("当前无法上传（在线模式或未加载本地库）")
            return
        if total == 0:
            self.lbl.setText(f"无需上传（跳过已传 {skipped} 项）")
            return
        self._running = True
        self.btn_start.setEnabled(False)
        self.bar.setRange(0, total)
        self.bar.setValue(0)
        w.signals.progress.connect(
            lambda d, t, n: (self.bar.setValue(d),
                             self.lbl.setText(f"上传 {d}/{t}：{n}")))
        w.signals.finished.connect(
            lambda up, fd: (self.bar.setValue(self.bar.maximum()),
                            self.lbl.setText(
                                f"完成：新传 {up}，跳过已传 {skipped}"
                                + (f"，失败 {fd}" if fd else "")),
                            self._done()))
        # worker 可能整体中断（索引写盘失败等），此前没有任何通道，
        # 进度条会永远停在 N/total
        w.signals.failed.connect(
            lambda msg: (self.lbl.setText(msg), self._done()))
        self.controller.pool.start(w)

    def _done(self) -> None:
        self._running = False
        self.controller.upload_running = False
        self.btn_start.setEnabled(True)
