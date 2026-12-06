"""linearrr — ventana nativa macOS (pywebview) sobre el motor de linear.py."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request

os.chdir(os.path.dirname(os.path.abspath(__file__)))

import config

PORT = config.FLASK_PORT
APP_NAME = 'linearrr'


def _port_open(timeout=0.5):
    try:
        socket.create_connection(('127.0.0.1', PORT), timeout=timeout).close()
        return True
    except OSError:
        return False


def _alert(title, message, buttons=('OK',), cancel=None):
    btns = '{' + ', '.join(f'"{b}"' for b in buttons) + '}'
    script = (f'display alert "{title}" message "{message}" '
              f'buttons {btns} default button "{buttons[0]}" as warning')
    if cancel:
        script += f' cancel button "{cancel}"'
    return subprocess.run(['osascript', '-e', script], capture_output=True)


# Una sola instancia: el puerto 5002 y los puertos MIDI no se pueden compartir
if _port_open():
    _alert(f'{APP_NAME} ya está abierto',
           'Solo puede haber una instancia. Cierra la ventana actual antes de abrir otra.')
    sys.exit(0)

log_path = os.path.expanduser(f'~/Library/Logs/{APP_NAME}.log')
os.makedirs(os.path.dirname(log_path), exist_ok=True)
log_fd = open(log_path, 'w', buffering=1, encoding='utf-8')


def run_engine():
    import logging
    logging.getLogger('werkzeug').setLevel(logging.CRITICAL)
    sys.stdout = sys.stderr = log_fd
    try:
        import linear
        linear.main()
    except Exception:
        log_fd.write('[engine] EXCEPTION:\n' + traceback.format_exc())


threading.Thread(target=run_engine, daemon=True).start()

deadline = time.time() + 15
while time.time() < deadline and not _port_open(timeout=1):
    time.sleep(0.3)

import webview


def _on_closing():
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/api/state', timeout=1) as r:
            state = json.loads(r.read())
        if state.get('running'):
            res = _alert('¿Cerrar mientras reproduce?',
                         'El secuenciador está reproduciendo. ¿Seguro que quieres cerrar?',
                         buttons=('Cancelar', 'Cerrar'), cancel='Cancelar')
            if res.returncode != 0:
                return False
    except Exception:
        pass
    return True


window = webview.create_window(APP_NAME, f'http://127.0.0.1:{PORT}',
                               width=1440, height=960, min_size=(800, 600))
window.events.closing += _on_closing
webview.start()
