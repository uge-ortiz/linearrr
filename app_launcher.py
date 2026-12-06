"""linearrr — ventana nativa macOS (pywebview) sobre el motor de linear.py."""
import os
import socket
import subprocess
import sys
import threading
import time
import traceback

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


def _alert(title, message, buttons=('OK',), cancel=None, default=None):
    btns = '{' + ', '.join(f'"{b}"' for b in buttons) + '}'
    script = (f'display alert "{title}" message "{message}" '
              f'buttons {btns} default button "{default or buttons[-1]}" as warning')
    if cancel:
        script += f' cancel button "{cancel}"'
    return subprocess.run(['osascript', '-e', script], capture_output=True, text=True)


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
    """Devuelve False para impedir el cierre."""
    seq = getattr(sys.modules.get('linear'), '_seq', None)
    if seq is None:
        return True
    if seq.running:
        res = _alert('¿Cerrar mientras reproduce?',
                     'El secuenciador está reproduciendo. ¿Seguro que quieres cerrar?',
                     buttons=('Cerrar', 'Cancelar'), cancel='Cancelar')
        if res.returncode != 0:
            return False
    if seq.dirty:
        name = os.path.basename(seq.song_path) if seq.song_path else 'el tema sin título'
        res = _alert(f'¿Guardar los cambios de {name}?',
                     'Si no los guardas, se perderán.',
                     buttons=('No guardar', 'Cancelar', 'Guardar'), cancel='Cancelar')
        if res.returncode != 0:
            return False
        if res.stdout.strip().endswith(':Guardar'):
            # Sin título abre el diálogo; si lo cancela, no se cierra
            return bool(seq.save())
    return True


window = webview.create_window(APP_NAME, f'http://127.0.0.1:{PORT}',
                               width=1440, height=960, min_size=(800, 600))
window.events.closing += _on_closing


def _native_dialog(kind, directory='', save_filename='', file_types=()):
    t = webview.FileDialog.SAVE if kind == 'save' else webview.FileDialog.OPEN
    r = window.create_file_dialog(t, directory=directory, save_filename=save_filename,
                                  file_types=tuple(file_types))
    if not r:
        return ''
    return r if isinstance(r, str) else r[0]


if 'linear' in sys.modules:
    sys.modules['linear'].NATIVE_DIALOG = _native_dialog
webview.start()
