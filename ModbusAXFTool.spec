# -*- mode: python ; coding: utf-8 -*-

block_cipher = None

from pathlib import Path
import ssl

datas = [('fox.ico', '.')]
# 部分 Python 运行环境的 SSL 模块依赖此文件，冻结后需放在 ssl 模块旁。
ssl_policy = Path(ssl.__file__).with_name('codex-rejected-cas.pem')
if ssl_policy.is_file():
    datas.append((str(ssl_policy), '.'))

a = Analysis(
    ['main_simple.py'],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=['pymodbus', 'serial', 'websocket', 'tkinter'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='ModbusAXFTool',
    icon='fox.ico',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
