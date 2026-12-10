# -*- mode: python ; coding: utf-8 -*-
import os
from pathlib import Path

block_cipher = None

SPEC_DIR = Path(SPECPATH).resolve()

# Public Windows data allowlist: no extracted game artwork, fonts, or other private assets.
data_files = [
    ('data/Accessories.txt', 'data'),
    ('data/Items.txt', 'data'),
    ('data/Keyitems&essentials.txt', 'data'),
    ('data/Outfits.txt', 'data'),
    ('data/Personas.txt', 'data'),
    ('data/Protectors.txt', 'data'),
    ('data/Royal_ConsumableItemNames.txt', 'data'),
    ('data/Royal_KeyItemNames.txt', 'data'),
    ('data/Skill Cards.txt', 'data'),
    ('data/Skill ID.txt', 'data'),
    ('data/SkillMeta.txt', 'data'),
    ('data/Tools&materials.txt', 'data'),
    ('data/Traits.txt', 'data'),
    ('data/Treasure.txt', 'data'),
    ('data/Weapon melee.txt', 'data'),
    ('data/Weapon ranged.txt', 'data'),
    ('data/compendium_templates.json', 'data'),
    ('web-app/templates/index.html', 'web-app/templates'),
    ('web-app/static/app.js', 'web-app/static'),
    ('web-app/static/app.css', 'web-app/static'),
    ('web-app/static/save_transactions.js', 'web-app/static'),
]

import site
import sys

user_site = site.getusersitepackages()
search_paths = [str(SPEC_DIR)]
if os.path.exists(user_site):
    search_paths.append(user_site)
for p in sys.path:
    if p and os.path.exists(p) and p not in search_paths:
        search_paths.append(p)

a = Analysis(
    ['main.py'],
    pathex=search_paths,
    binaries=[],
    datas=data_files,
    hiddenimports=[
        'webview',
        'webview.platforms.edgechromium',
        'server',
        'core',
        'core.crypto',
        'core.parser',
        'core.editor',
        'core.consumable_offsets',
        'core.environment',
        'core.instances',
        'core.atomic_writer',
        'core.session',
        'core.inspector',
        'core.binary_oracle',
        'http.server',
        'urllib.parse',
        'json',
        'base64',
        'socket',
        'threading',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter'],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='P5R_Save_Editor',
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
)
