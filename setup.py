"""Build de la app macOS:  build_env/bin/python setup.py py2app"""
import os
from setuptools import setup

RESOURCES = ['config.py'] + [d for d in ('font', 'synths') if os.path.isdir(d)]

OPTIONS = {
    'argv_emulation': False,
    'iconfile': 'linearrr.icns',
    'packages': ['flask', 'jinja2', 'werkzeug', 'rtmidi', 'webview', 'numpy',
                 # dylibs de PortAudio y libsndfile viven en estos paquetes
                 '_sounddevice_data', '_soundfile_data'],
    'includes': ['linear', 'config', 'sounddevice', 'soundfile'],
    'resources': RESOURCES,
    'plist': {
        'NSPrincipalClass': 'NSApplication',
        'CFBundleName': 'linearrr',
        'CFBundleDisplayName': 'linearrr',
        'CFBundleIdentifier': 'com.linearrr.sequencer',
        'CFBundleVersion': '0.1',
        'CFBundleShortVersionString': '0.1',
        'NSHumanReadableCopyright': '© 2026 · PolyForm Noncommercial 1.0.0',
        'NSAppleEventsUsageDescription':
            'linearrr usa el Finder para elegir carpetas de samples.',
    },
}

setup(
    name='linearrr',
    app=['app_launcher.py'],
    options={'py2app': OPTIONS},
    setup_requires=['py2app'],
)
