# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

datas = [
    ('ffmpeg.exe', '.'), ('icon.ico', '.'), ('icon.png', '.'),
    ('qr_boosty.png', '.'), ('qr_sber.png', '.'),
    ('whosaid_provider_catalog.json', '.'),
]
binaries = []
hiddenimports = [
    'whosaid_selftest', 'whosaid', 'whosaid_worker', 'whosaid_editor',
    'whosaid_media', 'whosaid_subtitles', 'whosaid_ai', 'whosaid_article',
    'whosaid_text_window', 'whosaid_models', 'whosaid_oauth',
    'whosaid_providers', 'whosaid_model_window', 'whosaid_login_dialog',
    'whosaid_help', 'sysinfo',
]
for package in ('faster_whisper', 'ctranslate2', 'sherpa_onnx',
                'onnxruntime', 'soundfile', 'tkinterdnd2', 'av', 'tokenizers',
                'sounddevice', 'docx'):
    tmp = collect_all(package)
    datas += tmp[0]
    binaries += tmp[1]
    hiddenimports += tmp[2]

a = Analysis(
    ['whosaid_app.py'],
    pathex=['.'],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['torch', 'torchaudio', 'torchvision', 'matplotlib', 'scipy',
              'nvidia'],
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
    name='WhoSaid',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['icon.ico'],
)
