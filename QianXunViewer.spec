# 千寻影集 QianXun Album
# 版权所有 (C) 羡林i (Y_XianLin)，保留所有权利。
#
# 打包配置：环境变量 QX_ONEFILE=1 出单文件版，否则出目录版。
# 精简未使用模块（Qml/Quick/OpenGL/Pdf/AVIF）与 opengl32sw 软件渲染库
# （合计约 40MB），显著降低单文件版启动解压耗时与目录版体积。
import os
import sys

ONEFILE = os.environ.get("QX_ONEFILE", "") == "1"

# 版本信息取自 src/meta.py，避免两处各写一遍。
# 写进 PE 资源后，资源管理器里右键就能看到版本号，不必靠文件名判断。
sys.path.insert(0, os.path.abspath("."))
from src.meta import VERSION, APP_NAME, AUTHOR, COPYRIGHT  # noqa: E402

_VER = tuple(int(x) for x in VERSION.split(".")) + (0,)
_VER_STR = VERSION

VSVersionInfo = None
try:
    from PyInstaller.utils.win32.versioninfo import (
        VSVersionInfo, FixedFileInfo, StringFileInfo, StringTable,
        StringStruct, VarFileInfo, VarStruct)

    _version_info = VSVersionInfo(
        ffi=FixedFileInfo(filevers=_VER, prodvers=_VER, mask=0x3F,
                          flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0,
                          date=(0, 0)),
        kids=[
            StringFileInfo([StringTable("080404B0", [
                StringStruct("CompanyName", AUTHOR),
                StringStruct("FileDescription", f"{APP_NAME} 图片查看器"),
                StringStruct("FileVersion", _VER_STR),
                StringStruct("InternalName", "QianXunViewer"),
                StringStruct("LegalCopyright", COPYRIGHT),
                StringStruct("OriginalFilename", "QianXunViewer.exe"),
                StringStruct("ProductName", APP_NAME),
                StringStruct("ProductVersion", _VER_STR),
            ])]),
            VarFileInfo([VarStruct("Translation", [0x0804, 0x04B0])]),
        ],
    )
except Exception:                 # 缺版本模块时不影响打包
    _version_info = None

a = Analysis(
    ["main.py"],
    datas=[("assets/logo.png", "assets"), ("src/ui/styles.qss", "src/ui")],
    excludes=["PySide6.QtQml", "PySide6.QtQmlModels", "PySide6.QtQuick",
              "PySide6.QtQuickWidgets", "PySide6.QtOpenGL",
              "PySide6.QtOpenGLWidgets", "PySide6.QtPdf", "PIL._avif"],
)

# 过滤 Qt 未用二进制与 qml/pdf 插件资源
_drop = ("opengl32sw", "Qt6Qml", "Qt6Quick", "Qt6Pdf", "Qt6OpenGL", "qpdf")
a.binaries = [b for b in a.binaries if not any(d in b[0] for d in _drop)]
a.datas = [d for d in a.datas
           if not any(x in d[0].replace("\\", "/") for x in
                      ("PySide6/Qt/qml", "qtquick", "qpdf", "qtlabs"))]

pyz = PYZ(a.pure)

if ONEFILE:
    EXE(pyz, a.scripts, a.binaries, a.zipfiles, a.datas, [],
        name="QianXunViewer", debug=False, bootloader_ignore_signals=False,
        strip=False, upx=False, console=False, disable_windowed_traceback=False,
        argv_emulation=False, target_arch=None, codesign_identity=None,
        entitlements_file=None, icon="assets/icon.ico",
        version=_version_info)
else:
    exe = EXE(pyz, a.scripts, exclude_binaries=True, name="QianXunViewer",
              debug=False, strip=False, upx=False, console=False,
              icon="assets/icon.ico", version=_version_info)
    COLLECT(exe, a.binaries, a.zipfiles, a.datas, strip=False, upx=False,
            name="QianXunViewer")
