#!/usr/bin/env python3
"""rrrlinear — secuenciador lineal con locators y p-locks.
Fase 3: step input MIDI + copy/erase/duplicate evento.
"""
import os
import sys
import json
import time
import heapq
import copy
import random
import threading
from flask import Flask, Response, request

import config

sys.setswitchinterval(0.0005)

# nanoKONTROL2 transport CCs (estándar Korg)
NK_PLAY = 41
NK_STOP = 42
NK_REW  = 43
NK_FF   = 44
NK_REC  = 45

try:
    import rtmidi
    _HAS_RTMIDI = True
except ImportError:
    _HAS_RTMIDI = False
    print("[rrrlinear] aviso: rtmidi no disponible — sin entrada MIDI")

try:
    import sounddevice as _sd
    import soundfile as _sf
    import numpy as _np
    _HAS_AUDIO = True
except ImportError:
    _HAS_AUDIO = False
    print("[rrrlinear] aviso: sin sounddevice/soundfile/numpy — sampler off")

# ── Paths ────────────────────────────────────────────────────────────────────
_APP_SUPPORT = os.path.expanduser('~/Library/Application Support/rrrlinear')
os.makedirs(_APP_SUPPORT, exist_ok=True)
SONGS_FILE = os.path.join(_APP_SUPPORT, 'songs.json')
SETTINGS_FILE = os.path.join(_APP_SUPPORT, 'settings.json')
_LEGACY_SONGS = os.path.expanduser('~/Library/Application Support/rrresponseq/songs.json')

# Override config.* con values del settings.json propio (no compartido)
try:
    with open(SETTINGS_FILE) as _f:
        _s = json.load(_f)
    for _k in ('MIDI_OUT_PORT','MIDI_OUT_PORT2','MIDI_KB_PORT',
               'NK_IN_PORT','NK_OUT_PORT','LAUNCHPAD_PORT'):
        if _k in _s and _s[_k]:
            setattr(config, _k, _s[_k])
            print(f"[CONFIG] {_k} = {_s[_k]} (de settings.json)")
except FileNotFoundError:
    pass
except Exception as _e:
    print(f"[CONFIG] error leyendo settings.json: {_e}")

# Migración: si existe un songs.json antiguo en el dir compartido y no hay uno propio aún
if not os.path.exists(SONGS_FILE) and os.path.exists(_LEGACY_SONGS):
    try:
        import shutil
        shutil.copy(_LEGACY_SONGS, SONGS_FILE)
        print(f"[MIGRATE] copiado {_LEGACY_SONGS} → {SONGS_FILE}")
    except Exception as _e:
        print(f"[MIGRATE] error: {_e}")

# ── Constantes musicales ────────────────────────────────────────────────────
TPQ = 192  # ticks por quarter — 192 permite 1/128 sin truncar
# int = recto, "NT" = triplete (2/3), "N." = puntillo (3/2)
RESOLUTIONS = [1, 2, '2.', 4, '4.', '4T', 8, '8.', '8T',
               16, '16.', '16T', 32, '32.', '32T', 64, '64.', '64T', 128]
NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def note_name(n):
    return f"{NOTE_NAMES[n % 12]}{n // 12 - 2}"


BLOFELD_SOUND_REQ = [0xF0, 0x3E, 0x13, 0x00, 0x00, 0x7F, 0x00, 0xF7]


def _ev_len_ticks(ev):
    if ev.get('len_ticks'):
        return int(ev['len_ticks'])
    return int(ev.get('len_steps', 1) * ticks_per_step(ev.get('res', 16)))


def _lane_view(events, t0, t1):
    """Notas [tick, len, note, vel] y marcas CC/PC [tick] relativas a t0, en [t0,t1)."""
    notes, marks, pitches = [], [], []
    for ev in events:
        t = ev['tick']
        if ev.get('type', 'note') == 'note':
            pitches.append(ev['note'])
            ln = _ev_len_ticks(ev)
            if t < t1 and t + ln > t0:
                notes.append([t - t0, ln, ev['note'], ev['vel']])
        elif t0 <= t < t1:
            marks.append(t - t0)
    lo, hi = (min(pitches), max(pitches)) if pitches else (60, 60)
    return {'notes': notes, 'marks': marks, 'lo': lo, 'hi': hi}


def ticks_per_step(res):
    """Acepta int, 'NT' (tresillo, 2/3) o 'N.' (puntillo, 3/2)."""
    if isinstance(res, str):
        if res.endswith('T'):
            return (TPQ * 4 // int(res[:-1])) * 2 // 3
        if res.endswith('.'):
            return (TPQ * 4 // int(res[:-1])) * 3 // 2
    return TPQ * 4 // int(res)


def res_label(res):
    return f"1/{res}" if not (isinstance(res, str) and res.endswith('T')) else f"1/{res}"


def res_short(res):
    return str(res)


def steps_per_bar(res, ts_num=4):
    """Cuántos steps de res entran en 1 bar (depende del time signature)."""
    return (TPQ * ts_num) // ticks_per_step(res)


SCALES = {
    'major':     [0, 2, 4, 5, 7, 9, 11],
    'minor':     [0, 2, 3, 5, 7, 8, 10],
    'dorian':    [0, 2, 3, 5, 7, 9, 10],
    'pent_maj':  [0, 2, 4, 7, 9],
    'pent_min':  [0, 3, 5, 7, 10],
    'blues':     [0, 3, 5, 6, 7, 10],
    'chromatic': list(range(12)),
}


# Ribbon fields por tipo de evento (8 slots; '' = vacío)
RIBBON_FIELDS = {
    'note': [('NOTE','note'),('VEL','vel'),('LEN','len_steps'),
             ('VOL','vol'),('MICRO','micro'),('GATE','gate'),
             ('RTCH','ratchet'),('RDIV','rdiv'),
             ('PROG','program'),('BANK','bank')],
    'cc':   [('CC','cc'),('VAL','val'),('RAMP','ramp'),
             ('','_'),('','_'),('','_'),('','_'),('','_')],
    'prog': [('PROG','program'),('','_'),('','_'),('','_'),
             ('','_'),('','_'),('','_'),('','_')],
    'bank': [('BANK','msb'),('','_'),('','_'),('','_'),
             ('','_'),('','_'),('','_'),('','_')],
}


# ── Audio engine (simple sampler) ───────────────────────────────────────────
SAMPLE_RATE = 44100
BLOCK_SIZE  = 256


STEP_CHORD_WIN = 0.06


def _click_buf(freq, ms=25):
    if not _HAS_AUDIO:
        return None
    t = _np.arange(int(SAMPLE_RATE * ms / 1000)) / SAMPLE_RATE
    return (_np.sin(2 * _np.pi * freq * t) * _np.exp(-t * 180)).astype(_np.float32)


class SamplerEngine:
    """Mixer simple: hasta N voces de samples reproduciéndose simultáneamente."""
    def __init__(self):
        self.voices = []        # [(data, pos, rate, vel)]
        self.lock = threading.Lock()
        self.cache = {}         # {path: np.float32 mono}
        self.stream = None

    def load_sample(self, path):
        if path in self.cache:
            return self.cache[path]
        try:
            data, sr = _sf.read(path, dtype='float32', always_2d=False)
            if data.ndim > 1:
                data = data.mean(axis=1)  # downmix a mono
            if sr != SAMPLE_RATE:
                # Resample muy básico (lineal) al rate de salida
                ratio = SAMPLE_RATE / sr
                n_out = int(len(data) * ratio)
                idx = _np.arange(n_out) / ratio
                idx_floor = idx.astype(_np.int64).clip(0, len(data)-1)
                data = data[idx_floor].astype(_np.float32)
            self.cache[path] = data
            return data
        except Exception as e:
            print(f"[SAMPLE LOAD ERROR] {path}: {e}")
            return None

    def play(self, path, note=60, vel=100, dur_sec=None,
              reverse=False, start=0.0, attack_ms=0, release_ms=0, vol=127):
        data = self.load_sample(path)
        if data is None:
            return
        # Reverse y start offset → mutamos una vista del data
        if reverse:
            data = data[::-1]
        if start > 0 and start < 1.0:
            skip = int(start * len(data))
            data = data[skip:]
        rate = 2.0 ** ((note - 60) / 12.0)
        gain = max(0.0, min(1.0, vel / 127.0)) * max(0.0, min(1.0, vol / 127.0))
        cut = None if dur_sec is None else int(dur_sec * SAMPLE_RATE * rate)
        fade_out = int(0.005 * SAMPLE_RATE * rate)
        if release_ms > 0:
            fade_out = max(fade_out, int(release_ms/1000 * SAMPLE_RATE * rate))
        fade_in = int(attack_ms/1000 * SAMPLE_RATE * rate) if attack_ms > 0 else 0
        with self.lock:
            self.voices.append([data, 0.0, rate, gain, cut, fade_out, fade_in])
            if len(self.voices) > 32:
                self.voices.pop(0)

    def _callback(self, outdata, frames, time_info, status):
        out = _np.zeros(frames, dtype=_np.float32)
        with self.lock:
            alive = []
            for v in self.voices:
                data, pos, rate, gain, cut, fade_out, fade_in = v
                idx = pos + _np.arange(frames) * rate
                last = len(data) - 1
                effective_last = min(last, cut) if cut is not None else last
                in_bounds = idx < effective_last
                if not in_bounds.any():
                    continue
                ii = idx.astype(_np.int64).clip(0, last)
                samp = data[ii] * gain
                samp[~in_bounds] = 0
                # Fade-in al inicio
                if fade_in > 0:
                    in_attack = (idx < fade_in) & in_bounds
                    if in_attack.any():
                        ramp = _np.clip(idx[in_attack] / fade_in, 0, 1).astype(_np.float32)
                        samp[in_attack] = samp[in_attack] * ramp
                # Fade-out cerca del corte
                if cut is not None and fade_out > 0:
                    dist = effective_last - idx
                    in_release = (dist < fade_out) & in_bounds
                    if in_release.any():
                        ramp = _np.clip(dist[in_release] / fade_out, 0, 1).astype(_np.float32)
                        samp[in_release] = samp[in_release] * ramp
                out += samp
                v[1] = pos + frames * rate
                if v[1] < effective_last:
                    alive.append(v)
            self.voices = alive
        _np.clip(out, -1.0, 1.0, out=out)
        # Stereo: duplicar mono
        outdata[:, 0] = out
        if outdata.shape[1] > 1:
            outdata[:, 1] = out

    def start(self):
        if not _HAS_AUDIO or self.stream is not None:
            return
        try:
            self.stream = _sd.OutputStream(
                samplerate=SAMPLE_RATE, channels=2, dtype='float32',
                blocksize=BLOCK_SIZE, callback=self._callback)
            self.stream.start()
            print(f"[AUDIO] stream iniciado @{SAMPLE_RATE}Hz")
        except Exception as e:
            print(f"[AUDIO ERROR] {e}")

    def stop(self):
        if self.stream:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None


def _new_note(tick, res, note=60, vel=100):
    return {'type':'note', 'tick':tick, 'res':res,
            'note':note, 'vel':vel, 'len_steps':1,
            'micro':0.0, 'gate':0.95,
            'ratchet':1, 'rdiv':1.0,
            # Cambios inline (None = no cambia):
            'program':None, 'bank':None, 'vol':None}


def _dedupe_notes(evs):
    """Misma nota en el mismo tick: se queda la de más velocity."""
    best = {}
    out = []
    for e in sorted(evs, key=lambda e: e['tick']):
        if e.get('type') != 'note':
            out.append(e)
            continue
        k = (e['tick'], e['note'])
        if k in best:
            if e['vel'] > best[k]['vel']:
                out[out.index(best[k])] = e
                best[k] = e
            continue
        best[k] = e
        out.append(e)
    return out


def _new_cc(tick, res, cc=74, val=64, ramp=False):
    return {'type':'cc', 'tick':tick, 'res':res,
            'cc':cc, 'val':val, 'ramp':ramp}


def _new_prog(tick, program=0):
    return {'type':'prog', 'tick':tick, 'program':program}


def _new_bank(tick, msb=0):
    return {'type':'bank', 'tick':tick, 'msb':msb}


# ── Sequencer ───────────────────────────────────────────────────────────────
class Sequencer:
    def __init__(self):
        self.song = {
            'bpm': float(config.BPM),
            'time_sig': [4, 4],
            'resolution': 16,
            'cur_track': 0,
            'cur_event': 0,
            'cur_field': 0,
            'locator_tick': 0,    # cursor de inserción (tick abs)
            'sel': None,          # {'tick_start', 'tick_end'} o None
            'view': 'micro',      # 'micro' (1 pista detallada) | 'macro' (8 pistas zoom)
            'skin': 'modern',     # 'modern' | 'qx3'
            'feel': 'CLEAN',        # preset de timing (FEEL_PRESETS)
            'tracks': [
                {'name': f'T{i+1}', 'channel': i, 'port': 0,
                 'mute': False, 'solo': False, 'events': [],
                 'type': 'midi', 'sample_dir': '', 'samples': [],
                 'current_program': None, 'current_bank': None}
                for i in range(8)
            ],
        }
        self.running = False
        self.recording = False
        self._known = [{'program': None, 'bank': None} for _ in range(8)]  # último PC/banco conocido por pista
        self._flash_dur = 1.5
        self._flash_warn = False
        self._on_count = {}   # (id(out), ch, note) → notas sonando: el off solo sale con la última
        self._lap = 0        # vueltas de loop desde el play (retro por vueltas)
        self.ev_filter = 'all'  # vista de lista: all | note | cc
        self._retro_buf = []   # [{'note','vel','tick','t','len'}] tocado en play sin REC
        self._retro_stop_t = None
        self.loop_on = False
        self.dirty = False
        self._last_saved_ts = 0.0
        self.song_path = None   # archivo del tema; None = sin título
        self.clipboard = None
        self._lock = threading.Lock()
        self._ui_shift = False   # Shift mantenido en la ventana → faders PROG/BANK a toda la pista
        self._kb_in = None
        self._extra_ins = []   # resto de entradas MIDI → grabación/thru
        self._nk_in = None
        self._outs = []         # MidiOut por índice de port
        self._out_by_name = {}  # nombre completo → índice en _outs
        self._out_list = []     # puertos de salida disponibles (caché)
        self._play_start_tick = 0
        self._play_start_time = 0.0
        self._last_emit_tick = [-1] * 8   # por pista
        self._play_gen = 0
        self._sched = []
        self._sched_seq = 0
        self._jit = []
        self._held_notes = {}  # real-time: {(ch, note): {'ev':dict, 'tick_on':int}}
        # Notas que se están grabando ahora mismo: ya existen en el song (para
        # verlas al instante) pero el loop no debe emitirlas, o el note_off que
        # programaría cortaría el thru que está sonando bajo los dedos.
        self._rec_live = set()
        self._rec_skip = set()
        self._audition_note = None   # nota sonando por audición de patch
        self._nano_gesture_cc = None
        self._nano_gesture_ts = 0.0
        # Estado per-pista vigente: port/program/bank (cambia con eventos inline)
        self._track_routing = [{'port':None, 'program':None, 'bank':None, 'vol':None}
                                for _ in range(8)]
        # Sampler engine (mono shared)
        self._sampler = SamplerEngine()
        if _HAS_AUDIO:
            self._sampler.start()
            self._sampler.cache['__click_hi'] = _click_buf(1760)
            self._sampler.cache['__click_lo'] = _click_buf(880)
        self.click_on = False
        self._click_beat = None
        self.scout_cc = None
        self._sx_listen = None         # (pista, t_inicio, t_último) mientras captura SysEx
        self._chord_held = set()       # step input: notas sostenidas
        self._chord_orphans = set()    # notas de un acorde ya cerrado aún pulsadas
        self._chord_tick = 0           # tick donde se insertan
        self._chord_events = []        # refs a los eventos del acorde actual
        self._chord_t_start = 0.0      # perf_counter del primer note_on
        self._last_cc_ts = {}          # thinning de grabación CC: {cc_num: t}
        self._flash_label = ''         # mini-tooltip al cambiar samples/PC/Bank
        self._flash_ts = 0
        self._modal_capture_armed = False
        self._modal_captured_note = None
        self._modal_captured_ts = 0.0
        self._undo_stack = []          # snapshots para undo
        self._redo_stack = []
        self.UNDO_MAX = 50

    # ── MIDI ────────────────────────────────────────────────────────────────
    # ── Persistencia ────────────────────────────────────────────────────────
    def save_to(self, path):
        """Guarda el tema en path y lo convierte en el archivo actual."""
        with self._lock:
            self._known_to_recall()
            try:
                with open(path, 'w') as f:
                    json.dump(self.song, f, indent=2)
            except Exception as e:
                print(f"[SAVE ERROR] {e}")
                return False
            self.song_path = path
            self.dirty = False
            self._last_saved_ts = time.time()
        self._remember_last_song(path)
        print(f"[SAVE] {path}")
        self._warn_missing_programs()
        return True

    def _warn_missing_programs(self):
        with self._lock:
            self._flash_label = "SAVED"
            self._flash_ts = time.time()
            self._flash_dur, self._flash_warn = 1.5, False

    def save(self):
        """Cmd+S: al archivo actual, o pregunta dónde si es un tema nuevo."""
        if self.song_path:
            return self.save_to(self.song_path)
        return self.save_as()

    def export_mid(self):
        base = os.path.splitext(os.path.basename(self.song_path or 'song'))[0]
        path = _ask_export_path(base + '.mid')
        if not path:
            return False
        with self._lock:
            data = song_to_smf(self.song)
        with open(path, 'wb') as f:
            f.write(data)
        with self._lock:
            self._flash_label, self._flash_ts = "MIDI EXPORTED", time.time()
            self._flash_dur, self._flash_warn = 1.5, False
        return True

    def save_as(self):
        path = _ask_save_path(os.path.basename(self.song_path or '') or 'song.json')
        return self.save_to(path) if path else False

    def open_file(self, path=None):
        path = path or _ask_open_path()
        if not path:
            return False
        try:
            with open(path) as f:
                data = json.load(f)
        except Exception as e:
            print(f"[LOAD ERROR] {path}: {e}")
            return False
        self.load_from_dict(data)
        self.song_path = path
        self._remember_last_song(path)
        print(f"[LOAD] {path}")
        if self._out_list:
            self._resolve_track_outs()
        if self._outs:
            self.send_recall()
            self.send_sysex()
        return True

    def _remember_last_song(self, path):
        try:
            data = {}
            if os.path.exists(SETTINGS_FILE):
                with open(SETTINGS_FILE) as f:
                    data = json.load(f)
            data['LAST_SONG'] = path
            with open(SETTINGS_FILE, 'w') as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            print(f"[SETTINGS] error: {e}")

    def load(self):
        """Al arrancar: el último tema abierto/guardado; si no, el de sesión."""
        try:
            with open(SETTINGS_FILE) as f:
                last = json.load(f).get('LAST_SONG')
        except Exception:
            last = None
        if last and os.path.exists(last) and self.open_file(last):
            return
        if not os.path.exists(SONGS_FILE):
            return
        try:
            with open(SONGS_FILE) as f:
                self.load_from_dict(json.load(f))
            print(f"[LOAD] {SONGS_FILE}")
        except Exception as e:
            print(f"[LOAD ERROR] {e}")

    def load_from_dict(self, data):
        with self._lock:
            for k, v in data.items():
                self.song[k] = v
            self.song['last_loop'] = data.get('last_loop')
            self.dirty = False
        # El programa/banco vigente es estado de sesión: al cargar no debe
        # estampar nada, o la primera nota pisaría el patch que el usuario
        # tenga puesto a mano en el sinte. Se activa al tocar el fader.
        # En sampler sí se conserva: ahí program es qué sample, no un patch.
        with self._lock:
            for t in self.song['tracks']:
                if t.get('type', 'midi') != 'sampler':
                    t['current_program'] = None
                    t['current_bank'] = None
        self.apply_feel(self.song.get('feel', 'CLEAN'))

    def push_undo(self):
        """Guarda snapshot del estado actual para undo."""
        with self._lock:
            snap = copy.deepcopy(self.song)
            self._undo_stack.append(snap)
            if len(self._undo_stack) > self.UNDO_MAX:
                self._undo_stack.pop(0)
            self._redo_stack = []

    def undo(self):
        with self._lock:
            if not self._undo_stack:
                return
            self._redo_stack.append(copy.deepcopy(self.song))
            self.song = self._undo_stack.pop()
            self.dirty = True

    def redo(self):
        with self._lock:
            if not self._redo_stack:
                return
            self._undo_stack.append(copy.deepcopy(self.song))
            self.song = self._redo_stack.pop()
            self.dirty = True

    def new_song(self):
        with self._lock:
            for t in self.song['tracks']:
                t['events'] = []
                t['mute'] = False
                t['solo'] = False
                t.pop('sysex', None)
            self.song['locator_tick'] = 0
            self.song['cur_event'] = -1
            self.song['cur_field'] = 0
            self.song['cur_track'] = 0
            self.song['sel'] = None
            self.song['last_loop'] = None
            self.song['resolution'] = 16
            self.song['bpm'] = float(config.BPM)
            self.clipboard = None
            self.dirty = False
            self.song_path = None

    # ── SysEx: captura y envío de volcados de sonido por pista ──
    SX_IDLE = 1.5
    SX_TIMEOUT = 30.0

    def sysex_capture(self):
        """⌘Y: escucha el volcado para la pista actual; al Blofeld se lo pide."""
        with self._lock:
            ti = self.song['cur_track']
            t = self.song['tracks'][ti]
            self._sx_listen = [ti, time.time(), None]
            self._sx_flash("SYSEX LISTEN…")
        if (t.get('synth') or '').lower() == 'blofeld':
            out = self._track_out(t)
            if out:
                try: out.send_message(BLOFELD_SOUND_REQ)
                except Exception: pass
        threading.Thread(target=self._sx_watch, daemon=True).start()

    def _sx_capture(self, msg):
        with self._lock:
            sl = self._sx_listen
            if not sl:
                return
            t = self.song['tracks'][sl[0]]
            if sl[2] is None:
                t['sysex'] = []
            t['sysex'].append(bytes(msg).hex())
            sl[2] = time.time()
            self.dirty = True

    def _sx_watch(self):
        while True:
            time.sleep(0.1)
            with self._lock:
                sl = self._sx_listen
                if not sl:
                    return
                now = time.time()
                if sl[2] is not None and now - sl[2] > self.SX_IDLE:
                    t = self.song['tracks'][sl[0]]
                    n = sum(len(h) // 2 for h in t.get('sysex', []))
                    self._sx_listen = None
                    self._sx_flash(f"SYSEX T{sl[0]+1} · {n} BYTES")
                    _poke()
                    return
                if sl[2] is None and now - sl[1] > self.SX_TIMEOUT:
                    self._sx_listen = None
                    self._sx_flash("SYSEX: NOTHING RECEIVED", warn=True)
                    _poke()
                    return

    def _sx_flash(self, label, warn=False):
        self._flash_label, self._flash_ts = label, time.time()
        self._flash_dur, self._flash_warn = 2.0, warn

    def _track_out(self, t):
        port = t.get('port', 0)
        return self._outs[port] if port < len(self._outs) else None

    def _sx_jobs(self, ti=None):
        with self._lock:
            idxs = range(len(self.song['tracks'])) if ti is None else [ti]
            return [(self._track_out(self.song['tracks'][i]), list(self.song['tracks'][i].get('sysex') or []))
                    for i in idxs if self.song['tracks'][i].get('sysex')]

    def send_sysex(self, ti=None):
        """Reenvía los volcados guardados, espaciados a velocidad MIDI."""
        jobs = self._sx_jobs(ti)
        if not jobs:
            return 0
        def run():
            n = 0
            for out, msgs in jobs:
                for h in msgs:
                    data = list(bytes.fromhex(h))
                    try:
                        out and out.send_message(data)
                    except Exception as e:
                        print(f"[SYSEX] {e}")
                    n += len(data)
                    time.sleep(len(data) / getattr(config, 'SYSEX_BPS', 2500) + 0.02)
            with self._lock:
                self._sx_flash(f"SYSEX SENT · {n} BYTES")
            _poke()
        threading.Thread(target=run, daemon=True).start()
        return len(jobs)

    def _scout_remap(self, msg):
        """Knob scout del teclado → CC elegido en la tabla de referencia."""
        if (self.scout_cc is not None and (msg[0] & 0xF0) == 0xB0
                and msg[1] == getattr(config, 'SCOUT_SRC_CC', 21)):
            return [msg[0], self.scout_cc, msg[2]]
        return msg

    def toggle_click(self):
        with self._lock:
            self.click_on = not self.click_on
            self._click_beat = None

    def _do_click(self, cur_tick):
        if not self.click_on:
            return
        beat = cur_tick // TPQ
        if beat == self._click_beat:
            return
        if self._click_beat is None and cur_tick % TPQ > TPQ // 16:
            self._click_beat = beat
            return
        self._click_beat = beat
        accent = beat % self.song['time_sig'][0] == 0
        self._sampler.play('__click_hi' if accent else '__click_lo',
                           vel=110 if accent else 80, vol=int(getattr(config, 'CLICK_VOL', 90)))

    def toggle_loop(self):
        with self._lock:
            self.loop_on = not self.loop_on

    def set_loop_playback(self, from_bar, to_bar):
        """Activa loop entre from_bar..to_bar (TO exclusivo). Setea sel + loop_on."""
        with self._lock:
            bt = self._bar_ticks()
            lo = max(0, int(from_bar)-1) * bt
            hi = max(int(from_bar), int(to_bar)-1) * bt
            if hi <= lo:
                return
            self.song['sel'] = {'tick_start': lo, 'tick_end': hi, 'anchor': lo}
            self.song['last_loop'] = [int(from_bar), int(to_bar)]
            self.loop_on = True
            self.song['locator_tick'] = lo
            self._sync_event_from_locator()

    def open_midi(self):
        if not _HAS_RTMIDI:
            return
        # Outs
        self.refresh_outs()
        self._resolve_track_outs()
        # Teclado
        self._kb_in = self._open_input(config.MIDI_KB_PORT, self._on_keyboard, 'KB')
        # nanoKONTROL
        self._nk_in = self._open_input(config.NK_IN_PORT, self._on_nano, 'NANO')
        self._open_extra_inputs()
        self.send_recall()

    # Entradas que nunca se escuchan como música: controladores de la app y buses virtuales
    EXTRA_IN_SKIP = ('IAC', 'DAW')

    def _open_extra_inputs(self):
        for inp in self._extra_ins:
            try: inp.cancel_callback(); inp.close_port()
            except Exception: pass
        self._extra_ins = []
        skip = [config.MIDI_KB_PORT, config.NK_IN_PORT,
                getattr(config, 'LAUNCHPAD_PORT', '')] + list(self.EXTRA_IN_SKIP)
        for name in rtmidi.MidiIn().get_ports():
            if any(k and k in name for k in skip):
                continue
            inp = self._open_input(name, self._on_keyboard, 'IN+')
            if inp:
                self._extra_ins.append(inp)

    def refresh_outs(self):
        if _HAS_RTMIDI:
            try: self._out_list = rtmidi.MidiOut().get_ports()
            except Exception: pass
        return self._out_list

    def _full_out_name(self, name):
        if not name:
            return None
        if name in self._out_list:
            return name
        return next((p for p in self._out_list if name in p), None)

    def _out_index(self, name):
        """Abre bajo demanda el puerto `name` y devuelve su índice en _outs."""
        full = self._full_out_name(name)
        if full is None:
            return None
        if full not in self._out_by_name:
            self._outs.append(self._open_output(full, 'OUT'))
            self._out_by_name[full] = len(self._outs) - 1
        return self._out_by_name[full]

    def _resolve_track_outs(self):
        """Cada pista apunta a su salida por nombre; port = índice resuelto."""
        legacy = [config.MIDI_OUT_PORT, config.MIDI_OUT_PORT2]
        for t in self.song['tracks']:
            name = t.get('out_name') or legacy[min(1, max(0, int(t.get('port', 0))))]
            idx = self._out_index(name)
            t['out_name'] = self._full_out_name(name) or name
            if idx is not None:
                t['port'] = idx

    def _open_output(self, name, tag):
        out = rtmidi.MidiOut()
        ports = out.get_ports()
        for i, p in enumerate(ports):
            if name in p:
                try:
                    out.open_port(i)
                    print(f"[{tag}] abierto: {p}")
                    return out
                except Exception as e:
                    print(f"[{tag}] error: {e}")
        print(f"[{tag}] no encontrado: '{name}'")
        return None

    # ── Settings: cambio dinámico de puertos ────────────────────────────────
    PORT_SLOTS = [
        ('kb',        'MIDI_KB_PORT',   'KEYBOARD'),
        ('nano',      'NK_IN_PORT',     'CONTROLLER'),
    ]

    # Presets de feel: (wobble_ms, swing, fixed_len, machine_ppqn)
    FEEL_PRESETS = [
        ('CLEAN', 0.0, 0.50, False, 0),    # transparente: tick exacto, gate libre
        ('HW',    2.0, 0.58, True,  96),   # hardware seq: wobble + swing + len fijo
        ('MACHINE', 0.0, 0.50, False, 96), # MPC: rec cuantizado
    ]

    def _machine(self):
        return self.song.get('feel') == 'MACHINE'

    def _machine_ahead(self, tick):
        step = ticks_per_step(self.song['resolution'])
        return tick % step >= step / 2

    def _machine_tick(self, tick):
        step = ticks_per_step(self.song['resolution'])
        q = int(round(tick / step)) * step
        sel = self.song['sel']
        if self.loop_on and sel and q >= sel['tick_end']:
            q = sel['tick_start'] + (q - sel['tick_end'])
        return q

    def apply_feel(self, name):
        for n, wob, sw, fixed, ppqn in self.FEEL_PRESETS:
            if n != name:
                continue
            config.HW_FEEL = n != 'CLEAN'
            config.HW_WOBBLE_MS = wob
            config.HW_SWING_MPC = sw
            config.HW_FIXED_LEN = fixed
            config.MACHINE_PPQN = ppqn
            self.song['feel'] = n
            return

    def cycle_feel(self):
        names = [p[0] for p in self.FEEL_PRESETS]
        cur = self.song.get('feel', 'CLEAN')
        idx = names.index(cur) if cur in names else 0
        self.apply_feel(names[(idx + 1) % len(names)])

    def list_midi_ports(self):
        if not _HAS_RTMIDI:
            return {'in': [], 'out': []}
        return {
            'in': rtmidi.MidiIn().get_ports(),
            'out': rtmidi.MidiOut().get_ports(),
        }

    def get_settings_view(self):
        rows = [
            {'slot': slot, 'label': label,
             'value': getattr(config, attr, '') or '—'}
            for slot, attr, label in self.PORT_SLOTS
        ]
        rows.append({'slot': 'skin', 'label': 'SKIN',
                     'value': self.song.get('skin', 'modern').upper()})
        rows.append({'slot': 'feel', 'label': 'FEEL',
                     'value': self.song.get('feel', 'CLEAN')})
        return rows

    def cycle_port(self, slot):
        """Cicla al siguiente puerto disponible para ese slot."""
        ports_info = self.list_midi_ports()
        is_out = slot in ('midi_out', 'midi_out2')
        ports = ports_info['out'] if is_out else ports_info['in']
        if not ports:
            return
        attr = next(a for s, a, _ in self.PORT_SLOTS if s == slot)
        cur = getattr(config, attr, '')
        # Buscar índice actual
        idx = -1
        for i, p in enumerate(ports):
            if cur and cur in p:
                idx = i; break
        new_port = ports[(idx + 1) % len(ports)]
        setattr(config, attr, new_port)
        self._reopen_port(slot)
        self._persist_settings()

    def _reopen_port(self, slot):
        if slot == 'kb':
            if self._kb_in:
                try: self._kb_in.cancel_callback(); self._kb_in.close_port()
                except: pass
            self._kb_in = self._open_input(config.MIDI_KB_PORT, self._on_keyboard, 'KB')
            self._open_extra_inputs()
        elif slot == 'nano':
            if self._nk_in:
                try: self._nk_in.cancel_callback(); self._nk_in.close_port()
                except: pass
            self._nk_in = self._open_input(config.NK_IN_PORT, self._on_nano, 'NANO')
            self._open_extra_inputs()

    def _persist_settings(self):
        try:
            data = {}
            if os.path.exists(SETTINGS_FILE):
                with open(SETTINGS_FILE) as f:
                    data = json.load(f)
            for _, attr, _ in self.PORT_SLOTS:
                data[attr] = getattr(config, attr, '')
            with open(SETTINGS_FILE, 'w') as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            print(f"[SETTINGS] error: {e}")

    def _open_input(self, name, cb, tag):
        inp = rtmidi.MidiIn()
        inp.ignore_types(sysex=cb != self._on_keyboard, timing=True, active_sense=True)
        ports = inp.get_ports()
        for i, p in enumerate(ports):
            if name in p:
                try:
                    inp.open_port(i)
                    inp.set_callback(cb)
                    print(f"[{tag}] abierto: {p}")
                    return inp
                except Exception as e:
                    print(f"[{tag}] error: {e}")
        print(f"[{tag}] no encontrado: '{name}'")
        print(f"  Disponibles: {ports}")
        return None

    def _on_keyboard(self, event, _):
        msg = event[0]
        if msg and msg[0] == 0xF0:
            self._sx_capture(msg)
            return
        if msg and len(msg) >= 2 and (msg[0] & 0xF0) == 0xC0:
            with self._lock:
                self._mark_known(msg[0] & 0x0F, msg[1])
            return
        if msg and len(msg) >= 3 and (msg[0] & 0xF0) == 0xB0:
            bcc = getattr(config, 'BANK_SELECT_CC', 0)
            if msg[1] == (32 if bcc in (32, 'both') else 0):
                with self._lock:
                    self._mark_known(msg[0] & 0x0F, bank=msg[2])
        if not msg or len(msg) < 3:
            return
        msg = self._scout_remap(msg)
        status = msg[0] & 0xF0
        # MIDI thru SIEMPRE → oír lo que tocas
        self._thru(msg)
        is_on  = (status == 0x90 and msg[2] > 0)
        is_off = (status == 0x80) or (status == 0x90 and msg[2] == 0)
        is_cc  = (status == 0xB0)
        # ── Captura para campos de tipo NOTE en modales ──
        if self._modal_capture_armed and is_on:
            self._modal_captured_note = msg[1]
            self._modal_captured_ts = time.time()
            self._modal_capture_armed = False
            _poke()
            return
        if not self.recording:
            if self.running and (is_on or is_off):
                self._retro_note(msg[1], msg[2], is_on)
            return
        # ── CC events (modwheel, pedal, etc.) con thinning 50ms por CC# ──
        if is_cc:
            cc_num, val = msg[1], msg[2]
            now = time.perf_counter()
            if now - self._last_cc_ts.get(cc_num, 0) < 0.05:
                return
            self._last_cc_ts[cc_num] = now
            if self.running:
                tps = self._ticks_per_sec()
                elapsed = now - self._play_start_time
                cur_tick = self._play_start_tick + int(elapsed * tps)
                with self._lock:
                    ev = _new_cc(cur_tick, self.song['resolution'], cc_num, val)
                    self._insert_event(ev, advance=False)
            else:
                with self._lock:
                    lt = self.song['locator_tick']
                    evs = self.song['tracks'][self.song['cur_track']]['events']
                    same = next((e for e in evs if e.get('type') == 'cc'
                                 and e['tick'] == lt and e.get('cc') == cc_num), None)
                    if same:
                        same['val'] = val
                        self.song['cur_event'] = evs.index(same)
                        self.dirty = True
                    else:
                        self._insert_event(_new_cc(lt, self.song['resolution'], cc_num, val),
                                           advance=False)
            _poke()
            return
        note, vel = msg[1], msg[2]
        ch = msg[0] & 0x0F
        if is_on:
            if self.running:
                if not self._held_notes:
                    self.push_undo()
                tps = self._ticks_per_sec()
                now_t = time.perf_counter()
                elapsed = now_t - self._play_start_time
                cur_tick = self._play_start_tick + int(elapsed * tps)
                # Detectar acorde: si han pasado <50ms desde la primera mantenida,
                # compartir tick para que aparezca como acorde en el mismo step
                if not self._held_notes:
                    self._chord_anchor_tick = cur_tick
                    self._chord_anchor_t = now_t
                elif now_t - getattr(self, '_chord_anchor_t', 0) < 0.05:
                    cur_tick = self._chord_anchor_tick
                rec_tick, rec_vel = cur_tick, vel
                if self._machine():
                    rec_tick = self._machine_tick(cur_tick)
                # Igual que en step input: insertar ya, para verla al tocarla
                with self._lock:
                    ev = _new_note(rec_tick, self.song['resolution'], note, rec_vel)
                    self._apply_track_routing_to_note(ev, self.song['cur_track'])
                    self._rec_live.add(id(ev))
                    if rec_tick != cur_tick and self._machine_ahead(cur_tick):
                        self._rec_skip.add(id(ev))
                    self._insert_event(ev, advance=False)
                self._held_notes[(ch, note)] = {
                    'note': note, 'vel': vel, 'tick_on': cur_tick, 'ev': ev}
            else:
                # Step input: acorde solo si entra dentro de la ventana
                if self._chord_held and time.perf_counter() - self._chord_t_start > STEP_CHORD_WIN:
                    self._chord_orphans |= self._chord_held
                    self._chord_held = set()
                    self._close_step_chord()
                if not self._chord_held:
                    self.push_undo()
                with self._lock:
                    if not self._chord_held:
                        self._chord_tick = self.song['locator_tick']
                        self._chord_events = []
                        self._chord_t_start = time.perf_counter()
                    ev = _new_note(self._chord_tick, self.song['resolution'], note, vel)
                    self._apply_track_routing_to_note(ev, self.song['cur_track'])
                    self._insert_event(ev, advance=False)
                    self._chord_events.append(ev)
                self._chord_held.add(note)
            _poke()
        elif is_off:
            if self.running:
                held = self._held_notes.pop((ch, note), None)
                if held:
                    with self._lock:
                        self._finish_held(held, self._now_tick())
                    _poke()
            else:
                # Step input: soltar tecla
                if note in self._chord_orphans:
                    self._chord_orphans.discard(note)
                    return
                self._chord_held.discard(note)
                if not self._chord_held and self._chord_events:
                    self._close_step_chord()
                    _poke()

    def _close_step_chord(self):
        dur_sec = max(0.05, time.perf_counter() - self._chord_t_start)
        dur_ticks = int(dur_sec * self._ticks_per_sec())
        with self._lock:
            for ev in self._chord_events:
                ev['len_ticks'] = dur_ticks
            self.song['locator_tick'] += ticks_per_step(self.song['resolution'])
            self._sync_event_from_locator()
        self._chord_events = []

    def _thru(self, msg):
        """Reenvía mensaje. Si pista es sampler: dispara sample local en vez de MIDI."""
        if not msg: return
        ct = self.song['cur_track']
        track = self.song['tracks'][ct]
        # Sampler: dispara sample en note_on, ignora resto (no enviar MIDI)
        if track.get('type') == 'sampler':
            if (msg[0] & 0xF0) == 0x90 and len(msg) >= 3 and msg[2] > 0:
                samples = track.get('samples', [])
                if samples:
                    cur = max(0, min(len(samples)-1, track.get('current_program') or 0))
                    sdir = track.get('sample_dir', '')
                    path = os.path.join(sdir, samples[cur])
                    self._sampler.play(path, note=msg[1], vel=msg[2],
                                       vol=self._live_vol(track))
            return
        # MIDI thru estándar
        port = track['port']
        out = self._outs[port] if port < len(self._outs) else None
        if not out: return
        status = msg[0] & 0xF0
        new_status = status | (track['channel'] & 0x0F)
        try:
            out.send_message([new_status] + list(msg[1:]))
        except Exception:
            pass

    NANO_GESTURE_GAP = 0.5   # s sin mover controles = gesto nuevo

    def _nano_gesture_undo(self, cc):
        """Un paso de undo por gesto: al empezar a mover un control (tras una
        pausa, o al cambiar de control), no en cada CC del barrido."""
        now = time.perf_counter()
        new_gesture = (cc != self._nano_gesture_cc or
                       now - self._nano_gesture_ts > self.NANO_GESTURE_GAP)
        self._nano_gesture_cc = cc
        self._nano_gesture_ts = now
        if new_gesture:
            self.push_undo()

    def _on_nano(self, event, _):
        msg = event[0]
        if not msg or len(msg) < 3:
            return
        if msg[0] & 0xF0 != 0xB0:
            return
        cc, val = msg[1], msg[2]
        # Transport (botones del nano, val>0 = press)
        if val > 0:
            if cc == NK_PLAY: self.toggle_play(); _poke(); return
            if cc == NK_STOP: self.stop(); _poke(); return
            if cc == NK_REW:  self.rewind(); _poke(); return
            if cc == NK_FF:   self.fast_forward(); _poke(); return
        kb, fb = config.NK_KNOB_BASE, config.NK_FADER_BASE
        if (cc == getattr(config, 'NK_BPM_CC', 19) or kb <= cc < kb + 8
                or fb <= cc < fb + 8):
            self._nano_gesture_undo(cc)
        # BPM knob (CC 19)
        if cc == getattr(config, 'NK_BPM_CC', 19):
            with self._lock:
                self._apply_bpm(round(30 + (val / 127.0) * 210, 1))
                self.dirty = True
            _poke()
            return
        # Knobs (CC 11-18) → fields 0-7
        kbase = config.NK_KNOB_BASE
        if kbase <= cc < kbase + 8:
            knob_idx = cc - kbase
            with self._lock:
                self.song['cur_field'] = knob_idx
            self.edit_field(absolute=val)
            _poke()
            return
        # Faders 1-2 → current_program / current_bank de pista (con preview)
        fbase = config.NK_FADER_BASE
        if cc == fbase:
            self.set_track_current_program(val)
            if self._ui_shift:
                self._apply_track_routing('program')
            _poke()
            return
        if cc == fbase + 1:
            self.set_track_current_bank(val)
            if self._ui_shift:
                self._apply_track_routing('bank')
            _poke()
            return
        # Faders 3-8 → fields 8-13 (fader 3 = PROG, fader 4 = BANK)
        if fbase + 2 <= cc < fbase + 8:
            field_idx = 6 + (cc - fbase)
            with self._lock:
                self.song['cur_field'] = field_idx
            self.edit_field(absolute=val)
            _poke()

    # ── Navegación / cursor ─────────────────────────────────────────────────
    def select_track(self, t):
        with self._lock:
            if 0 <= t < 8:
                self.song['cur_track'] = t
                self._sync_event_from_locator()

    def set_track_port(self, port):
        with self._lock:
            t = self.song['tracks'][self.song['cur_track']]
            name = [config.MIDI_OUT_PORT, config.MIDI_OUT_PORT2][max(0, min(1, int(port)))]
            idx = self._out_index(name)
            if idx is not None:
                t['port'] = idx
                t['out_name'] = self._full_out_name(name)
            self.dirty = True

    def toggle_mute(self):
        with self._lock:
            t = self.song['tracks'][self.song['cur_track']]
            t['mute'] = not t.get('mute', False)
            self.dirty = True

    def toggle_solo(self):
        with self._lock:
            t = self.song['tracks'][self.song['cur_track']]
            t['solo'] = not t.get('solo', False)
            self.dirty = True

    def next_sample(self, delta=1):
        with self._lock:
            t = self.song['tracks'][self.song['cur_track']]
            if t.get('type') != 'sampler':
                return
            samples = t.get('samples', [])
            if not samples:
                return
            cur = t.get('current_program') or 0
            new_idx = max(0, min(len(samples)-1, cur + delta))
            if new_idx == cur:
                return
            t['current_program'] = new_idx
            self._flash_label = f"SMP {new_idx+1}/{len(samples)}  {samples[new_idx]}"
            self._flash_ts = time.time(); self._flash_dur, self._flash_warn = 1.5, False
        sdir = t.get('sample_dir', '')
        path = os.path.join(sdir, samples[new_idx])
        self._sampler.play(path, note=60, vel=100, vol=self._live_vol(t))

    def _vol_at(self, track, tick):
        """VOL vigente en tick (incluido): última nota con VOL fijado; si no, el VOL de pista."""
        v = int(track.get('vol', 127))
        for e in track['events']:
            if e['tick'] > tick:
                break
            if e.get('type') == 'note' and e.get('vol') is not None:
                v = int(e['vol'])
        return v

    def _live_vol(self, track):
        """VOL para tocar/previsualizar ahora: el que va sonando en play, si no el del locator."""
        if self.running:
            ti = self.song['tracks'].index(track)
            rv = self._track_routing[ti].get('vol')
            if rv is not None:
                return int(rv)
        return self._vol_at(track, self.song['locator_tick'])

    def _held_target_events(self):
        if self.running:
            return [h['ev'] for h in self._held_notes.values() if h.get('ev')]
        return list(self._chord_events) if self._chord_held else []

    def set_track_current_program(self, val):
        """Setea current_program de la pista (0-127). Sampler → preview;
        MIDI → envía PC inmediato para audicionar."""
        with self._lock:
            t = self.song['tracks'][self.song['cur_track']]
            ttype = t.get('type', 'midi')
            if ttype == 'sampler':
                samples = t.get('samples', [])
                if not samples:
                    return
                idx = max(0, min(len(samples)-1, int(val * (len(samples)-1) / 127)))
                # Arma el sample del teclado/notas nuevas. Con teclas mantenidas
                # cambia también el de esas notas.
                held = self._held_target_events()
                target = held[0] if held else None
                if idx == t.get('current_program') and not any(
                        e.get('program') != idx for e in held):
                    return
                t['current_program'] = idx
                for e in held:
                    e['program'] = idx
                    self.dirty = True
                self._flash_label = f"SMP {idx+1}/{len(samples)}  {samples[idx]}"
                self._flash_ts = time.time(); self._flash_dur, self._flash_warn = 1.5, False
                sdir = t.get('sample_dir', '')
                path = os.path.join(sdir, samples[idx])
                self._sampler.play(path,
                                    note=target['note'] if target else 60,
                                    vel=target['vel'] if target else 100,
                                    vol=self._live_vol(t) if target is None
                                        else (target.get('vol') if target.get('vol') is not None
                                              else self._vol_at(t, target['tick'])))
            else:
                v = max(0, min(127, int(val)))
                t['current_program'] = v
                self._flash_label = f"PROG {v}"
                self._flash_ts = time.time(); self._flash_dur, self._flash_warn = 1.5, False
                # Preview: enviar PC al synth
                ch = t['channel']
                port = t['port']
                out = self._outs[port] if port < len(self._outs) else None
                if out:
                    try: out.send_message([0xC0|ch, v])
                    except: pass
                    self._mark_known(ch, v, port=port)

    def set_track_current_bank(self, val):
        """Setea current_bank de la pista (0-127). Envía Bank MSB inmediato."""
        with self._lock:
            t = self.song['tracks'][self.song['cur_track']]
            v = max(0, min(127, int(val)))
            t['current_bank'] = v
            self._flash_label = f"BANK {v}"
            self._flash_ts = time.time(); self._flash_dur, self._flash_warn = 1.5, False
            if t.get('type', 'midi') == 'midi':
                ch = t['channel']
                port = t['port']
                out = self._outs[port] if port < len(self._outs) else None
                if out:
                    # El banco solo surte efecto si le sigue un PC: se reenvía el
                    # programa vigente (fader o panel del sinte), nunca un 0 inventado
                    ct = self.song['cur_track']
                    prog = t.get('current_program')
                    if prog is None:
                        prog = self._known[ct]['program']
                    try:
                        self._send_bank(out, ch, v)
                        if prog is not None:
                            out.send_message([0xC0|ch, int(prog)])
                    except: pass
                    self._mark_known(ch, prog, v, port)
                    if prog is None:
                        self._flash_label = f"BANK {v} · PICK PROG (FADER 1)"
                        self._flash_dur = 3.0

    def _mark_known(self, ch, program=None, bank=None, port=None):
        """Apunta el programa/banco vigente en las pistas MIDI de ese canal (y puerto)."""
        for i, t in enumerate(self.song['tracks']):
            if t.get('type', 'midi') != 'midi' or t['channel'] != ch:
                continue
            if port is not None and t['port'] != port:
                continue
            if program is not None:
                self._known[i]['program'] = int(program)
            if bank is not None:
                self._known[i]['bank'] = int(bank)

    def _known_to_recall(self):
        """Al guardar: lo último conocido pasa a ser el RECALL de cada pista."""
        for i, t in enumerate(self.song['tracks']):
            k = self._known[i]
            if t.get('type', 'midi') != 'midi' or k['program'] is None:
                continue
            t['recall_on'] = True
            t['recall_prog'] = k['program']
            if k['bank'] is not None:
                t['recall_bank'] = k['bank']

    def send_recall(self, ti=None):
        """Manda banco+programa fijados (RECALL) a las pistas MIDI que lo tengan."""
        sent = 0
        with self._lock:
            idxs = range(len(self.song['tracks'])) if ti is None else [ti]
            for i in idxs:
                t = self.song['tracks'][i]
                if t.get('type', 'midi') != 'midi' or not t.get('recall_on'):
                    continue
                port = t['port']
                out = self._outs[port] if port < len(self._outs) else None
                if not out:
                    continue
                ch = t['channel']
                prog = int(t.get('recall_prog') or 0)
                bank = t.get('recall_bank')
                try:
                    if bank is not None:
                        self._send_bank(out, ch, int(bank))
                    out.send_message([0xC0 | ch, prog])
                    sent += 1
                except Exception:
                    pass
                rt = self._track_routing[i]
                rt['program'] = prog
                if bank is not None:
                    rt['bank'] = int(bank)
                self._known[i]['program'] = prog
                if bank is not None:
                    self._known[i]['bank'] = int(bank)
            if ti is None:
                self._flash_label = f"RECALL {sent} TRACKS" if sent else "RECALL: NO TRACKS"
                self._flash_ts = time.time(); self._flash_dur, self._flash_warn = 1.5, False
        return sent

    def set_track_type(self, track_type, sample_dir=None, recall=None,
                       out_name=None, channel=None, vol=None):
        """Cambia tipo de pista. Si sampler + sample_dir → escanea samples."""
        with self._lock:
            t = self.song['tracks'][self.song['cur_track']]
            t['type'] = 'sampler' if track_type == 'sampler' else 'midi'
            if out_name:
                idx = self._out_index(out_name)
                if idx is not None:
                    t['out_name'] = self._full_out_name(out_name)
                    t['port'] = idx
            if channel is not None:
                t['channel'] = max(0, min(15, int(channel)))
            if vol is not None:
                t['vol'] = max(0, min(127, int(vol)))
            if sample_dir is not None:
                t['sample_dir'] = sample_dir
            # Escanear samples si es sampler
            if t['type'] == 'sampler' and t['sample_dir']:
                t['samples'] = self._scan_samples(t['sample_dir'])
            else:
                t['samples'] = []
            if recall is not None:
                on, prog, bank = recall
                t['recall_on'] = bool(on)
                t['recall_prog'] = max(0, min(127, int(prog)))
                t['recall_bank'] = max(0, min(127, int(bank)))
            self.dirty = True
        if recall is not None and recall[0]:
            self.send_recall(self.song['cur_track'])

    def _scan_samples(self, dir_path):
        """Lista archivos .wav/.aif/.aiff/.flac. Filtra ocultos y AppleDouble."""
        try:
            exts = ('.wav', '.aif', '.aiff', '.flac')
            files = [f for f in os.listdir(dir_path)
                     if f.lower().endswith(exts)
                     and not f.startswith('.')]
            return sorted(files)
        except Exception as e:
            print(f"[SCAN ERROR] {e}")
            return []

    def _sync_locator_from_event(self):
        ct = self.song['cur_track']
        evs = self.song['tracks'][ct]['events']
        if evs and 0 <= self.song['cur_event'] < len(evs):
            self.song['locator_tick'] = evs[self.song['cur_event']]['tick']

    def _sync_event_from_locator(self):
        """Selecciona el primer evento que cae en el step contenedor del locator
        (tolera eventos con tick intermedio grabados en real-time)."""
        ct = self.song['cur_track']
        evs = self.song['tracks'][ct]['events']
        res = self.song['resolution']
        tps = ticks_per_step(res)
        loc_step = self.song['locator_tick'] // tps
        for i, ev in enumerate(evs):
            if ev['tick'] // tps == loc_step and self._ev_visible(ev):
                if self.song['cur_event'] != i:
                    self.song['cur_event'] = i
                    self._clamp_cur_field()
                    self._preview_event(ev)
                return
        self.song['cur_event'] = -1

    def _clamp_cur_field(self):
        """Garantiza que cur_field apunta a un slot válido del ribbon actual."""
        ev = self._selected_event()
        if not ev:
            return
        fields = RIBBON_FIELDS.get(ev['type'], RIBBON_FIELDS['note'])
        valid = [i for i, (lbl, _) in enumerate(fields) if lbl]
        if valid and self.song['cur_field'] not in valid:
            self.song['cur_field'] = valid[0]

    def _sampler_play_note(self, track, ev, t0=None, vol=None):
        """Dispara sample(s) de la pista para el NOTE event. Soporta ratchet."""
        samples = track.get('samples', [])
        if not samples:
            return
        prog = ev.get('program') or 0
        prog = max(0, min(len(samples)-1, int(prog)))
        sdir = track.get('sample_dir', '')
        path = os.path.join(sdir, samples[prog])
        note = ev.get('note', 60)
        vel = ev.get('vel', 100)
        ratchet = max(1, int(ev.get('ratchet', 1)))
        rdiv = max(0.05, float(ev.get('rdiv', 1.0)))
        res = ev.get('res', 16)
        gate = max(0.05, min(0.99, ev.get('gate', 0.95)))
        if 'len_ticks' in ev and ev['len_ticks']:
            total_sec = ev['len_ticks'] / self._ticks_per_sec()
        else:
            len_ticks = ev.get('len_steps', 1) * ticks_per_step(res)
            total_sec = len_ticks / self._ticks_per_sec()
        hit_interval = (total_sec / ratchet) * rdiv
        # Cada hit suena gate% de su slot. Sin gate (=1.0), sample completo.
        hit_dur = (hit_interval * gate) if gate < 0.98 else None
        # Efectos sample por evento
        sk = dict(note=note, vel=vel, dur_sec=hit_dur,
                   vol=int(track.get('vol', 127)) if vol is None else int(vol),
                   reverse=bool(ev.get('sample_reverse', False)),
                   start=float(ev.get('sample_start', 0.0)),
                   attack_ms=int(ev.get('attack_ms', 0)),
                   release_ms=int(ev.get('release_ms', 0)))
        for r in range(ratchet):
            delay = r * hit_interval
            if delay == 0:
                self._sampler.play(path, **sk)
            elif t0 is not None:
                self._schedule(t0 + delay, self._sampler.play, path, **sk)
            else:
                threading.Timer(delay, self._sampler.play,
                                args=(path,), kwargs=dict(sk)).start()

    def _preview_event(self, ev):
        """Emite evento(s) para previsualizar (sin avance del playhead).
        Para NOTE: dispara todo el acorde del mismo step + aplica routing inline."""
        if not ev:
            return
        ct = self.song['cur_track']
        track = self.song['tracks'][ct]
        # Si la pista es sampler, dispara sample
        if track.get('type') == 'sampler' and ev.get('type') == 'note':
            tps = ticks_per_step(self.song['resolution'])
            step_t = ev['tick'] // tps
            chord = [e for e in track['events']
                     if e.get('type') == 'note' and e['tick'] // tps == step_t]
            for cev in chord:
                self._sampler_play_note(track, cev, vol=(cev['vol'] if cev.get('vol') is not None
                                                         else self._vol_at(track, cev['tick'])))
            return
        ch = track['channel']
        port = track['port']
        out = self._outs[port] if port < len(self._outs) else None
        if not out:
            return
        t = ev.get('type', 'note')
        try:
            if t == 'note':
                # Routing inline antes de la nota
                bk = ev.get('bank')
                if bk is not None:
                    self._send_bank(out, ch, bk)
                pg = ev.get('program')
                if pg is not None:
                    out.send_message([0xC0 | ch, pg])
                vl = self._track_vol(track, ev)
                if vl is not None:
                    out.send_message([0xB0 | ch, 7, int(vl)])
                # Disparar TODAS las notas del mismo step (acorde)
                tps = ticks_per_step(self.song['resolution'])
                step_t = ev['tick'] // tps
                chord = [e for e in self.song['tracks'][ct]['events']
                         if e.get('type') == 'note' and e['tick'] // tps == step_t]
                for cev in chord:
                    out.send_message([0x90 | ch, cev['note'], cev['vel']])
                    threading.Timer(0.30, self._note_off,
                                    args=(out, ch, cev['note'])).start()
            elif t == 'cc':
                out.send_message([0xB0 | ch, ev['cc'], ev['val']])
            elif t == 'prog':
                out.send_message([0xC0 | ch, ev['program']])
            elif t == 'bank':
                self._send_bank(out, ch, ev['msb'])
        except Exception:
            pass

    def nav_event_in_step(self, direction):
        """Cicla cur_event entre eventos del mismo step (para editar uno u otro)."""
        with self._lock:
            ct = self.song['cur_track']
            evs = self.song['tracks'][ct]['events']
            if not evs or self.song['cur_event'] < 0:
                return
            tps = ticks_per_step(self.song['resolution'])
            cur = self.song['cur_event']
            cur_step = evs[cur]['tick'] // tps
            same = [i for i, ev in enumerate(evs)
                    if ev['tick'] // tps == cur_step and self._ev_visible(ev)]
            if len(same) <= 1 or cur not in same:
                return
            idx = same.index(cur)
            d = 1 if direction == 'next' else -1
            self.song['cur_event'] = same[(idx + d) % len(same)]
            self._clamp_cur_field()
        self._preview_event(self._selected_event())

    def nav_event(self, direction):
        with self._lock:
            ct = self.song['cur_track']
            evs = self.song['tracks'][ct]['events']
            if not evs:
                return
            cur = self.song['cur_event']
            tick = self.song['locator_tick']
            if cur < 0:
                # Sin selección: encontrar evento más cercano al locator
                if direction == 'up':
                    # primer evento con tick < locator
                    cur = -1
                    for i in range(len(evs) - 1, -1, -1):
                        if evs[i]['tick'] < tick:
                            cur = i; break
                    if cur < 0:
                        cur = 0
                else:  # down
                    cur = len(evs) - 1
                    for i, ev in enumerate(evs):
                        if ev['tick'] > tick:
                            cur = i; break
            else:
                if direction == 'up':
                    cur = max(0, cur - 1)
                elif direction == 'down':
                    cur = min(len(evs) - 1, cur + 1)
            self.song['cur_event'] = cur
            self._clamp_cur_field()
            self._sync_locator_from_event()
        self._preview_event(self._selected_event())

    def nav_field(self, direction):
        with self._lock:
            d = -1 if direction == 'prev' else 1
            ev = self._selected_event()
            t = ev['type'] if ev else 'note'
            fields = RIBBON_FIELDS.get(t, RIBBON_FIELDS['note'])
            valid = [i for i, (lbl, _) in enumerate(fields) if lbl]
            if not valid:
                return
            cur = self.song['cur_field']
            if cur not in valid:
                self.song['cur_field'] = valid[0] if d > 0 else valid[-1]
                return
            idx = valid.index(cur)
            self.song['cur_field'] = valid[(idx + d) % len(valid)]

    EV_FILTERS = ['all', 'note', 'cc']

    def _ev_visible(self, ev):
        f = self.ev_filter
        if f == 'all':
            return True
        return (ev.get('type') == 'cc') == (f == 'cc')

    def cycle_ev_filter(self):
        with self._lock:
            i = self.EV_FILTERS.index(self.ev_filter)
            self.ev_filter = self.EV_FILTERS[(i + 1) % len(self.EV_FILTERS)]
            self._flash_label = {'all': 'VIEW: ALL', 'note': 'VIEW: NOTES',
                                 'cc': 'VIEW: CC'}[self.ev_filter]
            self._flash_ts = time.time(); self._flash_dur, self._flash_warn = 1.5, False
            evs = self.song['tracks'][self.song['cur_track']]['events']
            tps = ticks_per_step(self.song['resolution'])
            loc_step = self.song['locator_tick'] // tps
            self.song['cur_event'] = next(
                (i for i, ev in enumerate(evs)
                 if ev['tick'] // tps == loc_step and self._ev_visible(ev)), -1)
            self._clamp_cur_field()

    RETRO_MAX = 4000

    def _now_tick(self):
        tps = self._ticks_per_sec()
        return self._play_start_tick + int((time.perf_counter() - self._play_start_time) * tps)

    def _finish_held(self, held, cur_tick):
        """Cierra una nota grabada en tiempo real. Si se soltó tras volver
        al inicio del loop, la duración cuenta la vuelta."""
        dur = cur_tick - held['tick_on']
        sel = self.song['sel']
        if dur <= 0 and self.loop_on and sel:
            dur = (sel['tick_end'] - held['tick_on']) + (cur_tick - sel['tick_start'])
        ev = held['ev']
        ev['len_ticks'] = max(1, dur)
        self._rec_live.discard(id(ev))

    def _retro_note(self, note, vel, is_on):
        tick = self._now_tick()
        if is_on:
            lap = self._lap
            sel = self.song['sel']
            if self.loop_on and sel and tick >= sel['tick_end']:
                tick -= sel['tick_end'] - sel['tick_start']   # aún no se procesó la vuelta
                lap += 1
            self._retro_buf.append({'note': note, 'vel': vel, 'tick': tick,
                                    't': time.perf_counter(), 'len': None, 'lap': lap})
            del self._retro_buf[:-self.RETRO_MAX]
            return
        for e in reversed(self._retro_buf):
            if e['note'] == note and e['len'] is None:
                e['len'] = tick - e['tick']
                break

    def _retro_window(self):
        """Con loop: solo la última vuelta. Sin loop: todo desde el play."""
        sel = self.song['sel']
        if not (self.loop_on and sel):
            return list(self._retro_buf), None
        lo, hi = sel['tick_start'], sel['tick_end']
        span = hi - lo
        end_t = time.perf_counter() if self.running else (self._retro_stop_t or time.perf_counter())
        start_t = end_t - span / self._ticks_per_sec()
        return [e for e in self._retro_buf if e['t'] >= start_t], (lo, span)

    def retro_capture(self):
        with self._lock:
            evs, wrap = self._retro_window()
            if not evs:
                self._flash_label = "RETRO: NOTHING TO CAPTURE"
                self._flash_ts = time.time(); self._flash_dur, self._flash_warn = 1.5, False
                return
            res = self.song['resolution']
            ct = self.song['cur_track']
            tps = ticks_per_step(res)
            for e in evs:
                tick = e['tick']
                if wrap:
                    lo, span = wrap
                    tick = lo + (tick - lo) % span
                ev = _new_note(max(0, tick), res, e['note'], e['vel'])
                ln = e['len']
                if ln is not None:
                    if wrap and ln <= 0:
                        ln += wrap[1]
                    ev['len_ticks'] = max(1, ln)
                else:
                    ev['len_ticks'] = tps
                self._apply_track_routing_to_note(ev, ct)
                self._insert_event(ev, advance=False)
            self._retro_buf.clear()
            self.dirty = True
            self._flash_label = f"T{ct+1} ● RETRO {len(evs)} NOTES"
            self._flash_ts = time.time(); self._flash_dur, self._flash_warn = 1.5, False

    def retro_capture_laps(self):
        """Con loop: coloca cada vuelta tocada una detrás de otra (vuelta 1 en
        el loop, vuelta 2 justo después…). Abre hueco desplazando lo que hubiera
        detrás y rellena el resto de pistas repitiendo el loop."""
        with self._lock:
            sel = self.song['sel']
            if not (self.loop_on and sel) or not self._retro_buf:
                self._flash_label = ("RETRO LAPS: TURN ON A LOOP" if not (self.loop_on and sel)
                                     else "RETRO: NOTHING TO CAPTURE")
                self._flash_ts = time.time(); self._flash_dur, self._flash_warn = 1.5, False
                return
            lo, hi = sel['tick_start'], sel['tick_end']
            span = hi - lo
            evs = list(self._retro_buf)
            print(f"[RETRO LAPS] buf={len(evs)} laps={sorted(set(e.get('lap') for e in evs))} sel={lo}-{hi}")
            first = min(e['lap'] for e in evs)
            n = max(e['lap'] for e in evs) - first + 1
            extra = (n - 1) * span
            tracks = self.song['tracks']
            if extra:
                for tr in tracks:
                    for e in tr['events']:
                        if e['tick'] >= hi:
                            e['tick'] += extra
                    loop_evs = [e for e in tr['events'] if lo <= e['tick'] < hi]
                    for k in range(1, n):
                        for e in loop_evs:
                            ne = copy.deepcopy(e); ne['tick'] = e['tick'] + k * span
                            tr['events'].append(ne)
                    tr['events'].sort(key=lambda e: e['tick'])
            res = self.song['resolution']
            ct = self.song['cur_track']
            tps = ticks_per_step(res)
            for e in evs:
                tick = lo + (e['lap'] - first) * span + (e['tick'] - lo) % span
                ev = _new_note(tick, res, e['note'], e['vel'])
                ln = e['len']
                if ln is not None and ln <= 0:
                    ln += span
                ev['len_ticks'] = max(1, ln) if ln is not None else tps
                self._apply_track_routing_to_note(ev, ct)
                self._insert_event(ev, advance=False)
            sel['tick_end'] = hi + extra
            self._retro_buf.clear()
            self.dirty = True
            bars = (hi + extra - lo) // max(1, self._bar_ticks())
            self._flash_label = f"T{ct+1} ● RETRO {n} LAPS → {bars} BARS"
            self._flash_ts = time.time(); self._flash_dur, self._flash_warn = 2.5, False

    def toggle_record(self):
        with self._lock:
            self.recording = not self.recording
            print(f"[REC] {'ON' if self.recording else 'OFF'}")

    def toggle_view(self):
        with self._lock:
            self.song['view'] = 'macro' if self.song.get('view', 'micro') == 'micro' else 'micro'

    SKINS = ['modern', 'qx3']
    def cycle_skin(self):
        with self._lock:
            cur = self.song.get('skin', 'modern')
            try: idx = self.SKINS.index(cur)
            except ValueError: idx = 0
            self.song['skin'] = self.SKINS[(idx + 1) % len(self.SKINS)]

    # ── Transport ───────────────────────────────────────────────────────────
    def play(self):
        with self._lock:
            if self.running:
                return
            self.running = True
            self._play_gen += 1
            self._click_beat = None
            self._play_start_tick = self.song['locator_tick']
            self._play_start_time = time.perf_counter()
            self._last_emit_tick = [self._play_start_tick - 1
                                     for _ in self.song['tracks']]
            self._held_notes.clear()
            self._rec_live.clear()
            self._rec_skip.clear()
            self._retro_buf.clear()
            self._lap = 0
        threading.Thread(target=self._play_loop, daemon=True).start()

    def toggle_play(self):
        if self.running:
            self.stop()
        else:
            self.play()

    def stop(self):
        import traceback
        print("[STOP] desde: " + " <- ".join(f"{f.name}:{f.lineno}" for f in traceback.extract_stack()[-4:-1]))
        with self._lock:
            if self.running and self._held_notes:
                now = self._now_tick()
                for held in self._held_notes.values():
                    self._finish_held(held, now)
                self._held_notes.clear()
            self.running = False
            self._retro_stop_t = time.perf_counter()
        # All notes off en todos los canales y outs
        for out in self._outs:
            if not out: continue
            for ch in range(16):
                try:
                    out.send_message([0xB0 | ch, 123, 0])
                except Exception:
                    pass

    def rewind(self):
        with self._lock:
            self.song['locator_tick'] = 0
            self._sync_event_from_locator()
            # Reset routing per-pista (próximos NOTE re-aplican sus cambios)
            self._track_routing = [{'port':None, 'program':None, 'bank':None, 'vol':None}
                                    for _ in range(8)]
            if self.running:
                self._play_start_tick = 0
                self._play_start_time = time.perf_counter()
                self._last_emit_tick = [-1 for _ in self.song['tracks']]

    def fast_forward(self):
        with self._lock:
            self.song['locator_tick'] += self._bar_ticks()
            self._sync_event_from_locator()

    def _bar_ticks(self):
        # Un bar dura siempre lo mismo: TPQ * num_beats (independiente de res)
        return TPQ * self.song['time_sig'][0]

    def extend_selection(self, direction, granularity='step'):
        """Selección con anchor fijo: el locator es el extremo móvil.
        sel = [min(anchor, locator), max(anchor, locator)] + step en cada extremo.
        Si el locator está fuera de la sel actual, reancla (evita saltos raros)."""
        with self._lock:
            step = ticks_per_step(self.song['resolution'])
            delta = self._bar_ticks() if granularity == 'bar' else step
            cur = self.song['locator_tick']
            new_cur = max(0, cur - delta) if direction == 'up' else cur + delta
            sel = self.song.get('sel')
            # Conservar anchor SOLO si el locator está dentro de la sel actual
            if sel and 'anchor' in sel and sel['tick_start'] <= cur < sel['tick_end']:
                anchor = sel['anchor']
            else:
                anchor = cur
            snap = lambda t: (t // step) * step
            lo = snap(min(anchor, new_cur))
            hi = snap(max(anchor, new_cur)) + step
            self.song['sel'] = {'tick_start': lo, 'tick_end': hi, 'anchor': anchor}
            self.song['locator_tick'] = new_cur
            self._sync_event_from_locator()

    def clear_selection(self):
        with self._lock:
            self.song['sel'] = None

    def set_bpm(self, bpm):
        with self._lock:
            self._apply_bpm(max(20.0, min(300.0, float(bpm))))

    def _apply_bpm(self, bpm):
        if self.running:
            tick = self._tick_at(time.perf_counter())
            self._play_start_time = self._time_at(tick)
            self._play_start_tick = tick
        self.song['bpm'] = bpm

    def quantize(self, all_tracks=False):
        """Snap eventos al grid de la resolución actual. Sobre selección si hay,
        si no sobre el bar actual."""
        with self._lock:
            step = ticks_per_step(self.song['resolution'])
            lo, hi = self._sel_range()
            tracks = self.song['tracks'] if all_tracks else [self.song['tracks'][self.song['cur_track']]]
            sel = self.song['sel']
            wrap = self.loop_on and sel is not None and (lo, hi) == (sel['tick_start'], sel['tick_end'])
            for tr in tracks:
                for e in tr['events']:
                    if lo <= e['tick'] < hi:
                        q = int(round(e['tick'] / step)) * step
                        e['tick'] = lo + (q - hi) if wrap and q >= hi else q
                tr['events'] = _dedupe_notes(tr['events'])
            self.dirty = True

    def goto_bar(self, bar):
        with self._lock:
            bar = max(0, int(bar) - 1)
            self.song['locator_tick'] = bar * self._bar_ticks()
            self._sync_event_from_locator()

    def _range_bounds(self, from_bar=None, to_bar=None,
                       tick_start=None, tick_end=None):
        """Calcula (lo, hi) en ticks. tick_start/end tienen prioridad sobre bars."""
        if tick_start is not None and tick_end is not None:
            return int(tick_start), int(tick_end)
        bt = self._bar_ticks()
        lo = max(0, int(from_bar)-1) * bt
        hi = max(int(from_bar), int(to_bar)-1) * bt
        return lo, hi

    def copy_range(self, from_bar=1, to_bar=2, from_track=1, to_track=1,
                    times=1, mode='merge', tick_start=None, tick_end=None,
                    dest_bar=None, dest_step=None):
        """TIMES = N copias. Destino = DEST BAR/STEP, o justo tras el rango."""
        with self._lock:
            lo, hi = self._range_bounds(from_bar, to_bar, tick_start, tick_end)
            span = hi - lo
            if span <= 0:
                return
            src_t = max(0, min(7, int(from_track)-1))
            dst_t = max(0, min(7, int(to_track)-1))
            base_tick = hi
            if dest_bar is not None:
                base_tick = (max(1, int(dest_bar)) - 1) * self._bar_ticks()
                if dest_step is not None:
                    base_tick += (max(1, int(dest_step)) - 1) * ticks_per_step(self.song['resolution'])
            src_evs = self.song['tracks'][src_t]['events']
            to_copy = [dict(e) for e in src_evs if lo <= e['tick'] < hi]
            n_copies = max(1, int(times))
            if mode == 'replace':
                total = span * n_copies
                dst = self.song['tracks'][dst_t]
                dst['events'] = [e for e in dst['events']
                                  if not (base_tick <= e['tick'] < base_tick + total)]
            for n in range(n_copies):
                offset = base_tick + n * span - lo
                for e in to_copy:
                    ne = dict(e); ne['tick'] = e['tick'] + offset
                    self._insert_sorted(dst_t, ne)
            self.dirty = True

    def loop_range(self, from_bar=1, to_bar=2, times=2, mode='merge',
                    tick_start=None, tick_end=None, track_idx=None):
        """TIMES = total de instancias resultantes (incluye original)."""
        with self._lock:
            lo, hi = self._range_bounds(from_bar, to_bar, tick_start, tick_end)
            span = hi - lo
            if span <= 0:
                return
            extra = max(0, int(times) - 1)
            if extra == 0:
                return
            tracks = self.song['tracks']
            if track_idx and int(track_idx) > 0:
                tracks = [tracks[max(0, min(7, int(track_idx) - 1))]]
            for tr in tracks:
                to_copy = [dict(e) for e in tr['events'] if lo <= e['tick'] < hi]
                if mode == 'replace':
                    dst_end = hi + extra * span
                    tr['events'] = [e for e in tr['events']
                                    if not (hi <= e['tick'] < dst_end)]
                for n in range(1, extra + 1):
                    for e in to_copy:
                        ne = dict(e); ne['tick'] = e['tick'] + n * span
                        i = 0
                        while i < len(tr['events']) and tr['events'][i]['tick'] <= ne['tick']:
                            i += 1
                        tr['events'].insert(i, ne)
            self.dirty = True

    def transform_range(self, op, from_bar=1, to_bar=2, track_idx=None,
                         tick_start=None, tick_end=None, **params):
        """Transforma eventos en rango. Acepta bars o ticks directos."""
        with self._lock:
            lo, hi = self._range_bounds(from_bar, to_bar, tick_start, tick_end)
            if hi <= lo:
                return
            span = hi - lo
            if track_idx is None or int(track_idx) == 0:
                tracks = self.song['tracks']
            else:
                tracks = [self.song['tracks'][max(0, min(7, int(track_idx)-1))]]
            for tr in tracks:
                self._apply_transform(tr, op, lo, hi, span, params)
            self.dirty = True

    def _apply_transform(self, tr, op, lo, hi, span, params):
        evs_in_range = [(i, e) for i, e in enumerate(tr['events']) if lo <= e['tick'] < hi]
        if not evs_in_range:
            return
        if op == 'reverse':
            for _, ev in evs_in_range:
                ln = int(ev.get('len_ticks', 1)) if ev.get('type') == 'note' else 0
                ev['tick'] = max(lo, lo + hi - ev['tick'] - max(1, ln))
            tr['events'].sort(key=lambda e: e['tick'])
        elif op == 'stretch':
            factor = float(params.get('factor', 1.0))
            if factor <= 0: return
            for _, ev in evs_in_range:
                rel = ev['tick'] - lo
                ev['tick'] = lo + int(rel * factor)
            tr['events'].sort(key=lambda e: e['tick'])
        elif op == 'shift':
            shift_ticks = int(params.get('shift_ticks', 0))
            for _, ev in evs_in_range:
                ev['tick'] = max(0, ev['tick'] + shift_ticks)
            tr['events'].sort(key=lambda e: e['tick'])
        elif op == 'vel_ramp':
            vfrom = int(params.get('from_vel', 30))
            vto = int(params.get('to_vel', 120))
            notes = [e for _, e in evs_in_range if e.get('type') == 'note']
            if not notes: return
            for ev in notes:
                t01 = (ev['tick'] - lo) / max(1, span)
                ev['vel'] = max(1, min(127, int(vfrom + (vto - vfrom) * t01)))
        elif op == 'humanize':
            t_amt = int(params.get('timing_ticks', 0))
            v_amt = int(params.get('vel_amount', 0))
            for _, ev in evs_in_range:
                if t_amt > 0:
                    ev['tick'] = max(0, ev['tick'] + random.randint(-t_amt, t_amt))
                if v_amt > 0 and ev.get('type') == 'note':
                    ev['vel'] = max(1, min(127, ev['vel'] + random.randint(-v_amt, v_amt)))
            tr['events'].sort(key=lambda e: e['tick'])
        elif op == 'scale_quantize':
            root = int(params.get('root', 0))   # 0..11 (C..B)
            scale = params.get('scale', 'major')
            sc = SCALES.get(scale, SCALES['major'])
            for _, ev in evs_in_range:
                if ev.get('type') != 'note': continue
                rel = (ev['note'] - root) % 12
                # Encontrar el grado más cercano de la escala
                best = min(sc, key=lambda g: min(abs(g - rel), 12 - abs(g - rel)))
                ev['note'] = ev['note'] - rel + best
        elif op == 'thin':
            pct = max(0, min(100, int(params.get('percent', 30))))
            keep = []
            for i, ev in enumerate(tr['events']):
                in_r = lo <= ev['tick'] < hi
                if in_r and random.randint(0, 99) < pct:
                    continue
                keep.append(ev)
            tr['events'] = keep
        elif op == 'double_oct':
            offset = 12 if params.get('direction', 'up') == 'up' else -12
            new_notes = []
            for _, ev in evs_in_range:
                if ev.get('type') != 'note': continue
                ne = dict(ev)
                ne['note'] = max(0, min(127, ev['note'] + offset))
                new_notes.append(ne)
            for ne in new_notes:
                i = 0
                while i < len(tr['events']) and tr['events'][i]['tick'] <= ne['tick']:
                    i += 1
                tr['events'].insert(i, ne)
        elif op == 'set_length':
            steps = max(1, int(params.get('length_steps', 1)))
            for _, ev in evs_in_range:
                if ev.get('type') == 'note':
                    ev['len_steps'] = steps
                    ev.pop('len_ticks', None)
        elif op == 'legato':
            notes = sorted([e for _, e in evs_in_range if e.get('type') == 'note'],
                           key=lambda x: x['tick'])
            for i, ev in enumerate(notes):
                next_t = notes[i+1]['tick'] if i+1 < len(notes) else hi
                gap = max(1, next_t - ev['tick'])
                ev['len_ticks'] = gap
        elif op == 'gate_scale':
            factor = float(params.get('factor', 1.0))
            for _, ev in evs_in_range:
                if ev.get('type') == 'note':
                    ev['gate'] = max(0.05, min(0.99, ev.get('gate', 0.95) * factor))
        elif op == 'reverse_sample':
            on = params.get('reverse_on', True)
            for _, ev in evs_in_range:
                if ev.get('type') == 'note':
                    ev['sample_reverse'] = bool(on)
        elif op == 'sample_start':
            val = max(0.0, min(0.95, float(params.get('start_pct', 0)) / 100.0))
            for _, ev in evs_in_range:
                if ev.get('type') == 'note':
                    ev['sample_start'] = val
        elif op == 'attack':
            ms = max(0, min(2000, int(params.get('attack_ms', 0))))
            for _, ev in evs_in_range:
                if ev.get('type') == 'note':
                    ev['attack_ms'] = ms
        elif op == 'release':
            ms = max(0, min(2000, int(params.get('release_ms', 0))))
            for _, ev in evs_in_range:
                if ev.get('type') == 'note':
                    ev['release_ms'] = ms
        elif op == 'rand_vel':
            lo_v = max(1, min(127, int(params.get('from_vel', 30))))
            hi_v = max(1, min(127, int(params.get('to_vel', 120))))
            if lo_v > hi_v:
                lo_v, hi_v = hi_v, lo_v
            for _, ev in evs_in_range:
                if ev.get('type') == 'note':
                    ev['vel'] = random.randint(lo_v, hi_v)
        elif op == 'rand_note':
            spread = max(1, min(24, int(params.get('note_range', 7))))
            root = int(params.get('root', 0))
            sc = SCALES.get(params.get('scale', 'chromatic'), SCALES['chromatic'])
            for _, ev in evs_in_range:
                if ev.get('type') != 'note':
                    continue
                n = ev['note'] + random.randint(-spread, spread)
                rel = (n - root) % 12
                best = min(sc, key=lambda g: min(abs(g - rel), 12 - abs(g - rel)))
                ev['note'] = max(0, min(127, n - rel + best))
        elif op == 'rand_len':
            lo_l = max(1, min(16, int(params.get('len_min', 1))))
            hi_l = max(1, min(16, int(params.get('len_max', 4))))
            if lo_l > hi_l:
                lo_l, hi_l = hi_l, lo_l
            for _, ev in evs_in_range:
                if ev.get('type') == 'note':
                    ev['len_steps'] = random.randint(lo_l, hi_l)
                    ev.pop('len_ticks', None)
        elif op == 'rand_ratchet':
            mx = max(2, min(8, int(params.get('rtch_max', 4))))
            for _, ev in evs_in_range:
                if ev.get('type') == 'note':
                    ev['ratchet'] = random.randint(1, mx)
        elif op == 'rand_sample':
            n = len(tr.get('samples', []))
            if n > 1:
                for _, ev in evs_in_range:
                    if ev.get('type') == 'note':
                        ev['program'] = random.randrange(n)
        elif op == 'shuffle':
            # Permuta pasos enteros (acordes intactos); las posiciones no cambian
            groups = {}
            for _, e in evs_in_range:
                if e.get('type') == 'note':
                    groups.setdefault(e['tick'], []).append(e)
            ticks = list(groups)
            dest = ticks[:]
            random.shuffle(dest)
            for src, dst in zip(ticks, dest):
                for e in groups[src]:
                    e['tick'] = dst
            tr['events'].sort(key=lambda e: e['tick'])
        elif op == 'chop':
            # Cada nota: hit corto + espacio antes de la siguiente.
            g = max(0.05, min(0.99, float(params.get('chop_gate', 0.30))))
            steps = max(1, min(16, int(params.get('chop_steps', 2))))
            for _, ev in evs_in_range:
                if ev.get('type') == 'note':
                    ev['gate'] = g
                    ev['ratchet'] = 1
                    ev['len_steps'] = steps
                    ev.pop('len_ticks', None)

    def transform_move(self, from_bar=1, to_bar=2, src_track=1, dst_track=2,
                        tick_start=None, tick_end=None):
        with self._lock:
            lo, hi = self._range_bounds(from_bar, to_bar, tick_start, tick_end)
            src_t = max(0, min(7, int(src_track)-1))
            dst_t = max(0, min(7, int(dst_track)-1))
            src = self.song['tracks'][src_t]
            dst = self.song['tracks'][dst_t]
            move = [e for e in src['events'] if lo <= e['tick'] < hi]
            src['events'] = [e for e in src['events'] if not (lo <= e['tick'] < hi)]
            for ev in move:
                self._insert_sorted(dst_t, ev)
            self.dirty = True

    def erase_range(self, from_bar=1, to_bar=2, track_idx=None,
                    event_type='all', note_lo=0, note_hi=127, cc_num=-1,
                    tick_start=None, tick_end=None):
        """Borra eventos en rango. Acepta bars o ticks directos."""
        with self._lock:
            lo, hi = self._range_bounds(from_bar, to_bar, tick_start, tick_end)
            if track_idx is None:
                tracks = self.song['tracks']
            else:
                tracks = [self.song['tracks'][max(0, min(7, int(track_idx)-1))]]
            for tr in tracks:
                kept = []
                for e in tr['events']:
                    if not (lo <= e['tick'] < hi):
                        kept.append(e); continue
                    t = e.get('type', 'note')
                    # Filtro por tipo
                    if event_type not in ('all', t):
                        kept.append(e); continue
                    # Filtro extra
                    if t == 'note':
                        n = e.get('note', 0)
                        if not (note_lo <= n <= note_hi):
                            kept.append(e); continue
                    elif t == 'cc' and cc_num >= 0 and e.get('cc') != cc_num:
                        kept.append(e); continue
                    # Borrar (no añadir a kept)
                tr['events'] = kept
            self.dirty = True

    # ── Playback loop ───────────────────────────────────────────────────────
    def _ticks_per_sec(self):
        return self.song['bpm'] * TPQ / 60.0

    SPIN_SEC = 0.0015
    MAX_SLEEP = 0.005
    POKE_SEC = 0.016

    def _tick_at(self, t):
        return self._play_start_tick + int(
            (t - self._play_start_time) * self._ticks_per_sec() + 1e-6)

    def _time_at(self, tick):
        return self._play_start_time + (tick - self._play_start_tick) / self._ticks_per_sec()

    def _eff_tick(self, tick):
        ppqn = getattr(config, 'MACHINE_PPQN', 0)
        q = TPQ // ppqn if ppqn else 1
        return tick - tick % q if q > 1 else tick

    def _hw_offset_sec(self, tick):
        """Offset de tiempo (s) para feel hardware: swing MPC + wobble."""
        if not getattr(config, 'HW_FEEL', False):
            return 0.0
        off = 0.0
        swing = float(getattr(config, 'HW_SWING_MPC', 0.5))
        if swing > 0.5:
            tp16 = TPQ // 4
            if (tick // tp16) % 2 == 1:   # off-beat 16th
                off += ((swing - 0.5) * 2 * tp16) / self._ticks_per_sec()
        wob = float(getattr(config, 'HW_WOBBLE_MS', 0.0))
        if wob > 0:
            off += random.uniform(-wob, wob) / 1000.0
        return off

    def _schedule(self, t, fn, *args, **kw):
        self._sched_seq += 1
        heapq.heappush(self._sched, (t, self._sched_seq, fn, args, kw))

    def _run_due(self, now):
        while self._sched and self._sched[0][0] <= now:
            t, _, fn, args, kw = heapq.heappop(self._sched)
            self._log_jitter(t)
            fn(*args, **kw)

    def _flush_sched(self):
        pending, self._sched = self._sched, []
        for _, _, fn, args, kw in pending:
            if fn == self._note_off:
                fn(*args, **kw)

    def _log_jitter(self, t_ideal):
        if not getattr(config, 'TIMING_LOG', False):
            return
        self._jit.append((time.perf_counter() - t_ideal) * 1000)
        if len(self._jit) >= 200:
            j = sorted(self._jit)
            print(f"[TIMING] n={len(j)} mean={sum(j)/len(j):.3f}ms "
                  f"p99={j[int(len(j)*0.99)]:.3f}ms max={j[-1]:.3f}ms")
            self._jit = []

    def _wrap_loop(self, cur_tick, now):
        sel = self.song['sel']
        if not (self.loop_on and sel is not None and cur_tick >= sel['tick_end']):
            return cur_tick
        wrap_t = self._time_at(sel['tick_end'])
        self._play_start_tick = sel['tick_start']
        self._play_start_time = wrap_t
        self._last_emit_tick = [sel['tick_start'] - 1 for _ in self.song['tracks']]
        self._lap += 1
        return self._tick_at(now)

    def _audible(self, tracks):
        any_solo = any(t.get('solo') for t in tracks)
        return [(ti, t) for ti, t in enumerate(tracks)
                if not t['mute'] and not (any_solo and not t.get('solo'))]

    def _emit_range(self, track, last, cur_tick):
        for ev in track['events']:
            et = self._eff_tick(ev['tick'])
            if not (last < et <= cur_tick):
                continue
            if self._rec_skip and id(ev) in self._rec_skip:
                self._rec_skip.discard(id(ev))
                continue
            if self._rec_live and id(ev) in self._rec_live:
                continue
            self._emit_event(track, ev,
                             self._time_at(et) + self._hw_offset_sec(ev['tick']))

    def _next_event_time(self, audible, cur_tick):
        nxt = None
        for _, track in audible:
            for ev in track['events']:
                et = self._eff_tick(ev['tick'])
                if et > cur_tick and (nxt is None or et < nxt):
                    nxt = et
        sel = self.song['sel']
        if self.loop_on and sel is not None and sel['tick_end'] > cur_tick:
            nxt = sel['tick_end'] if nxt is None else min(nxt, sel['tick_end'])
        if self.click_on:
            nb = (cur_tick // TPQ + 1) * TPQ
            nxt = nb if nxt is None else min(nxt, nb)
        cands = [] if nxt is None else [self._time_at(nxt)]
        if self._sched:
            cands.append(self._sched[0][0])
        return min(cands) if cands else None

    def _wait_until(self, music_t, poke_t):
        if music_t is None or poke_t < music_t:
            time.sleep(max(0.0, min(poke_t - time.perf_counter(), self.MAX_SLEEP)))
            return
        remain = music_t - time.perf_counter()
        if remain > self.SPIN_SEC:
            time.sleep(min(remain - self.SPIN_SEC, self.MAX_SLEEP))
            return
        while time.perf_counter() < music_t:
            time.sleep(0)

    def _play_loop(self):
        try:
            self._play_loop_inner()
        except Exception:
            import traceback
            print("[PLAY] EXCEPTION:\n" + traceback.format_exc())
            self.running = False

    def _play_loop_inner(self):
        gen = self._play_gen
        self._sched = []
        last_poke = 0.0
        while self.running and gen == self._play_gen:
            now = time.perf_counter()
            self._run_due(now)
            with self._lock:
                cur_tick = self._wrap_loop(self._tick_at(now), now)
                tracks = list(self.song['tracks'])
            self._do_click(cur_tick)
            audible = self._audible(tracks)
            for ti, track in audible:
                self._emit_range(track, self._last_emit_tick[ti], cur_tick)
            self._last_emit_tick = [cur_tick for _ in tracks]
            with self._lock:
                self.song['locator_tick'] = cur_tick
            if now - last_poke > self.POKE_SEC:
                _poke()
                last_poke = now
            self._wait_until(self._next_event_time(audible, cur_tick),
                             last_poke + self.POKE_SEC)
        self._flush_sched()
        self._on_count.clear()

    def _track_vol(self, track, ev):
        """Volumen vigente: el del evento si lo trae, si no el último fijado."""
        ti = self.song['tracks'].index(track) if track in self.song['tracks'] else 0
        rt = self._track_routing[ti]
        v = ev.get('vol')
        if v is not None:
            rt['vol'] = int(v)
        return rt.get('vol')

    def _emit_event(self, track, ev, t0):
        # Track tipo sampler: dispara sample local en lugar de MIDI
        if track.get('type') == 'sampler' and ev.get('type') == 'note':
            self._sampler_play_note(track, ev, t0, self._track_vol(track, ev))
            return
        self._log_jitter(t0)
        ch = track['channel']
        port = track['port']
        out = self._outs[port] if port < len(self._outs) else None
        if not out:
            return
        # NOTE: aplicar bank/program inline (estado vigente por pista)
        ti = self.song['tracks'].index(track) if track in self.song['tracks'] else 0
        rt = self._track_routing[ti]
        if ev.get('type') == 'note':
            new_vol = ev.get('vol')
            if new_vol is not None and new_vol != rt.get('vol'):
                rt['vol'] = new_vol
                try: out.send_message([0xB0|ch, 7, int(new_vol)])
                except: pass
            new_bank = ev.get('bank')
            new_prog = ev.get('program')
            bank_changed = new_bank is not None and new_bank != rt.get('bank')
            if bank_changed:
                rt['bank'] = new_bank
                self._send_bank(out, ch, new_bank)
            # Tras un cambio de banco hay que reenviar el PC o el sinte lo ignora
            if new_prog is None and bank_changed:
                new_prog = rt.get('program')
            if new_prog is not None and (bank_changed or new_prog != rt.get('program')):
                rt['program'] = new_prog
                try: out.send_message([0xC0|ch, new_prog])
                except: pass
                self._mark_known(ch, new_prog, rt.get('bank') if bank_changed else None, port)
        t = ev.get('type', 'note')
        if t == 'note':
            note, vel = ev['note'], ev['vel']
            res = ev.get('res', 16)
            ratchet = max(1, int(ev.get('ratchet', 1)))
            rdiv = max(0.05, float(ev.get('rdiv', 1.0)))
            gate = max(0.05, min(0.99, ev.get('gate', 0.95)))
            if getattr(config, 'HW_FIXED_LEN', False):
                gate = 0.99
            # Duración total del evento (SIN aplicar gate aún)
            if 'len_ticks' in ev and ev['len_ticks']:
                total_sec = ev['len_ticks'] / self._ticks_per_sec()
            else:
                len_ticks = ev.get('len_steps', 1) * ticks_per_step(res)
                total_sec = len_ticks / self._ticks_per_sec()
            total_sec = max(0.01, total_sec)
            # Ratchet: N hits "cuadrados" — cada hit ocupa total/ratchet
            hit_interval = (total_sec / ratchet) * rdiv
            hit_dur = max(0.005, hit_interval * gate)
            for r in range(ratchet):
                t_on = t0 + r * hit_interval
                if r == 0:
                    self._send_note_on(out, ch, note, vel)
                else:
                    self._schedule(t_on, self._send_note_on, out, ch, note, vel)
                self._schedule(t_on + hit_dur, self._note_off, out, ch, note)
        elif t == 'cc':
            try:
                out.send_message([0xB0 | ch, ev['cc'], ev['val']])
            except Exception:
                pass
        elif t == 'prog':
            try:
                out.send_message([0xC0 | ch, ev['program']])
            except Exception:
                pass
            self._mark_known(ch, ev['program'], port=port)
        elif t == 'bank':
            try:
                self._send_bank(out, ch, ev['msb'])
            except Exception:
                pass
            self._mark_known(ch, bank=ev['msb'], port=port)

    def _note_off(self, out, ch, note):
        k = (id(out), ch, note)
        n = self._on_count.get(k, 0) - 1
        if n > 0:
            self._on_count[k] = n   # otra nota igual sigue sonando: no cortarla
            return
        self._on_count.pop(k, None)
        try:
            out.send_message([0x80 | ch, note, 0])
        except Exception:
            pass

    def _send_note_on(self, out, ch, note, vel):
        k = (id(out), ch, note)
        self._on_count[k] = self._on_count.get(k, 0) + 1
        try:
            out.send_message([0x90 | ch, note, vel])
        except Exception:
            pass

    def move_locator(self, direction):
        with self._lock:
            res = self.song['resolution']
            step = ticks_per_step(res)
            if direction == 'left':
                self.song['locator_tick'] = max(0, self.song['locator_tick'] - step)
            elif direction == 'right':
                self.song['locator_tick'] += step
            elif direction == 'bar_left':
                self.song['locator_tick'] = max(0, self.song['locator_tick'] - self._bar_ticks())
            elif direction == 'bar_right':
                self.song['locator_tick'] += self._bar_ticks()
            self._sync_event_from_locator()

    def change_resolution(self, direction):
        with self._lock:
            try:
                idx = RESOLUTIONS.index(self.song['resolution'])
            except ValueError:
                idx = RESOLUTIONS.index(16)
            if direction == 'up':
                idx = min(len(RESOLUTIONS) - 1, idx + 1)
            else:
                idx = max(0, idx - 1)
            self._set_resolution(RESOLUTIONS[idx])

    def _res_base_str(self, res):
        if isinstance(res, str) and (res.endswith('T') or res.endswith('.')):
            return res[:-1]
        return str(res)

    def toggle_triplet(self):
        with self._lock:
            res = self.song['resolution']
            base = self._res_base_str(res)
            if isinstance(res, str) and res.endswith('T'):
                new = int(base) if base.isdigit() else base
            else:
                new = base + 'T'
            if new in RESOLUTIONS:
                self._set_resolution(new)

    def toggle_dotted(self):
        with self._lock:
            res = self.song['resolution']
            base = self._res_base_str(res)
            if isinstance(res, str) and res.endswith('.'):
                new = int(base) if base.isdigit() else base
            else:
                new = base + '.'
            if new in RESOLUTIONS:
                self._set_resolution(new)

    def set_resolution(self, res):
        with self._lock:
            # res puede llegar como string '4' o int o '4T'
            if isinstance(res, str) and not res.endswith('T'):
                try: res = int(res)
                except: pass
            if res in RESOLUTIONS:
                self._set_resolution(res)

    def _set_resolution(self, res):
        self.song['resolution'] = res
        step = ticks_per_step(res)
        self.song['locator_tick'] = (self.song['locator_tick'] // step) * step
        self._sync_event_from_locator()

    # ── Edición ─────────────────────────────────────────────────────────────
    def _insert_event(self, ev, advance=True):
        """Inserta evento ordenado por tick. Avanza locator si advance=True."""
        ct = self.song['cur_track']
        evs = self.song['tracks'][ct]['events']
        i = 0
        while i < len(evs) and evs[i]['tick'] <= ev['tick']:
            i += 1
        evs.insert(i, ev)
        self.song['cur_event'] = i
        self.song['cur_field'] = 0
        if advance:
            res = ev.get('res', self.song['resolution'])
            self.song['locator_tick'] += ticks_per_step(res)
        self.dirty = True

    def _apply_track_routing_to_note(self, ev, track_idx):
        """Asigna program/bank al NOTE event según current_program/bank de la
        pista. Usado por todas las rutas de inserción de notas."""
        t = self.song['tracks'][track_idx]
        ttype = t.get('type', 'midi')
        # None = nunca se eligió programa/banco en esta pista. Estampar un 0 ahí
        # forzaría al sinte al patch 0 sin que nadie lo haya pedido.
        cur_prog = t.get('current_program')
        cur_bank = t.get('current_bank')
        if ttype == 'sampler':
            ev['program'] = cur_prog or 0
        else:  # midi
            rt = self._track_routing[track_idx]
            if cur_prog is not None and rt.get('program') != cur_prog:
                ev['program'] = cur_prog
                rt['program'] = cur_prog
            if cur_bank is not None and rt.get('bank') != cur_bank:
                ev['bank'] = cur_bank
                rt['bank'] = cur_bank

    def insert_at_locator(self, note, vel):
        with self._lock:
            res = self.song['resolution']
            ev = _new_note(self.song['locator_tick'], res, note, vel)
            self._apply_track_routing_to_note(ev, self.song['cur_track'])
            self._insert_event(ev)

    def insert_cc(self, cc=74, val=64):
        with self._lock:
            res = self.song['resolution']
            self._insert_event(_new_cc(self.song['locator_tick'], res, cc, val))

    def insert_prog(self, program=0):
        with self._lock:
            self._insert_event(_new_prog(self.song['locator_tick'], program))

    def insert_bank(self, msb=0):
        with self._lock:
            self._insert_event(_new_bank(self.song['locator_tick'], msb))

    def _sel_range(self):
        """Devuelve (tick_start, tick_end) — selección o bar actual si no hay."""
        sel = self.song['sel']
        if sel:
            return sel['tick_start'], sel['tick_end']
        # Sin selección → bar actual completo
        bt = self._bar_ticks()
        bar_start = (self.song['locator_tick'] // bt) * bt
        return bar_start, bar_start + bt

    def delete_current_event(self):
        """Borra solo el evento bajo el cursor sin tocar la selección."""
        with self._lock:
            ct = self.song['cur_track']
            evs = self.song['tracks'][ct]['events']
            idx = self.song['cur_event']
            if not (0 <= idx < len(evs)):
                return
            evs.pop(idx)
            self.song['cur_event'] = max(-1, min(len(evs)-1, idx))
            self.dirty = True

    def delete_selected(self, all_tracks=False):
        with self._lock:
            sel = self.song['sel']
            tracks = self.song['tracks'] if all_tracks else [self.song['tracks'][self.song['cur_track']]]
            if sel is None and not all_tracks:
                # Borrar solo el evento seleccionado (comportamiento legacy)
                evs = tracks[0]['events']
                if not evs or self.song['cur_event'] < 0 or self.song['cur_event'] >= len(evs):
                    return
                evs.pop(self.song['cur_event'])
                self.song['cur_event'] = max(-1, min(len(evs) - 1, self.song['cur_event']))
                return
            lo, hi = self._sel_range()
            for tr in tracks:
                tr['events'] = [e for e in tr['events'] if not (lo <= e['tick'] < hi)]
            self.song['cur_event'] = -1

    def copy_selected(self, all_tracks=False, single=False):
        with self._lock:
            sel = self.song['sel']
            if single or (sel is None and not all_tracks):
                # Single event
                ct = self.song['cur_track']
                evs = self.song['tracks'][ct]['events']
                if not evs or self.song['cur_event'] < 0 or self.song['cur_event'] >= len(evs):
                    return
                self.clipboard = {'mode': 'single',
                                  'ev': dict(evs[self.song['cur_event']])}
                return
            lo, hi = self._sel_range()
            span = hi - lo
            if all_tracks:
                tracks_evs = []
                for tr in self.song['tracks']:
                    tracks_evs.append([dict(e, tick=e['tick']-lo)
                                       for e in tr['events'] if lo <= e['tick'] < hi])
                self.clipboard = {'mode':'range_all', 'span':span, 'tracks':tracks_evs}
            else:
                ct = self.song['cur_track']
                evs = self.song['tracks'][ct]['events']
                evs_copy = [dict(e, tick=e['tick']-lo) for e in evs if lo <= e['tick'] < hi]
                self.clipboard = {'mode':'range_track', 'span':span, 'events':evs_copy}

    def paste_at_locator(self, all_tracks=False):
        """Pega en locator. NO mueve locator ni borra selección."""
        with self._lock:
            cb = self.clipboard
            if not cb:
                return
            base_tick = self.song['locator_tick']
            if cb['mode'] == 'single':
                ct = self.song['cur_track']
                ev = dict(cb['ev'])
                ev['tick'] = base_tick
                self._insert_sorted(ct, ev)
            elif cb['mode'] == 'range_track':
                ct = self.song['cur_track']
                for e in cb['events']:
                    ev = dict(e); ev['tick'] = base_tick + e['tick']
                    self._insert_sorted(ct, ev)
            elif cb['mode'] == 'range_all':
                for ti, trk_evs in enumerate(cb['tracks']):
                    for e in trk_evs:
                        ev = dict(e); ev['tick'] = base_tick + e['tick']
                        self._insert_sorted(ti, ev)

    def _insert_sorted(self, ti, ev):
        evs = self.song['tracks'][ti]['events']
        i = 0
        while i < len(evs) and evs[i]['tick'] <= ev['tick']:
            i += 1
        evs.insert(i, ev)

    def transpose(self, semitones, all_tracks=False):
        """Transpose de NOTE events. Sobre selección si hay, o evento seleccionado."""
        with self._lock:
            sel = self.song['sel']
            if sel is None and not all_tracks:
                ev = self._selected_event()
                if ev and ev.get('type') == 'note':
                    ev['note'] = max(0, min(127, ev['note'] + semitones))
                return
            lo, hi = self._sel_range()
            tracks = self.song['tracks'] if all_tracks else [self.song['tracks'][self.song['cur_track']]]
            for tr in tracks:
                for e in tr['events']:
                    if lo <= e['tick'] < hi and e.get('type') == 'note':
                        e['note'] = max(0, min(127, e['note'] + semitones))

    def insert_bars(self, n_bars):
        """Inserta N bars vacíos en locator desplazando todo posterior (TODAS pistas)."""
        with self._lock:
            n_bars = max(0, int(n_bars))
            if n_bars == 0:
                return
            bt = self._bar_ticks()
            shift = n_bars * bt
            cur = self.song['locator_tick']
            # Snap a inicio de bar
            cur = (cur // bt) * bt
            for tr in self.song['tracks']:
                for e in tr['events']:
                    if e['tick'] >= cur:
                        e['tick'] += shift

    def delete_bars(self, n_bars):
        """Borra N bars desde locator. Eventos en rango se borran;
        eventos posteriores se desplazan -N bars (TODAS pistas)."""
        with self._lock:
            n_bars = max(0, int(n_bars))
            if n_bars == 0:
                return
            bt = self._bar_ticks()
            shift = n_bars * bt
            cur = (self.song['locator_tick'] // bt) * bt
            for tr in self.song['tracks']:
                new = []
                for e in tr['events']:
                    if e['tick'] < cur:
                        new.append(e)
                    elif e['tick'] >= cur + shift:
                        e['tick'] -= shift
                        new.append(e)
                    # else: dentro del rango → descarta
                tr['events'] = new
            self._sync_event_from_locator()

    # ── Edición de campos del evento seleccionado ───────────────────────────
    # (lo, hi, step, kind)
    _FIELD_RANGES = {
        'note':      (0, 127, 1, 'int'),
        'vel':       (1, 127, 1, 'int'),
        'len_steps': (1, 64, 1, 'int'),
        'vol':       (0, 127, 1, 'int'),
        'micro':     (-0.5, 0.5, 0.05, 'float'),
        'gate':      (0.05, 0.99, 0.05, 'float'),
        'ratchet':   (1, 16, 1, 'int'),
        'rdiv':      (0.0, 2.0, 0.1, 'float'),
        'cc':        (0, 127, 1, 'int'),
        'val':       (0, 127, 1, 'int'),
        'ramp':      (0, 1, 1, 'bool'),
        'program':   (0, 127, 1, 'int'),
        'msb':       (0, 127, 1, 'int'),
        'bank':      (0, 127, 1, 'int'),
    }

    # Campos que admiten "sin fijar" (heredan del último valor vigente)
    _NULLABLE_FIELDS = ('vol', 'program', 'bank')
    _FIELD_DEFAULTS = {'len_steps': 1, 'micro': 0.0, 'gate': 0.95,
                       'ratchet': 1, 'rdiv': 1.0, 'vel': 100, 'ramp': False}

    def clear_field(self):
        """Borra el valor del campo enfocado: a None si hereda, si no al default."""
        with self._lock:
            ev = self._selected_event()
            if not ev:
                return
            fields = RIBBON_FIELDS.get(ev.get('type', 'note'), [])
            fi = self.song['cur_field']
            if fi >= len(fields):
                return
            lbl, key = fields[fi]
            if not lbl or key == '_':
                return
            if key in self._NULLABLE_FIELDS:
                ev[key] = None
            elif key in self._FIELD_DEFAULTS:
                ev[key] = self._FIELD_DEFAULTS[key]
            else:
                return
            self.dirty = True

    def edit_field(self, delta=0, absolute=None):
        """Edita el campo enfocado (cur_field) del evento seleccionado."""
        preview = None
        preview_key = None
        t = None
        with self._lock:
            ev = self._selected_event()
            if not ev:
                return
            t = ev.get('type', 'note')
            fields = RIBBON_FIELDS.get(t, [])
            fi = self.song['cur_field']
            if fi >= len(fields):
                return
            lbl, key = fields[fi]
            if not lbl or key == '_':
                return
            cur = ev.get(key)
            rng = self._FIELD_RANGES.get(key)
            if not rng:
                return
            if key == 'len_steps' and ev.get('len_ticks'):
                # Nota grabada en tiempo real: partir de su duración real
                cur = max(1, round(self._len_steps_of(ev)))
                ev.pop('len_ticks', None)
            if cur is None and key in ('program', 'bank'):
                cur = self._inherited_routing().get(key)
            if cur is None and key == 'vol':
                cur = 127          # sin fijar = nivel pleno; el primer '-' ya baja
            elif cur is None and key in ('program','bank'):
                cur = 0
            elif cur is None:
                return
            lo, hi, step, kind = rng
            if absolute is not None:
                nv = lo + (absolute / 127.0) * (hi - lo)
            else:
                nv = cur + delta * step
            nv = max(lo, min(hi, nv))
            if kind == 'int':
                ev[key] = int(round(nv))
            elif kind == 'bool':
                ev[key] = bool(int(round(nv)))
            else:
                ev[key] = round(nv, 2)
            self.dirty = True
            preview = ev
            preview_key = key
        if preview and (t in ('cc','prog','bank') or
                        (t == 'note' and preview_key in ('note','program','bank'))):
            self._preview_event(preview)

    def duplicate_selected(self, all_tracks=False, single=False):
        """Si hay selección, duplica el rango justo después. Si no, copia evento."""
        with self._lock:
            sel = self.song['sel']
            if single or (sel is None and not all_tracks):
                ct = self.song['cur_track']
                evs = self.song['tracks'][ct]['events']
                if not evs or self.song['cur_event'] < 0 or self.song['cur_event'] >= len(evs):
                    return
                src = evs[self.song['cur_event']]
                ev = dict(src)
                ev['tick'] = src['tick'] + ticks_per_step(self.song['resolution'])
                self._insert_sorted(ct, ev)
                # Mover cur_event y locator al nuevo (así el siguiente ⌘D avanza)
                self.song['cur_event'] = evs.index(ev)
                self.song['locator_tick'] = ev['tick']
                return
            lo, hi = self._sel_range()
            span = hi - lo
            tracks = self.song['tracks'] if all_tracks else [self.song['tracks'][self.song['cur_track']]]
            new_events_per_track = []
            for tr in tracks:
                added = []
                for e in list(tr['events']):
                    if lo <= e['tick'] < hi:
                        ne = dict(e); ne['tick'] = e['tick'] + span
                        added.append(ne)
                new_events_per_track.append((tr, added))
            for tr, added in new_events_per_track:
                for ev in added:
                    i = 0
                    while i < len(tr['events']) and tr['events'][i]['tick'] <= ev['tick']:
                        i += 1
                    tr['events'].insert(i, ev)
            if self.loop_on:
                return
            self.song['sel'] = {'tick_start': lo + span, 'tick_end': hi + span}
            self.song['locator_tick'] = lo + span
            self._sync_event_from_locator()

    # ── Display helpers ─────────────────────────────────────────────────────
    def _tick_to_locator(self, tick, res):
        tps = ticks_per_step(res)
        spb = steps_per_bar(res, self.song['time_sig'][0])
        total_steps = tick // tps
        bar = total_steps // spb
        step = total_steps % spb
        return f"{bar+1:03d}.{step+1:02d}.{res_short(res)}"

    def _event_row(self, ev):
        t = ev.get('type', 'note')
        res = ev.get('res', self.song['resolution'])
        loc = self._tick_to_locator(ev['tick'], res)
        if t == 'note':
            p_prog = ev.get('program')
            p_bank = ev.get('bank')
            return {'cells': [loc, 'NOTE',
                              note_name(ev['note']),
                              f"V{ev['vel']}",
                              self._fmt_len(ev),
                              str(ev['vol']) if ev.get('vol') is not None else '·',
                              f"{int(ev['micro']*100):+d}%",
                              f"{int(ev['gate']*100)}%",
                              f"{ev.get('ratchet',1)}x",
                              f"{int(ev.get('rdiv',1.0)*100)}%",
                              str(p_prog) if p_prog is not None else '',
                              str(p_bank) if p_bank is not None else '']}
        if t == 'cc':
            return {'cells': [loc, 'CC', str(ev['cc']), str(ev['val']),
                              '', '', '', 'RAMP' if ev.get('ramp') else '',
                              '', '', '', '']}
        if t == 'prog':
            return {'cells': [loc, 'PROG', str(ev['program']),
                              '', '', '', '', '', '', '', '', '']}
        if t == 'bank':
            return {'cells': [loc, 'BANK', str(ev['msb']),
                              '', '', '', '', '', '', '', '', '']}
        return {'cells': [loc, '?', '', '', '', '', '', '', '', '', '', '']}

    def _selected_event(self):
        ct = self.song['cur_track']
        evs = self.song['tracks'][ct]['events']
        idx = self.song['cur_event']
        if not evs or idx < 0 or idx >= len(evs):
            return None
        return evs[idx]

    def _fmt_ribbon_val(self, ev_type, key, v):
        if key == '_': return '—'
        if v is None and key in ('port','program','bank','vol'): return '—'
        if v is None: return '—'
        if ev_type == 'note':
            if key == 'note':       return note_name(int(v))
            if key == 'vel':        return str(v)
            if key == 'len_steps':  return f"{v}st"
            if key == 'micro':      return f"{int(v*100):+d}%"
            if key == 'gate':       return f"{int(v*100)}%"
            if key == 'ratchet':    return f"{v}x"
            if key == 'rdiv':       return f"{int(v*100)}%"
            if key == 'port':       return f"O{int(v)+1}"
            if key == 'program':    return str(v)
            if key == 'bank':       return str(v)
        if ev_type == 'cc':
            if key == 'cc':   return f"CC{v}"
            if key == 'val':  return str(v)
            if key == 'ramp': return 'ON' if v else 'OFF'
        return str(v)

    def _ribbon(self):
        ev = self._selected_event()
        # Tipo por defecto si no hay evento: NOTE (default insert)
        t = ev['type'] if ev else 'note'
        fields = RIBBON_FIELDS.get(t, RIBBON_FIELDS['note'])
        inh = self._inherited_routing() if t == 'note' else {}
        slots = []
        for lbl, key in fields:
            if not lbl:  # slot vacío
                slots.append({'label':'', 'value':'', 'disabled':True})
                continue
            own = ev.get(key) if ev else None
            if own is None and inh.get(key) is not None:
                slots.append({'label':lbl, 'value':str(inh[key]),
                              'disabled': ev is None, 'inherited':True})
            elif ev is None:
                slots.append({'label':lbl, 'value':'—', 'disabled':True})
            else:
                disp = (self._fmt_len(ev) if key == 'len_steps'
                        else self._fmt_ribbon_val(t, key, own))
                slots.append({'label':lbl, 'value':disp, 'disabled':False})
        return slots

    def _len_steps_of(self, ev):
        """Duración en steps; usa len_ticks (real-time) si existe."""
        if ev.get('len_ticks'):
            tps = ticks_per_step(ev.get('res', self.song['resolution']))
            return ev['len_ticks'] / max(1, tps)
        return ev.get('len_steps', 1)

    def _fmt_len(self, ev):
        x = self._len_steps_of(ev)
        if x >= 10 or (abs(x - round(x)) < 0.05 and x >= 1):
            return f"{int(round(x))}st"
        return f"{x:.1f}st"

    def _inherited_routing(self):
        """Programa/banco que sonará en el locator: última nota anterior que lo fija;
        si ninguna, el RECALL de la pista (solo pistas MIDI)."""
        t = self.song['tracks'][self.song['cur_track']]
        if t.get('type', 'midi') != 'midi':
            return {}
        loc = self.song['locator_tick']
        out = {'program': None, 'bank': None}
        for e in t['events']:
            if e['tick'] >= loc:
                break
            if e.get('type') != 'note':
                continue
            for k in ('program', 'bank'):
                if e.get(k) is not None:
                    out[k] = e[k]
        if t.get('recall_on'):
            if out['program'] is None:
                out['program'] = t.get('recall_prog')
            if out['bank'] is None:
                out['bank'] = t.get('recall_bank')
        return out

    # Ventana fija visible: locator en fila ROWS_BEFORE
    ROWS_TOTAL = 18
    ROWS_BEFORE = 5

    def _macro_view(self):
        """8 pistas × N steps. Rango visible se adapta a la selección si la hay."""
        res = self.song['resolution']
        tps = ticks_per_step(res)
        spb = steps_per_bar(res, self.song['time_sig'][0])
        loc = self.song['locator_tick']
        loc_step = loc // tps
        sel = self.song['sel']
        if sel:
            # Selección completa + medio bar de padding
            sel_s0 = sel['tick_start'] // tps
            sel_s1 = sel['tick_end'] // tps
            pad = spb // 2
            start_step = max(0, sel_s0 - pad)
            end_step = sel_s1 + pad
            min_total = spb * 2
            if (end_step - start_step) < min_total:
                end_step = start_step + min_total
        else:
            # Centrado en locator: 0.5 bar antes + 1.5 después = 2 bars total
            start_step = max(0, loc_step - spb // 2)
            end_step = start_step + spb * 2
        steps_total = end_step - start_step
        tracks = []
        for tr in self.song['tracks']:
            ev_steps = []
            for ev in tr['events']:
                s = ev['tick'] // tps
                if start_step <= s < end_step:
                    ev_steps.append(s - start_step)
            lane = _lane_view(tr['events'], start_step * tps, end_step * tps)
            lane.update({'steps': sorted(set(ev_steps)),
                         'has': bool(tr['events']), 'mute': tr['mute']})
            tracks.append(lane)
        sel_range = None
        if sel:
            s0 = (sel['tick_start'] // tps) - start_step
            s1 = (sel['tick_end'] // tps) - start_step
            sel_range = [max(0, s0), min(steps_total, s1)]
        return {
            'total_steps': steps_total,
            'steps_per_bar': spb,
            'steps_per_beat': max(1, spb // max(1, self.song['time_sig'][0])),
            'start_step': start_step,
            'tps': tps,
            'tracks': tracks,
            'cur_track': self.song['cur_track'],
            'loc_step': max(0, min(steps_total, loc_step - start_step)),
            'sel_range': sel_range,
        }

    def _overview_old(self):
        # placeholder
        return None

    def _overview(self):
        """Mini-mapa por BARS (no por steps): siempre legible."""
        bt = self._bar_ticks()
        max_tick = 0
        for tr in self.song['tracks']:
            for ev in tr['events']:
                if ev['tick'] > max_tick:
                    max_tick = ev['tick']
        total_bars = max(8, (max_tick // bt) + 2)
        tracks, lanes = [], []
        for tr in self.song['tracks']:
            bars = set(ev['tick'] // bt for ev in tr['events'])
            tracks.append(sorted(bars))
            lane = _lane_view(tr['events'], 0, total_bars * bt)
            lane['mute'] = tr['mute']
            lanes.append(lane)
        sel = self.song['sel']
        sel_range = None
        if sel:
            sel_range = [sel['tick_start']//bt, max(1, sel['tick_end']//bt)]
        loc_bar = self.song['locator_tick'] // bt
        return {
            'total_steps': total_bars,
            'steps_per_bar': 1,
            'bar_ticks': bt,
            'tracks': tracks,
            'lanes': lanes,
            'cur_track': self.song['cur_track'],
            'loc_step': loc_bar,
            'sel_range': sel_range,
        }

    def _overview_unused(self):
        """Resumen de todas las pistas como step-grid comprimido."""
        res = self.song['resolution']
        tps = ticks_per_step(res)
        # Total steps: hasta el último evento de cualquier pista (mín 1 bar)
        max_tick = 0
        for tr in self.song['tracks']:
            for ev in tr['events']:
                if ev['tick'] > max_tick:
                    max_tick = ev['tick']
        _spb = steps_per_bar(res, self.song['time_sig'][0])
        total_steps = max(_spb * 2, ((max_tick // tps) + 1 + _spb))
        # Por cada pista, set de step indices con eventos
        tracks = []
        for tr in self.song['tracks']:
            steps = set()
            for ev in tr['events']:
                steps.add(ev['tick'] // tps)
            tracks.append(sorted(steps))
        sel = self.song['sel']
        sel_range = None
        if sel:
            sel_range = [sel['tick_start'] // tps, sel['tick_end'] // tps]
        loc_step = self.song['locator_tick'] // tps
        return {
            'total_steps': total_steps,
            'steps_per_bar': _spb,
            'tracks': tracks,
            'cur_track': self.song['cur_track'],
            'loc_step': loc_step,
            'sel_range': sel_range,
        }

    def set_routing(self, idx, key, value):
        """Setea program/bank inline en un NOTE event. idx=-1 → cur_event."""
        with self._lock:
            ct = self.song['cur_track']
            evs = self.song['tracks'][ct]['events']
            if idx == -1:
                idx = self.song.get('cur_event', -1)
            if not (0 <= idx < len(evs)) or evs[idx].get('type') != 'note':
                self._flash_label = 'NO NOTE AT CURSOR'
                self._flash_ts = time.time(); self._flash_dur, self._flash_warn = 1.5, False
                return
            ev = evs[idx]
            if key in ('program', 'bank'):
                if value is not None:
                    value = max(0, min(127, int(value)))
                ev[key] = value
                self._flash_label = (f"{key.upper()} {value}" if value is not None
                                      else f"{key.upper()} —")
                self._flash_ts = time.time(); self._flash_dur, self._flash_warn = 1.5, False
            self.dirty = True

    def _send_bank(self, out, ch, value):
        """Bank Select por el CC que espere el sinte (config.BANK_SELECT_CC)."""
        v = max(0, min(127, int(value)))
        mode = getattr(config, 'BANK_SELECT_CC', 0)
        try:
            if mode == 'both':
                out.send_message([0xB0 | ch, 0, 0])
                out.send_message([0xB0 | ch, 32, v])
            else:
                out.send_message([0xB0 | ch, int(mode), v])
        except Exception:
            pass

    def preview_routing(self, program, bank):
        """Manda Bank+PC a la pista actual para audicionar, sin tocar eventos."""
        with self._lock:
            t = self.song['tracks'][self.song['cur_track']]
            if t.get('type', 'midi') != 'midi':
                return
            ch, port = t['channel'], t['port']
            out = self._outs[port] if port < len(self._outs) else None
            if not out:
                return
            try:
                self._send_bank(out, ch, bank)
                out.send_message([0xC0 | ch, max(0, min(127, int(program)))])
            except Exception:
                return
            # Disparar una nota para oír el patch, si no el cambio es mudo
            ev = self._selected_event()
            if ev and ev.get('type') == 'note':
                note, vel = ev['note'], ev['vel']
            else:
                note, vel = 60, 100
            if self._audition_note is not None:
                self._note_off(out, ch, self._audition_note)
            self._audition_note = note
            try:
                out.send_message([0x90 | ch, note, vel])
            except Exception:
                return
            threading.Timer(0.4, self._audition_off, args=(out, ch, note)).start()

    def _audition_off(self, out, ch, note):
        if self._audition_note == note:
            self._audition_note = None
        self._note_off(out, ch, note)

    def _apply_track_routing(self, key, value=None):
        """Pone program/bank en todos los eventos de la pista actual que lo
        llevan (notas con valor, eventos PROG/BANK) y en el recall.
        value=None → usa el current_program/current_bank de la pista."""
        with self._lock:
            t = self.song['tracks'][self.song['cur_track']]
            cur_key = 'current_program' if key == 'program' else 'current_bank'
            v = t.get(cur_key) if value is None else int(value)
            if v is None:
                return
            if t.get('type') == 'sampler' and key == 'program':
                v = max(0, min(max(0, len(t.get('samples', [])) - 1), v))
            else:
                v = max(0, min(127, v))
            ev_type, ev_field = ('prog', 'program') if key == 'program' else ('bank', 'msb')
            n = 0
            for ev in t['events']:
                if ev.get('type') == 'note' and ev.get(key) is not None:
                    ev[key] = v; n += 1
                elif ev.get('type') == ev_type:
                    ev[ev_field] = v; n += 1
            if t.get('type', 'midi') == 'midi':
                t['recall_' + ('prog' if key == 'program' else 'bank')] = v
                t['recall_on'] = True
            t[cur_key] = v
            self._flash_label = f"{'PROG' if key == 'program' else 'BANK'} {v} · WHOLE TRACK ({n})"
            self._flash_ts = time.time(); self._flash_dur, self._flash_warn = 2.0, False
            self.dirty = True

    def set_track_routing_all(self, program, bank, prog_only=False):
        """Modal PROGRAM/BANK con SCOPE=TRACK."""
        midi = self.song['tracks'][self.song['cur_track']].get('type', 'midi') == 'midi'
        if not prog_only:
            if midi:
                self.set_track_current_bank(bank)
            self._apply_track_routing('bank', bank)
        if midi:
            self.set_track_current_program(program)
        self._apply_track_routing('program', program)

    def set_routing_both(self, program, bank, prog_only=False):
        """Setea program (y opcionalmente bank) inline en el NOTE del cursor."""
        self.set_routing(-1, 'program', program)
        if not prog_only:
            self.set_routing(-1, 'bank', bank)

    def select_event(self, idx, field=None):
        """Selecciona evento por índice + opcionalmente field (para clicks)."""
        with self._lock:
            ct = self.song['cur_track']
            evs = self.song['tracks'][ct]['events']
            if not (0 <= idx < len(evs)):
                return
            self.song['cur_event'] = idx
            self.song['locator_tick'] = evs[idx]['tick']
            if field is not None and 0 <= field < 10:
                self.song['cur_field'] = field
            self._clamp_cur_field()
        self._preview_event(self._selected_event())

    def _tracker_rows(self):
        """Ventana fija centrada en el locator. Locator siempre en la fila ROWS_BEFORE.
        No hay scroll: al avanzar el locator, las filas rotan."""
        ct = self.song['cur_track']
        evs = self.song['tracks'][ct]['events']
        res = self.song['resolution']
        tps = ticks_per_step(res)
        loc = self.song['locator_tick']
        loc_step_idx = loc // tps  # índice de step absoluto
        start_step = max(0, loc_step_idx - self.ROWS_BEFORE)
        sel = self.song['sel']
        by_tick = {}
        for idx, ev in enumerate(evs):
            if not self._ev_visible(ev):
                continue
            # Snap visual a step contenedor (mantiene tick real intacto en evento)
            step_tick = (ev['tick'] // tps) * tps
            by_tick.setdefault(step_tick, []).append((idx, ev))
        rows = []
        cur_event_row = -1
        for i in range(self.ROWS_TOTAL):
            tick = (start_step + i) * tps
            here = by_tick.get(tick, [])
            is_cur = (tick <= loc < tick + tps)
            in_sel = bool(sel and sel['tick_start'] <= tick < sel['tick_end'])
            if here:
                # Ordenar por tick exacto. Mismo tick = mismo acorde visual.
                here_sorted = sorted(here, key=lambda x: x[1]['tick'])
                prev_tick = None
                for ev_idx, ev in here_sorted:
                    row = self._event_row(ev)
                    row['is_cur'] = is_cur
                    row['empty'] = False
                    row['in_sel'] = in_sel
                    row['ev_idx'] = ev_idx
                    # Oculta LOC si comparte tick con la anterior (acorde)
                    if prev_tick is not None and ev['tick'] == prev_tick:
                        row['cells'] = ['  ↳'] + list(row['cells'][1:])
                    prev_tick = ev['tick']
                    if ev_idx == self.song['cur_event']:
                        cur_event_row = len(rows)
                    rows.append(row)
            else:
                rows.append({'cells': [self._tick_to_locator(tick, res)] + ['']*11,
                             'is_cur': is_cur, 'empty': True,
                             'in_sel': in_sel, 'ev_idx': -1})
        return rows, cur_event_row

    def state(self):
        with self._lock:
            ct = self.song['cur_track']
            evs = self.song['tracks'][ct]['events']
            events_out, cur_row = self._tracker_rows()
            follow_row = cur_row
            return {
                'ts': time.time(),
                'bpm': self.song['bpm'],
                'resolution': self.song['resolution'],
                'bar_ticks': self._bar_ticks(),
                'step_ticks': ticks_per_step(self.song['resolution']),
                'locator': self._tick_to_locator(self.song['locator_tick'],
                                                  self.song['resolution']),
                'cur_track': ct,
                'cur_event': self.song['cur_event'],
                'cur_row': cur_row,
                'follow_row': follow_row,
                'cur_field': self.song['cur_field'],
                'running': self.running,
                'recording': self.recording,
                'loop_on': self.loop_on,
                'click_on': self.click_on,
                'last_loop': self.song.get('last_loop'),
                'dirty': self.dirty,
                'song_name': (os.path.splitext(os.path.basename(self.song_path))[0]
                              if self.song_path else 'UNTITLED'),
                'last_saved_ts': self._last_saved_ts,
                'tpq': TPQ,
                'time_sig': list(self.song['time_sig']),
                'locator_tick': self.song['locator_tick'],
                'track_name': self.song['tracks'][ct]['name'],
                'track_mute': self.song['tracks'][ct]['mute'],
                'track_port': self.song['tracks'][ct]['port'],
                'track_out': self.song['tracks'][ct].get('out_name') or '',
                'track_channel': self.song['tracks'][ct]['channel'],
                'midi_outs': self._out_list,
                'track_type': self.song['tracks'][ct].get('type', 'midi'),
                'track_recall': [bool(self.song['tracks'][ct].get('recall_on')),
                                 self.song['tracks'][ct].get('recall_prog'),
                                 self.song['tracks'][ct].get('recall_bank')],
                'track_sample_dir': self.song['tracks'][ct].get('sample_dir', ''),
                'track_vol': self.song['tracks'][ct].get('vol', 127),
                'track_synth': self.song['tracks'][ct].get('synth'),
                'track_sysex': sum(len(h) // 2 for h in self.song['tracks'][ct].get('sysex') or []),
                'sx_listen': bool(self._sx_listen),
                'track_samples': self.song['tracks'][ct].get('samples', []),
                'track_current_program': self.song['tracks'][ct].get('current_program', 0),
                'ev_program': (self._selected_event() or {}).get('program'),
                'ev_bank': (self._selected_event() or {}).get('bank'),
                'ev_filter': self.ev_filter,
                'flash': self._flash_label if (time.time() - self._flash_ts) < self._flash_dur else '',
                'flash_warn': self._flash_warn,
                'modal_capture_armed': self._modal_capture_armed,
                'modal_captured_note': self._modal_captured_note,
                'modal_captured_ts': self._modal_captured_ts,
                'tracks_info': [{'has_events': bool(t['events']),
                                  'mute': t.get('mute', False),
                                  'solo': t.get('solo', False)}
                                 for t in self.song['tracks']],
                'overview': self._overview(),
                'view': self.song.get('view', 'micro'),
                'macro': self._macro_view(),
                'events': events_out,
                'ribbon': self._ribbon(),
                'has_clipboard': self.clipboard is not None,
                'sel': dict(self.song['sel']) if self.song['sel'] else None,
                'settings': self.get_settings_view(),
                'skin': self.song.get('skin', 'modern'),
            }


# ── Flask ────────────────────────────────────────────────────────────────────
app = Flask(__name__)
_seq = None
_state_event = threading.Event()


def _poke():
    _state_event.set()


@app.route('/')
def _index():
    return Response(_VISUAL_HTML, mimetype='text/html',
                    headers={'Cache-Control': 'no-store'})


def _find_font():
    # Dentro del .app py2app expone RESOURCEPATH; en desarrollo, junto al script
    bases = [os.environ.get('RESOURCEPATH', ''), os.path.dirname(os.path.abspath(__file__))]
    for b in bases:
        p = os.path.join(b, 'font', 'disket-mono.ttf')
        if b and os.path.exists(p):
            return p
    return os.path.expanduser('~/Downloads/Disket Rostype/Disket-Mono-Regular.ttf')


_DISKET_PATH = _find_font()


def _synth_dirs():
    bases = [os.environ.get('RESOURCEPATH', ''), os.path.dirname(os.path.abspath(__file__))]
    dirs = [os.path.join(b, 'synths') for b in bases if b]
    dirs.append(os.path.expanduser('~/Library/Application Support/linearrr/synths'))
    return [d for d in dirs if os.path.isdir(d)]


def _load_synth_csv(path):
    import csv
    rows = []
    with open(path, newline='', encoding='utf-8') as f:
        for r in csv.DictReader(f):
            cc = (r.get('cc_msb') or '').strip()
            if cc.isdigit():
                rows.append({'cc': int(cc), 'sec': (r.get('section') or '').strip(),
                             'name': (r.get('parameter_name') or '').strip()})
    name = os.path.splitext(os.path.basename(path))[0]
    return {'name': name, 'rows': rows}


def load_synths():
    out = {}
    for d in _synth_dirs():
        for fn in sorted(os.listdir(d)):
            if fn.lower().endswith('.csv'):
                try:
                    sy = _load_synth_csv(os.path.join(d, fn))
                    out[sy['name']] = sy
                except Exception as e:
                    print(f"[SYNTHS] {fn}: {e}")
    return sorted(out.values(), key=lambda s: s['name'].lower())


@app.route('/api/synths')
def _api_synths():
    return Response(json.dumps(load_synths()), mimetype='application/json')


@app.route('/font/disket-mono.ttf')
def _font():
    try:
        with open(_DISKET_PATH, 'rb') as f:
            return Response(f.read(), mimetype='font/ttf',
                            headers={'Cache-Control': 'public, max-age=86400'})
    except Exception:
        return Response(status=404)


@app.route('/events')
def _events():
    def stream():
        last_json = ''
        s = _seq.state()
        j = json.dumps(s)
        last_json = j
        yield f"data: {j}\n\n"
        while True:
            fired = _state_event.wait(timeout=4.0)
            _state_event.clear()
            if fired:
                s = _seq.state()
                j = json.dumps(s)
                if j != last_json:
                    last_json = j
                    yield f"data: {j}\n\n"
            else:
                yield ": ping\n\n"
    return Response(stream(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache',
                             'X-Accel-Buffering': 'no'})


@app.route('/api/state')
def _api_state():
    return Response(json.dumps(_seq.state()), mimetype='application/json')


NATIVE_DIALOG = None  # lo inyecta app_launcher: (kind, directory, save_filename, file_types) -> ruta | ''


def _dialog(kind, osa_script, directory='', save_filename='', file_types=()):
    if NATIVE_DIALOG:
        try:
            return NATIVE_DIALOG(kind, directory, save_filename, file_types) or ''
        except Exception as e:
            print(f"[DIALOG] native: {e}")
    return _osascript_path(osa_script)


def _osascript_path(script):
    """Ejecuta un diálogo AppleScript y devuelve la ruta POSIX, o '' si se cancela."""
    import subprocess
    try:
        r = subprocess.run(['osascript', '-e', script],
                           capture_output=True, text=True, timeout=300)
        return r.stdout.strip() if r.returncode == 0 else ''
    except Exception as e:
        print(f"[DIALOG] {e}")
        return ''


def _ask_save_path(default_name):
    name = default_name.replace('"', '')
    path = _dialog('save', f'''
    tell application "System Events" to activate
    POSIX path of (choose file name with prompt "Save song" default name "{name}")
    ''', save_filename=name)
    if path and not path.lower().endswith('.json'):
        path += '.json'
    return path


def _vlq(n):
    out = [n & 0x7F]
    n >>= 7
    while n:
        out.append(0x80 | (n & 0x7F))
        n >>= 7
    return bytes(reversed(out))


def _smf_chunk(events):
    """events: [(tick, order, bytes)] → MTrk con delta times."""
    data, last = b'', 0
    for tick, _, msg in sorted(events, key=lambda e: (e[0], e[1])):
        data += _vlq(tick - last) + msg
        last = tick
    data += b'\x00\xff\x2f\x00'
    return b'MTrk' + len(data).to_bytes(4, 'big') + data


def _bank_msgs(ch, value):
    v = max(0, min(127, int(value)))
    mode = getattr(config, 'BANK_SELECT_CC', 0)
    if mode == 'both':
        return [bytes([0xB0 | ch, 0, 0]), bytes([0xB0 | ch, 32, v])]
    return [bytes([0xB0 | ch, int(mode), v])]


def _note_hits(ev):
    if ev.get('len_ticks'):
        total = ev['len_ticks']
    else:
        total = ev.get('len_steps', 1) * ticks_per_step(ev.get('res', 16))
    ratchet = max(1, int(ev.get('ratchet', 1)))
    rdiv = max(0.05, float(ev.get('rdiv', 1.0)))
    gate = max(0.05, min(0.99, ev.get('gate', 0.95)))
    step = total / ratchet * rdiv
    dur = max(1, int(round(step * gate)))
    return [(int(round(ev['tick'] + r * step)), dur) for r in range(ratchet)]


def _sysex_smf(hexmsgs):
    out = []
    for h in hexmsgs:
        body = bytes.fromhex(h)[1:]
        out.append((0, 1, b'\xf0' + _vlq(len(body)) + body))
    return out


def _track_smf_events(track, shift=0):
    ch = int(track['channel']) & 0x0F
    name = (track.get('name') or '').encode('utf-8')[:120]
    head = [(0, 0, b'\xff\x03' + _vlq(len(name)) + name)] + _sysex_smf(track.get('sysex') or [])
    evs = []
    state = {'vol': None, 'bank': None, 'program': None}
    for ev in sorted(track['events'], key=lambda e: e['tick']):
        t, kind = int(ev['tick']), ev.get('type', 'note')
        if kind == 'note':
            if ev.get('vol') is not None and ev['vol'] != state['vol']:
                state['vol'] = ev['vol']
                evs.append((t, 1, bytes([0xB0 | ch, 7, int(ev['vol'])])))
            if ev.get('bank') is not None and ev['bank'] != state['bank']:
                state['bank'] = ev['bank']
                evs += [(t, 2, m) for m in _bank_msgs(ch, ev['bank'])]
                if ev.get('program') is None and state['program'] is not None:
                    evs.append((t, 3, bytes([0xC0 | ch, state['program']])))
            if ev.get('program') is not None and ev['program'] != state['program']:
                state['program'] = ev['program']
                evs.append((t, 3, bytes([0xC0 | ch, int(ev['program'])])))
            for on, dur in _note_hits(ev):
                evs.append((on, 5, bytes([0x90 | ch, ev['note'], max(1, ev['vel'])])))
                evs.append((on + dur, 0, bytes([0x80 | ch, ev['note'], 0])))
        elif kind == 'cc':
            evs.append((t, 4, bytes([0xB0 | ch, ev['cc'], ev['val']])))
        elif kind == 'prog':
            state['program'] = ev['program']
            evs.append((t, 3, bytes([0xC0 | ch, int(ev['program'])])))
        elif kind == 'bank':
            state['bank'] = ev['msb']
            evs += [(t, 2, m) for m in _bank_msgs(ch, ev['msb'])]
    return head + [(t + shift, o, m) for t, o, m in evs]


def song_to_smf(song):
    num, den = song.get('time_sig', [4, 4])
    us = int(round(60_000_000 / float(song['bpm'])))
    meta = [(0, 0, b'\xff\x51\x03' + us.to_bytes(3, 'big')),
            (0, 1, bytes([0xFF, 0x58, 4, num, max(0, int(den).bit_length() - 1), 24, 8]))]
    pre = TPQ * 4 * num // den if any(t.get('sysex') for t in song['tracks']) else 0
    chunks = [_smf_chunk(meta)]
    chunks += [_smf_chunk(_track_smf_events(t, pre)) for t in song['tracks']
               if t['events'] or t.get('sysex')]
    head = b'MThd' + (6).to_bytes(4, 'big') + (1).to_bytes(2, 'big') \
        + len(chunks).to_bytes(2, 'big') + TPQ.to_bytes(2, 'big')
    return head + b''.join(chunks)


def _ask_export_path(default_name):
    name = default_name.replace('"', '')
    path = _dialog('save', f'''
    tell application "System Events" to activate
    POSIX path of (choose file name with prompt "Export MIDI" default name "{name}")
    ''', save_filename=name)
    if path and not path.lower().endswith('.mid'):
        path += '.mid'
    return path


def _ask_open_path():
    return _dialog('open', '''
    tell application "System Events" to activate
    POSIX path of (choose file with prompt "Open song" of type {"public.json"})
    ''', file_types=('Song (*.json)',))


@app.route('/api/file', methods=['POST'])
def _api_file():
    """save / save_as / open con diálogo nativo. Bloquea hasta que el usuario responde."""
    action = (request.get_json(force=True, silent=True) or {}).get('action')
    if action == 'save':
        ok = _seq.save()
    elif action == 'save_as':
        ok = _seq.save_as()
    elif action == 'open':
        ok = _seq.open_file()
    elif action == 'export_mid':
        ok = _seq.export_mid()
    else:
        ok = False
    _poke()
    return Response(json.dumps({'ok': bool(ok), 'path': _seq.song_path or ''}),
                    mimetype='application/json')


@app.route('/api/pick_dir', methods=['POST'])
def _api_pick_dir():
    """Elige un sample (con preview) y devuelve su carpeta."""
    cur = _seq.song['tracks'][_seq.song['cur_track']].get('sample_dir', '') if _seq else ''
    cur = cur if cur and os.path.isdir(cur) else ''
    loc = f' default location (POSIX file "{cur}")' if cur else ''
    f = _dialog('open', (
        'tell application "System Events" to activate\n'
        'POSIX path of (choose file with prompt "Pick a sample" '
        f'{loc})'), directory=cur)
    path = (os.path.dirname(f) + '/') if f else ''
    return Response(json.dumps({'path': path}), mimetype='application/json')


@app.route('/api/song', methods=['GET', 'POST'])
def _api_song():
    if request.method == 'POST':
        data = request.get_json(force=True, silent=True) or {}
        try:
            _seq.load_from_dict(data)
            _poke()
            return Response('{"ok":true}', mimetype='application/json')
        except Exception as e:
            return Response(json.dumps({'ok':False,'error':str(e)}),
                            mimetype='application/json', status=400)
    # GET → devuelve song completo para download
    return Response(json.dumps(_seq.song, indent=2),
                    mimetype='application/json',
                    headers={'Content-Disposition': 'attachment; filename="song.json"'})


_MUTATING_CMDS = {'insert_note','insert_cc','insert_prog','insert_bank',
                   'delete','delete_event','copy','paste','duplicate','edit',
                   'clear_field',
                   'transpose','insert_bars','delete_bars','quantize',
                   'copy_range','loop_range','erase_range','transform',
                   'set_routing','set_routing_both','set_track_type','set_track_port',
                   'toggle_mute','toggle_solo','goto_bar','set_bpm',
                   'new','retro_capture','retro_capture_laps','toggle_triplet','toggle_dotted','set_res',
                   'res'}
# Los que no destruyen el song (selección, navegación, etc.) no pushean undo
_UNDO_CMDS = _MUTATING_CMDS - {'copy','edit'}


@app.route('/api/cmd', methods=['POST'])
def _api_cmd():
    data = request.get_json(force=True, silent=True) or {}
    cmd = data.get('cmd')
    if cmd not in ('select_event', 'ui_shift'):
        extra = f" {data}" if cmd == 'key_debug' else ''
        print(f"[CMD] {cmd} running={_seq.running} loop={_seq.loop_on} rec={_seq.recording}{extra}")
    if cmd in _UNDO_CMDS:
        _seq.push_undo()
    if cmd == 'select_track':
        _seq.select_track(int(data.get('t', 0)))
    elif cmd == 'nav_event':
        _seq.nav_event(data.get('dir', ''))
    elif cmd == 'nav_event_in_step':
        _seq.nav_event_in_step(data.get('dir', 'next'))
    elif cmd == 'select_event':
        _f = data.get('field')
        _seq.select_event(int(data.get('idx', 0)),
                          field=int(_f) if _f is not None else None)
    elif cmd == 'audition':
        _seq._preview_event(_seq._selected_event())
    elif cmd == 'arm_note_capture':
        _seq._modal_capture_armed = bool(data.get('armed', True))
        if data.get('clear', False):
            _seq._modal_captured_note = None
    elif cmd == 'preview_routing':
        _seq.preview_routing(int(data.get('program', 0)), int(data.get('bank', 0)))
    elif cmd == 'set_routing_both':
        fn = (_seq.set_track_routing_all if str(data.get('scope', '')).lower() == 'track'
              else _seq.set_routing_both)
        fn(int(data.get('program', 0)), int(data.get('bank', 0)),
           prog_only=str(data.get('apply', '')).upper().startswith('PROG'))
    elif cmd == 'ui_shift':
        _seq._ui_shift = bool(data.get('on'))
    elif cmd == 'set_routing':
        v = data.get('value')
        _seq.set_routing(int(data.get('idx', 0)),
                          data.get('key', ''),
                          v if v is None else int(v))
    elif cmd == 'set_track_port':
        _seq.set_track_port(int(data.get('port', 0)))
    elif cmd == 'toggle_mute':
        _seq.toggle_mute()
    elif cmd == 'toggle_solo':
        _seq.toggle_solo()
    elif cmd == 'set_track_type':
        rc = None
        if 'recall' in data:
            rc = (str(data['recall']).lower() == 'on',
                  data.get('recall_prog', 0), data.get('recall_bank', 0))
        ch = data.get('channel')
        _seq.set_track_type(data.get('type', 'midi'),
                             sample_dir=data.get('sample_dir'), recall=rc,
                             out_name=data.get('out'),
                             channel=(int(ch) - 1) if ch is not None else None,
                             vol=data.get('vol'))
    elif cmd == 'refresh_outs':
        _seq.refresh_outs()
    elif cmd == 'send_recall':
        _seq.send_recall()
    elif cmd == 'next_sample':
        _seq.next_sample(int(data.get('delta', 1)))
    elif cmd == 'nav_field':
        _seq.nav_field(data.get('dir', ''))
    elif cmd == 'locator':
        _seq.move_locator(data.get('dir', ''))
    elif cmd == 'res':
        _seq.change_resolution(data.get('dir', ''))
    elif cmd == 'set_res':
        _seq.set_resolution(data.get('res', 16))
    elif cmd == 'toggle_triplet':
        _seq.toggle_triplet()
    elif cmd == 'toggle_dotted':
        _seq.toggle_dotted()
    elif cmd == 'delete':
        _seq.delete_selected(all_tracks=bool(data.get('all', False)))
    elif cmd == 'delete_event':
        _seq.delete_current_event()
    elif cmd == 'copy':
        _seq.copy_selected(all_tracks=bool(data.get('all', False)),
                           single=bool(data.get('single', False)))
    elif cmd == 'paste':
        _seq.paste_at_locator(all_tracks=bool(data.get('all', False)))
    elif cmd == 'duplicate':
        _seq.duplicate_selected(all_tracks=bool(data.get('all', False)),
                                single=bool(data.get('single', False)))
    elif cmd == 'extend_sel':
        _seq.extend_selection(data.get('dir', 'down'),
                              granularity=data.get('gran', 'step'))
    elif cmd == 'clear_sel':
        _seq.clear_selection()
    elif cmd == 'transpose':
        _seq.transpose(int(data.get('semi', 0)),
                       all_tracks=bool(data.get('all', False)))
    elif cmd == 'insert_bars':
        _seq.insert_bars(int(data.get('n', 1)))
    elif cmd == 'delete_bars':
        _seq.delete_bars(int(data.get('n', 1)))
    elif cmd == 'save':
        _seq.save()
    elif cmd == 'new':
        _seq.new_song()
    elif cmd == 'set_bpm':
        _seq.set_bpm(float(data.get('bpm', 120)))
    elif cmd == 'quantize':
        _seq.quantize(all_tracks=bool(data.get('all', False)))
    elif cmd == 'cycle_port':
        slot = data.get('slot', '')
        if slot == 'skin':
            _seq.cycle_skin()
        elif slot == 'feel':
            _seq.cycle_feel()
        else:
            _seq.cycle_port(slot)
    elif cmd == 'toggle_macro':
        _seq.toggle_view()
    elif cmd == 'undo':
        _seq.undo()
    elif cmd == 'redo':
        _seq.redo()
    elif cmd == 'sysex_capture':
        _seq.sysex_capture()
    elif cmd == 'sysex_send':
        _seq.send_sysex(None if data.get('all') else _seq.song['cur_track'])
    elif cmd == 'sysex_clear':
        with _seq._lock:
            _seq.song['tracks'][_seq.song['cur_track']].pop('sysex', None)
            _seq.dirty = True
    elif cmd == 'set_scout_cc':
        cc = data.get('cc')
        _seq.scout_cc = None if cc is None else max(0, min(127, int(cc)))
    elif cmd == 'set_track_synth':
        with _seq._lock:
            _seq.song['tracks'][_seq.song['cur_track']]['synth'] = data.get('name')
    elif cmd == 'toggle_click':
        _seq.toggle_click()
    elif cmd == 'toggle_loop':
        _seq.toggle_loop()
    elif cmd == 'set_loop_playback':
        _seq.set_loop_playback(data.get('from_bar',1), data.get('to_bar',2))
    elif cmd == 'insert_note':
        _seq.insert_at_locator(int(data.get('note', 60)),
                                int(data.get('vel', 100)))
    elif cmd == 'insert_cc':
        _seq.insert_cc(int(data.get('cc', 74)), int(data.get('val', 64)))
    elif cmd == 'insert_prog':
        _seq.insert_prog(int(data.get('program', 0)))
    elif cmd == 'insert_bank':
        _seq.insert_bank(int(data.get('msb', 0)))
    elif cmd == 'edit':
        _seq.edit_field(delta=int(data.get('delta', 0)))
    elif cmd == 'clear_field':
        _seq.clear_field()
    elif cmd == 'cycle_ev_filter':
        _seq.cycle_ev_filter()
    elif cmd == 'retro_capture_laps':
        _seq.retro_capture_laps()
    elif cmd == 'retro_capture':
        _seq.retro_capture()
    elif cmd == 'toggle_record':
        _seq.toggle_record()
    elif cmd == 'play':
        _seq.toggle_play()
    elif cmd == 'stop':
        _seq.stop()
    elif cmd == 'rewind':
        _seq.rewind()
    elif cmd == 'fast_forward':
        _seq.fast_forward()
    elif cmd == 'goto_bar':
        _seq.goto_bar(int(data.get('bar', 1)))
    elif cmd == 'copy_range':
        _seq.copy_range(from_bar=data.get('from_bar',1),
                        to_bar=data.get('to_bar',2),
                        from_track=data.get('from_track',1),
                        to_track=data.get('to_track',1),
                        times=data.get('times',1),
                        mode=data.get('mode','merge'),
                        tick_start=data.get('tick_start'),
                        tick_end=data.get('tick_end'),
                        dest_bar=data.get('dest_bar'),
                        dest_step=data.get('dest_step'))
    elif cmd == 'loop_range':
        _seq.loop_range(from_bar=data.get('from_bar',1),
                        to_bar=data.get('to_bar',2),
                        times=data.get('times',2),
                        mode=data.get('mode','merge'),
                        tick_start=data.get('tick_start'),
                        tick_end=data.get('tick_end'),
                        track_idx=data.get('track'))
    elif cmd == 'transform':
        op = data.get('op', '')
        ti = data.get('track')
        ts = data.get('tick_start')
        te = data.get('tick_end')
        if op == 'move':
            _seq.transform_move(from_bar=data.get('from_bar',1),
                                 to_bar=data.get('to_bar',2),
                                 src_track=data.get('src_track', 1),
                                 dst_track=data.get('dst_track', 2),
                                 tick_start=ts, tick_end=te)
        else:
            params = {}
            for k in ('from_vel','to_vel','timing_ticks','vel_amount',
                       'root','percent','length_steps','shift_ticks',
                       'chop_steps','start_pct','attack_ms','release_ms',
                       'note_range','len_min','len_max','rtch_max'):
                if k in data: params[k] = int(data[k])
            for k in ('scale','direction'):
                if k in data: params[k] = str(data[k])
            if 'reverse_on' in data:
                params['reverse_on'] = data['reverse_on'] in ('on', True, 1, 'ON')
            if 'factor' in data:
                params['factor'] = float(data['factor']) / 100.0
            if 'chop_gate' in data:
                params['chop_gate'] = float(data['chop_gate']) / 100.0
            _seq.transform_range(op,
                                  from_bar=data.get('from_bar',1),
                                  to_bar=data.get('to_bar',2),
                                  track_idx=ti,
                                  tick_start=ts, tick_end=te,
                                  **params)
    elif cmd == 'erase_range':
        ti = data.get('track')
        _seq.erase_range(from_bar=data.get('from_bar',1),
                          to_bar=data.get('to_bar',2),
                          track_idx=ti,
                          event_type=data.get('event_type', 'all'),
                          note_lo=int(data.get('note_lo', 0)),
                          note_hi=int(data.get('note_hi', 127)),
                          cc_num=int(data.get('cc_num', -1)),
                          tick_start=data.get('tick_start'),
                          tick_end=data.get('tick_end'))
    if cmd in _MUTATING_CMDS:
        _seq.dirty = True
    _poke()
    return Response('{}', mimetype='application/json')


# ── HTML inline ─────────────────────────────────────────────────────────────
_VISUAL_HTML = r'''<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>rrrlinear</title>
<meta name="viewport" content="width=device-width,initial-scale=1,user-scalable=yes">
<style>
@font-face{font-family:'Disket Mono';src:url('/font/disket-mono.ttf') format('truetype');font-weight:400;font-style:normal}
*{margin:0;padding:0;box-sizing:border-box}
html,body{width:100%;height:100%;overflow:hidden;background:#0a0a0a;
  font-family:'Disket Mono',monospace;user-select:none;color:#fff;
  letter-spacing:0.04em}
#root{position:absolute;width:1440px;height:920px;transform-origin:top left;left:0;top:0}

/* ── Header (compacto) ── */
#hdr{position:absolute;left:32px;top:24px;right:32px;height:72px;
  display:flex;align-items:center;justify-content:space-between}
#hdr-title{height:72px;display:flex;align-items:center;color:#FFFFFF}
#logo{height:24px;width:auto;display:block}
#hdr-locator{font-size:60px;line-height:72px;color:#FFD13A;letter-spacing:6px;
  transition:color .12s;font-weight:400}
#hdr-locator.playing{color:#5BD075}
#hdr-right{display:flex;align-items:center;gap:22px}
.vbadge{display:inline-block;margin-left:18px;padding:0 10px;font-size:0.6em;line-height:1.5;text-decoration:none;vertical-align:middle;border:2px solid #3A4A53;color:#5E6E77;border-radius:4px;letter-spacing:2px}
.vbadge.on{border-color:#F2C94C;color:#F2C94C}
#hdr-res{font-size:22px;line-height:72px;color:#8C9AA3;letter-spacing:2px}
#hdr-loop{font-size:24px;line-height:72px;color:#3A4A53;letter-spacing:1px;
  transition:color .2s}
#hdr-loop.on{color:#5BD075;text-shadow:0 0 10px rgba(91,208,117,0.6)}
#hdr-click{font-size:13px;line-height:72px;color:#3A4A53;letter-spacing:2px;transition:color .2s}
#hdr-click.on{color:#F2C94C;text-shadow:0 0 10px rgba(242,201,76,0.6)}
#hdr-rec{width:14px;height:14px;border-radius:50%;background:#FF3344;opacity:0.22;
  transition:opacity .2s}
#hdr-rec.on{opacity:1;animation:rec-blink 1s ease-in-out infinite}
@keyframes rec-blink{0%,100%{opacity:1}50%{opacity:0.4}}
#hdr-bpm{font-size:34px;line-height:72px;color:#FFFFFF;letter-spacing:2px}

/* ── Ribbon (10 slots) ── */
#ribbon{position:absolute;left:32px;top:108px;right:32px;height:78px;
  display:grid;grid-template-columns:repeat(10,1fr);gap:6px}
.rb-cell{position:relative;display:flex;flex-direction:column;padding:0 4px;
  justify-content:space-between}
.rb-v{font-size:24px;line-height:30px;color:#A8B0B8;white-space:nowrap;
  letter-spacing:1px}
.rb-cell.sel .rb-v{color:#FFB73A}
.rb-cell.disabled .rb-v{color:#3A4A53}
.rb-n{font-size:13px;line-height:18px;color:#8C9AA3;letter-spacing:2px;
  margin-top:6px}
.rb-cell.sel .rb-n{color:#FFB73A;
  text-decoration:underline;text-decoration-color:#FFB73A;
  text-underline-offset:4px;text-decoration-thickness:1px}
.rb-cell.disabled .rb-n{color:#3A4A53}
.rb-cell.inherited .rb-v{color:#55656E}
.rb-cell.inherited.disabled .rb-n{color:#55656E}

/* ── Track header (compacto) ── */
#trk-hdr{position:absolute;left:32px;top:278px;font-size:22px;line-height:28px;
  color:#FFFFFF;letter-spacing:3px;
  text-decoration:underline;text-underline-offset:5px;text-decoration-thickness:1px}
#trk-tabs{position:absolute;right:32px;top:280px;font-size:16px;color:#5A6A73;
  letter-spacing:3px;line-height:24px}
#trk-tabs span{padding:0 7px;color:#3A4A53;transition:color .15s}
#trk-tabs span.has{color:#A8B0B8}
#trk-tabs span.act{color:#FFD13A}
#trk-tabs span.muted{color:#5A3A3A;text-decoration:line-through}
#trk-tabs span.solo{color:#3AC0E0;text-shadow:0 0 6px rgba(58,192,224,0.6)}

/* ── Event list ── */
#evlist-hdr{position:absolute;left:32px;top:314px;right:32px;height:18px;
  display:grid;
  grid-template-columns:130px 60px 70px 70px 60px 70px 70px 70px 50px 70px 60px 60px;
  gap:12px;padding:0 8px;font-size:10px;color:#5A6A73;letter-spacing:2px;
  align-items:end}
#evlist-hdr .routing{color:#3AC0E0}
#evlist{position:absolute;left:32px;top:332px;right:32px;bottom:56px;
  overflow:hidden;font-size:17px;line-height:26px;color:#E0E4E8;
  letter-spacing:1px}
.ev-row{display:grid;
  grid-template-columns:130px 60px 70px 70px 60px 70px 70px 70px 50px 70px 60px 60px;
  gap:12px;padding:0 8px;white-space:nowrap;align-items:baseline}
.ev-cell.routing{color:#3AC0E0}
.ev-cell.routing:empty::before{content:'—';color:#2A4A53;font-size:12px}
.ev-row.sel{background:rgba(255,209,58,0.05)}
.ev-row.in-sel{background:rgba(91,208,117,0.10)}
.ev-row.in-sel.sel{background:rgba(255,209,58,0.10)}
.ev-row.follow{box-shadow:inset 4px 0 0 #5A6A73}
.ev-row.cur{background:rgba(255,209,58,0.18);box-shadow:inset 4px 0 0 #FFD13A}
.ev-row.cur.in-sel{background:linear-gradient(90deg, rgba(255,209,58,0.18) 60%, rgba(91,208,117,0.18))}
.ev-row.empty{color:#3A4A53}
.ev-row.empty .ev-cell:first-child{color:#5A6A73}
.ev-cell{position:relative;padding:0 2px;overflow:hidden;text-overflow:clip}
.ev-cell.kind{color:#8C9AA3}
.ev-row.sel .ev-cell.sel-col{outline:2px solid #3AC0E0;outline-offset:1px;
  background:rgba(58,192,224,0.08)}
.ev-empty{color:#3A4A53;padding:8px 0;font-size:14px;letter-spacing:2px}


/* ── Skin: QX3 (LCD ámbar genuino sobre carcasa negra mate) ── */
@font-face{font-family:'LCD';src:url('/font/disket-mono.ttf') format('truetype')}
body.skin-qx3{background:#000;}
body.skin-qx3 #root{background:#1a1a1a;
  background-image:linear-gradient(180deg, #2a2a2a 0%, #1a1a1a 30%, #0d0d0d 100%);
  box-shadow:inset 0 0 80px rgba(0,0,0,0.8)}

/* LCD: fondo ámbar real, texto oscuro */
body.skin-qx3 #hdr{
  background:#c89312;
  background-image:linear-gradient(180deg, #d4a020 0%, #c89312 100%);
  border:4px solid #0a0a0a;
  border-radius:4px;
  padding:0 32px;
  box-shadow:inset 0 0 24px rgba(140,90,0,0.4),
              0 4px 12px rgba(0,0,0,0.6),
              0 0 30px rgba(255,179,0,0.15);
  font-family:'LCD',monospace}
body.skin-qx3 #hdr-title{color:#2a1a00;text-shadow:0 0 2px rgba(0,0,0,0.3);
  letter-spacing:4px;font-weight:700}
body.skin-qx3 #hdr-locator{color:#1a0a00;text-shadow:0 0 4px rgba(255,179,0,0.4);
  font-weight:700}
body.skin-qx3 #hdr-locator.playing{color:#0a3a00;
  text-shadow:0 0 8px rgba(127,255,0,0.6)}
body.skin-qx3 #hdr-bpm{color:#2a1a00;font-weight:700}
body.skin-qx3 #hdr-res{color:#5a3500}
body.skin-qx3 #hdr-rec{background:#cc0000;
  box-shadow:0 0 8px rgba(204,0,0,0.6), inset 0 -2px 4px rgba(0,0,0,0.4)}
body.skin-qx3 #hdr-rec.on{background:#FF1010;
  box-shadow:0 0 14px rgba(255,30,30,0.9), inset 0 -2px 4px rgba(0,0,0,0.3)}

/* Ribbon (DATA/TRACK LEDs style row) - texto sobre fondo carcasa */
body.skin-qx3 #ribbon{padding:0 8px}
body.skin-qx3 #ribbon .rb-v{color:#5a3a10;text-shadow:0 0 2px rgba(255,179,0,0.2)}
body.skin-qx3 #ribbon .rb-cell.sel .rb-v{color:#FFB300;
  text-shadow:0 0 10px rgba(255,179,0,0.8)}
body.skin-qx3 #ribbon .rb-n{color:#9a7820;letter-spacing:3px}
body.skin-qx3 #ribbon .rb-cell.sel .rb-n{color:#FFD040;
  text-decoration-color:#FFD040}
body.skin-qx3 #ribbon .rb-cell.disabled .rb-v,
body.skin-qx3 #ribbon .rb-cell.disabled .rb-n{color:#3a2a10}

/* TRK header */
body.skin-qx3 #trk-hdr{color:#FFB300;
  text-shadow:0 0 8px rgba(255,179,0,0.5);
  text-decoration-color:#FFB300}

/* LED row (tracks) */
body.skin-qx3 #trk-tabs{
  padding:8px 12px;
  background:#0a0a0a;
  border:2px solid #2a2a2a;
  border-radius:4px;
  box-shadow:inset 0 0 8px rgba(0,0,0,0.8)}
body.skin-qx3 #trk-tabs span{
  color:#1a3a00;
  padding:0 10px;
  text-shadow:0 0 2px rgba(0,0,0,0.5)}
body.skin-qx3 #trk-tabs span.has{
  color:#7FFF00;
  text-shadow:0 0 6px rgba(127,255,0,0.9),
              0 0 14px rgba(127,255,0,0.5)}
body.skin-qx3 #trk-tabs span.act{
  color:#FFC840;
  text-shadow:0 0 8px rgba(255,200,64,0.9),
              0 0 14px rgba(255,179,0,0.7)}
body.skin-qx3 #trk-tabs span.muted{color:#5a1a1a}

/* Event list = LCD secundario ámbar */
body.skin-qx3 #evlist{
  color:#1a0a00;
  background:#c89312;
  background-image:linear-gradient(180deg, #d4a020 0%, #c89312 100%);
  border:4px solid #0a0a0a;
  border-radius:4px;
  padding:8px 16px;
  box-shadow:inset 0 0 24px rgba(140,90,0,0.4),
              0 4px 12px rgba(0,0,0,0.6),
              0 0 30px rgba(255,179,0,0.10);
  font-family:'LCD',monospace;font-weight:700}
body.skin-qx3 .ev-row.cur{
  background:rgba(255,255,255,0.20);
  box-shadow:inset 8px 0 0 #1a0a00}
body.skin-qx3 .ev-row.follow{box-shadow:inset 8px 0 0 #6a4500}
body.skin-qx3 .ev-row.in-sel{background:rgba(40,120,0,0.25)}
body.skin-qx3 .ev-row.empty{color:#8a6510}
body.skin-qx3 .ev-cell.kind{color:#3a2510}

/* Footer */
body.skin-qx3 #ftr{color:#5a4015}
body.skin-qx3 #ftr-status{color:#9a7820}
body.skin-qx3 #ftr-status[data-s="DIRTY"]{color:#FFB300}
body.skin-qx3 #ftr-status[data-s="PLAYING"], body.skin-qx3 #ftr-status[data-s="LOOP"]{color:#7FFF00}
body.skin-qx3 #ftr-status[data-s="REC"], body.skin-qx3 #ftr-status[data-s="REC ●"]{color:#FF4040}
body.skin-qx3 .kbd{color:#c89312}

/* Overlays */
body.skin-qx3 #goto{background:#c89312;
  background-image:linear-gradient(180deg, #d4a020 0%, #c89312 100%);
  border:4px solid #0a0a0a;color:#1a0a00;
  box-shadow:0 8px 24px rgba(0,0,0,0.8)}
body.skin-qx3 #goto-lbl{color:#1a0a00}
body.skin-qx3 #goto-buf{color:#0a3a00;text-shadow:0 0 4px rgba(127,255,0,0.5)}
body.skin-qx3 #conf{background:#1a1a1a;border:3px solid #c89312;
  box-shadow:0 0 30px rgba(255,179,0,0.2)}
body.skin-qx3 #conf-hdr{color:#FFB300;text-shadow:0 0 8px rgba(255,179,0,0.5)}
body.skin-qx3 .cf-row{border-bottom-color:#2a2a2a}
body.skin-qx3 .cf-row:hover{background:#2a2010}
body.skin-qx3 .cf-row .cf-lbl{color:#9a7820}
body.skin-qx3 .cf-row .cf-val{color:#FFB300}

/* ── Settings overlay ── */
#conf{position:absolute;top:80px;left:120px;right:120px;bottom:80px;
  background:#0F0F0F;border:1px solid #FFD13A;padding:32px;display:none;z-index:60;
  border-radius:6px;box-shadow:0 12px 40px rgba(0,0,0,0.7)}
#conf.on{display:block}
#ccref{position:absolute;top:80px;right:16px;bottom:60px;width:660px;z-index:55;display:none;
  background:rgba(12,12,12,0.96);border:1px solid #3A4A53;border-radius:6px;padding:14px 16px;overflow:hidden}
#ccref.on{display:block}
#ccref-hdr{font-size:14px;color:#F2C94C;letter-spacing:3px;margin-bottom:10px;display:flex;justify-content:space-between}
#ccref-hdr .hint{color:#3A4A53;font-size:10px;letter-spacing:1px}
#ccref-body{column-count:3;column-gap:14px;font-size:10px;line-height:13px;height:calc(100% - 28px);column-fill:auto}
#ccref-body .sec{color:#5BD075;letter-spacing:2px;margin-top:6px;break-after:avoid}
#ccref-body .row{color:#8C9AA3;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;break-inside:avoid}
#ccref-body .row.sel{background:#F2C94C;color:#000}
#ccref-body .row.sel b{color:#000}
#ccref-body .row b{color:#fff;font-weight:400;display:inline-block;width:26px}
#conf-hdr{font-size:22px;color:#FFD13A;letter-spacing:4px;margin-bottom:24px}
.cf-row{display:flex;justify-content:space-between;align-items:center;
  padding:14px 0;border-bottom:1px solid #2a2a2a;cursor:pointer;
  font-size:17px;letter-spacing:2px}
.cf-row:hover{background:#1A1A1A}
.cf-row .cf-lbl{color:#8C9AA3}
.cf-row .cf-val{color:#FFFFFF}
#conf-hint{position:absolute;bottom:16px;left:32px;font-size:12px;color:#5A6A73;
  letter-spacing:2px}

/* ── Mini-tooltip (cambios de sample/PC/Bank) ── */
#flash{position:absolute;top:200px;left:50%;transform:translateX(-50%);
  background:#0F0F0F;border:1px solid #3AC0E0;padding:10px 24px;
  color:#3AC0E0;font-size:18px;letter-spacing:3px;border-radius:4px;
  opacity:0;transition:opacity .15s;pointer-events:none;z-index:65;
  font-family:'Disket Mono',monospace}
#flash.on{opacity:1}
#flash.warn{color:#FF6B4A;border-color:#FF6B4A}

/* ── Toast notification (SAVED flash) ── */
#toast{position:absolute;top:24px;left:50%;transform:translateX(-50%) translateY(-20px);
  background:#5BD075;color:#0a0a0a;padding:8px 20px;border-radius:4px;
  font-size:14px;letter-spacing:3px;font-weight:700;opacity:0;
  transition:opacity .2s,transform .2s;pointer-events:none;z-index:70;
  box-shadow:0 4px 12px rgba(91,208,117,0.4)}
#toast.on{opacity:1;transform:translateX(-50%) translateY(0)}

/* ── Modal genérico (JJOS-style) ── */
#modal{position:absolute;top:160px;left:50%;transform:translateX(-50%);
  background:#0F0F0F;border:1px solid #FFD13A;padding:24px 32px;
  display:none;color:#FFFFFF;letter-spacing:2px;z-index:55;
  border-radius:6px;box-shadow:0 12px 30px rgba(0,0,0,0.8);
  min-width:380px;font-family:'Disket Mono',monospace}
#modal.on{display:block}
#modal-title{font-size:18px;color:#FFD13A;letter-spacing:4px;margin-bottom:18px}
.mod-row{display:flex;justify-content:space-between;align-items:center;
  padding:8px 0;font-size:16px;border-bottom:1px solid #2a2a2a}
.mod-row.act .mod-lbl{color:#FFD13A}
.mod-row.act .mod-val{outline:2px solid #FFD13A;outline-offset:2px;
  background:rgba(255,209,58,0.10);padding:2px 8px;border-radius:2px}
.mod-lbl{color:#8C9AA3;letter-spacing:2px}
.mod-val{color:#FFFFFF;min-width:56px;text-align:right;padding:2px 8px}
.mod-row.readonly .mod-lbl, .mod-row.readonly .mod-val{color:#5A6A73}
.mod-btns{display:flex;justify-content:flex-end;gap:16px;margin-top:18px}
.mod-btn{font-size:14px;letter-spacing:3px;padding:6px 16px;border:1px solid #3A4A53;
  color:#8C9AA3;border-radius:2px;cursor:pointer}
.mod-btn.act{border-color:#FFD13A;color:#0F0F0F;background:#FFD13A}
#modal-hint{font-size:10px;color:#5A6A73;margin-top:12px;letter-spacing:2px}

/* ── Goto overlay ── */
#goto{position:absolute;left:50%;top:220px;transform:translateX(-50%);
  background:#0F0F0F;border:1px solid #FFD13A;padding:20px 32px;
  display:none;font-size:24px;color:#FFD13A;letter-spacing:4px;z-index:50;
  border-radius:4px;box-shadow:0 12px 30px rgba(0,0,0,0.7)}
#goto.on{display:block}
#goto-buf{color:#FFFFFF;min-width:64px;display:inline-block}

/* ── Overview ── */
#overview{position:absolute;left:32px;top:214px;right:32px;height:58px;
  background:#0d0d0d;border:1px solid #2a2a2a;border-radius:3px;
  display:flex;flex-direction:column;padding:3px 5px;gap:1px}
.ov-lane{flex:1;display:flex;gap:1px;position:relative}
.ov-lane.act{background:rgba(255,209,58,0.05)}
.ov-cell{flex:1;min-width:0;background:#1f2a33}
.ov-cell.has{background:#FFFFFF}
.ov-cell.bar{border-left:1px solid #3A4A53}
.ov-cell.muted{background:#3A1A1A}
#ov-cv{position:absolute;left:6px;right:6px;top:3px;bottom:3px;pointer-events:none}
.mc-cv{position:absolute;left:0;top:0;pointer-events:none;z-index:2}
#ov-sel{position:absolute;top:2px;bottom:2px;border:1px solid #3AC0E0;
  background:rgba(58,192,224,0.05);pointer-events:none;display:none}
#ov-loc{position:absolute;top:0;bottom:0;width:1px;background:#FFD13A;
  box-shadow:0 0 6px rgba(255,209,58,0.8);pointer-events:none}
#ov-ruler{position:absolute;left:38px;right:38px;top:198px;height:14px;
  font-size:10px;letter-spacing:1px;color:#55656E;pointer-events:none}
#ov-ruler span{position:absolute;top:0;transform:translateX(-1px);white-space:nowrap}
#ov-ruler span.sel{color:#3AC0E0}
#ov-ruler span.loc{color:#FFD13A}
.sel-badge{font-size:11px;color:#3AC0E0;letter-spacing:2px;margin-left:14px;vertical-align:middle}
#ov-label{position:absolute;left:32px;top:196px;font-size:11px;color:#3AC0E0;
  letter-spacing:2px;display:none}
#ov-label.on{display:none}

/* ── Macro view (8 columnas verticales) ── */
#macro{position:absolute;left:32px;top:320px;right:32px;bottom:56px;
  display:none;background:#0a0a0a;border:1px solid #2a2a2a;border-radius:4px;
  padding:24px 12px 12px 64px;overflow:hidden}
#mc-ruler{position:absolute;left:0;top:0;bottom:0;width:58px;pointer-events:none}
#mc-ruler span{position:absolute;right:6px;transform:translateY(-50%);
  font-size:10px;color:#55656E;letter-spacing:1px}
#mc-ruler span.bar{font-size:13px;color:#B8C4CA}
#mc-ruler span.loc{color:#FFD13A}
body.view-macro #evlist{display:none}
body.view-macro #macro{display:block}
body.view-macro #trk-hdr,
body.view-macro #trk-tabs{display:none}
#mc-grid{display:grid;grid-template-columns:repeat(8,1fr);gap:10px;height:100%;
  position:relative}
.mc-col{display:flex;flex-direction:column;gap:3px;background:#161616;
  border-radius:3px;padding:5px;position:relative}
.mc-col.act{background:#2a2210;outline:1px solid #FFD13A;
  box-shadow:0 0 6px rgba(255,209,58,0.25)}
.mc-col.muted{opacity:0.35}
.mc-col-lbl{position:absolute;top:-18px;left:50%;transform:translateX(-50%);
  font-size:13px;color:#8C9AA3;letter-spacing:2px}
.mc-col.act .mc-col-lbl{color:#FFD13A}
.mc-cell{flex:1;min-height:0;background:#1f2a33;border-radius:1px}
.mc-cell.has{background:#FFFFFF;box-shadow:0 0 4px rgba(255,255,255,0.45)}
.mc-cell.bar{border-top:1px solid #3A4A53}
.mc-cell.in-sel{background:#1a3a4a}
.mc-cell.in-sel.has{background:#5BD075;
  box-shadow:0 0 6px rgba(91,208,117,0.65)}
#mc-loc{position:absolute;left:58px;right:6px;height:2px;background:#FFD13A;
  box-shadow:0 0 8px rgba(255,209,58,0.95);pointer-events:none;z-index:3;
  border-radius:1px}
#mc-sel{position:absolute;left:58px;right:6px;
  border:2px solid #3AC0E0;background:rgba(58,192,224,0.08);
  pointer-events:none;display:none;z-index:1;border-radius:3px;
  box-shadow:0 0 8px rgba(58,192,224,0.3)}

/* ── Footer (JOB COMMAND TABLE style) ── */
#ftr{position:absolute;left:32px;right:32px;bottom:12px;height:54px;
  display:grid;grid-template-columns:repeat(8, 1fr);grid-auto-rows:18px;
  gap:0;font-size:9px;color:#8C9AA3;letter-spacing:1px;
  border:1px solid #2a2a2a;border-radius:3px;overflow:hidden;
  background:#0a0a0a;font-family:'Disket Mono',monospace}
.ftr-cell{display:flex;justify-content:space-between;align-items:center;
  padding:0 8px;border-right:1px solid #1a1a1a;border-bottom:1px solid #1a1a1a}
.ftr-cell .lbl{color:#5A6A73;text-transform:uppercase}
.ftr-cell .key{color:#A8B0B8}
#ftr-status-cell{grid-column:span 2;background:#101010;
  display:flex;justify-content:space-between;align-items:center;padding:0 10px}
#ftr-status-cell .lbl{color:#5A6A73}
#ftr-status{color:#A8B0B8;font-size:11px;letter-spacing:2px}
#ftr-status[data-s="DIRTY"]{color:#FFB73A}
#ftr-status[data-s="PLAYING"], #ftr-status[data-s="LOOP"]{color:#5BD075}
#ftr-status[data-s="REC"], #ftr-status[data-s="REC ●"]{color:#FF4466}
.kbd{color:#A8B0B8}

</style></head>
<body><div id="root">

  <div id="hdr">
    <div id="hdr-title"><svg id="logo" aria-label="linearrr" viewBox="0 0 277 43" fill="none" xmlns="http://www.w3.org/2000/svg"><defs><linearGradient id="logo-grad" gradientUnits="userSpaceOnUse" x1="0" y1="0" x2="277" y2="0"><stop offset="0" stop-color="#A3A3A3"/><stop offset="0.5" stop-color="#FFFFFF"/><stop offset="0.62" stop-color="#9C9C9C"/><stop offset="0.8" stop-color="#555555"/><stop offset="1" stop-color="#1C1C1C"/></linearGradient></defs><path d="M0 42.7014V0H8.65233V42.7014H0Z" fill="url(#logo-grad)"/><path d="M15.2092 42.7014V11.9444H23.8615V42.7014H15.2092ZM15.1495 6.86806V0.119443H23.9212V6.86806H15.1495Z" fill="url(#logo-grad)"/><path d="M30.4184 42.7014V11.9444H57.2107C60.7115 11.9444 63.2574 12.8204 64.8487 14.5722C66.4797 16.2843 67.2952 18.5537 67.2952 21.3806V42.7014H58.6429V22.3958C58.6429 20.0069 57.4494 18.8125 55.0626 18.8125H39.0707V42.7014H30.4184Z" fill="url(#logo-grad)"/><path d="M89.2934 43C83.9627 43 79.8056 41.6861 76.8221 39.0583C73.8385 36.3907 72.3467 32.4889 72.3467 27.3528C72.3467 22.1769 73.8385 18.275 76.8221 15.6472C79.8056 12.9796 83.9627 11.6458 89.2934 11.6458H104.211C107.712 11.6458 110.377 12.4819 112.207 14.1542C114.077 15.7866 115.012 18.1356 115.012 21.2014C115.012 27.4523 111.412 30.5778 104.211 30.5778H81.6554C82.4908 34.2806 85.0368 36.1319 89.2934 36.1319H113.46V43H89.2934ZM89.2934 18.5139C85.1959 18.5139 82.6699 20.2458 81.7151 23.7097H103.793C104.589 23.7097 105.206 23.4708 105.643 22.9931C106.121 22.5153 106.359 21.8583 106.359 21.0222C106.359 19.35 105.504 18.5139 103.793 18.5139H89.2934Z" fill="url(#logo-grad)"/><path d="M128.566 42.7014C125.344 42.7014 122.878 41.8852 121.167 40.2528C119.457 38.6204 118.601 36.2912 118.601 33.2653C118.601 30.2792 119.457 27.9699 121.167 26.3375C122.878 24.7051 125.344 23.8889 128.566 23.8889H151.48V22.4556C151.48 20.0269 150.287 18.8125 147.9 18.8125H122.599V11.9444H150.167C153.787 11.9444 156.353 12.7806 157.865 14.4528C159.377 16.0852 160.132 18.3944 160.132 21.3806V42.7014H128.566ZM130.118 35.8333H151.48V30.7569H130.118C129.362 30.7569 128.765 30.9958 128.328 31.4736C127.93 31.9116 127.731 32.5088 127.731 33.2653C127.731 34.0218 127.93 34.6389 128.328 35.1167C128.765 35.5944 129.362 35.8333 130.118 35.8333Z" fill="url(#logo-grad)"/><path d="M166.718 42.7014V11.9444H190.229C193.69 11.9444 196.236 12.8204 197.867 14.5722C199.498 16.2843 200.313 18.5537 200.313 21.3806V27.7708H191.541V22.4556C191.541 20.0667 190.348 18.8722 187.961 18.8722H175.49V42.7014H166.718Z" fill="url(#logo-grad)"/><path d="M205.062 42.7014V11.9444H228.572C232.033 11.9444 234.579 12.8204 236.21 14.5722C237.841 16.2843 238.657 18.5537 238.657 21.3806V27.7708H229.885V22.4556C229.885 20.0667 228.691 18.8722 226.305 18.8722H213.833V42.7014H205.062Z" fill="url(#logo-grad)"/><path d="M243.405 42.7014V11.9444H266.916C270.377 11.9444 272.922 12.8204 274.553 14.5722C276.185 16.2843 277 18.5537 277 21.3806V27.7708H268.228V22.4556C268.228 20.0667 267.035 18.8722 264.648 18.8722H252.177V42.7014H243.405Z" fill="url(#logo-grad)"/></svg></div>
    <div id="hdr-locator">001.01.16</div>
    <div id="hdr-right">
      <div id="hdr-res">1/16</div>
      <div id="hdr-click">CLK</div>
      <div id="hdr-loop">&#8634;</div>
      <div id="hdr-rec"></div>
      <div id="hdr-bpm">120</div>
    </div>
  </div>

  <div id="ribbon"></div>

  <div id="ov-label">SELECTION</div>
  <div id="ov-ruler"></div>
  <div id="overview">
    <canvas id="ov-cv"></canvas>
    <div id="ov-loc"></div>
    <div id="ov-sel"></div>
  </div>

  <div id="trk-hdr">TRK1</div>
  <div id="trk-tabs">
    <span data-t="0" class="act">1</span><span data-t="1">2</span><span data-t="2">3</span>
    <span data-t="3">4</span><span data-t="4">5</span><span data-t="5">6</span>
    <span data-t="6">7</span><span data-t="7">8</span>
  </div>

  <div id="evlist-hdr">
    <div>LOC</div><div></div><div>NOTE</div><div>VEL</div><div>LEN</div>
    <div>VOL</div><div>MICRO</div><div>GATE</div><div>RTCH</div><div>RDIV</div>
    <div class="routing">PROG</div><div class="routing">BANK</div>
  </div>
  <div id="evlist"></div>
  <div id="macro">
    <div id="mc-ruler"></div>
    <div id="mc-grid"></div>
    <div id="mc-loc"></div>
    <div id="mc-sel"></div>
  </div>

  <div id="toast">SAVED ✓</div>
  <div id="flash"></div>
  <div id="goto"><span id="goto-lbl">GOTO BAR: </span><span id="goto-buf"></span>_</div>

  <div id="modal">
    <div id="modal-title">—</div>
    <div id="modal-fields"></div>
    <div id="modal-hint">TAB field · ↑↓ value · ENTER ok · ESC cancel</div>
  </div>

  <div id="ccref"><div id="ccref-hdr"><span id="ccref-name"></span><span class="hint">↑↓ KNOB CC · ? NEXT · ESC CLOSE</span></div>
    <div id="ccref-body"></div></div>

  <div id="conf">
    <div id="conf-hdr">SETTINGS</div>
    <div id="conf-rows"></div>
    <div id="conf-hint">CLICK ROW TO CYCLE PORT · ESC TO CLOSE</div>
  </div>

  <div id="ftr">
    <div class="ftr-cell"><span class="lbl">TRK</span><span class="key">1-8</span></div>
    <div class="ftr-cell"><span class="lbl">PLAY</span><span class="key">SPC</span></div>
    <div class="ftr-cell"><span class="lbl">REW</span><span class="key">0</span></div>
    <div class="ftr-cell"><span class="lbl">REC</span><span class="key">R</span></div>
    <div class="ftr-cell"><span class="lbl">LOOP</span><span class="key">&#8984;L</span></div>
    <div class="ftr-cell"><span class="lbl">CLICK</span><span class="key">&#8984;K</span></div>
    <div class="ftr-cell"><span class="lbl">SAVE</span><span class="key">&#8984;S</span></div>
    <div class="ftr-cell"><span class="lbl">MIDI</span><span class="key">&#8984;E</span></div>
    <div class="ftr-cell"><span class="lbl">SYSEX</span><span class="key">&#8984;Y</span></div>
    <div class="ftr-cell"><span class="lbl">OPEN</span><span class="key">&#8984;O</span></div>
    <div class="ftr-cell"><span class="lbl">SETTINGS</span><span class="key">&#8984;,</span></div>

    <div class="ftr-cell"><span class="lbl">LOCATOR</span><span class="key">&#8593;&#8595;</span></div>
    <div class="ftr-cell"><span class="lbl">SEL STEP</span><span class="key">&#8679;&#8593;&#8595;</span></div>
    <div class="ftr-cell"><span class="lbl">FIELD</span><span class="key">&#8592;&#8594;</span></div>
    <div class="ftr-cell"><span class="lbl">RES</span><span class="key">&#8997;n</span></div>
    <div class="ftr-cell"><span class="lbl">TRIPLET</span><span class="key">&#8997;T</span></div>
    <div class="ftr-cell"><span class="lbl">DOTTED</span><span class="key">.</span></div>
    <div class="ftr-cell"><span class="lbl">GOTO</span><span class="key">&#8679;nnn</span></div>
    <div class="ftr-cell"><span class="lbl">TRANSP</span><span class="key">&lt; &gt;</span></div>

    <div class="ftr-cell"><span class="lbl">COPY EV</span><span class="key">C</span></div>
    <div class="ftr-cell"><span class="lbl">COPY BARS</span><span class="key">B</span></div>
    <div class="ftr-cell"><span class="lbl">LOOP PLAY</span><span class="key">L</span></div>
    <div class="ftr-cell"><span class="lbl">ERASE</span><span class="key">E</span></div>
    <div class="ftr-cell"><span class="lbl">INS BARS</span><span class="key">I</span></div>
    <div class="ftr-cell"><span class="lbl">QUANTIZE</span><span class="key">Q</span></div>
    <div class="ftr-cell"><span class="lbl">AUDITION</span><span class="key">A</span></div>
    <div class="ftr-cell"><span class="lbl">SAMPLE &#177;</span><span class="key">N/&#8679;N</span></div>
    <div class="ftr-cell"><span class="lbl">TRANSFORM</span><span class="key">X</span></div>
    <div class="ftr-cell"><span class="lbl">MUTE/SOLO</span><span class="key">M/S</span></div>
    <div id="ftr-status-cell"><span class="lbl" id="ftr-song">UNTITLED</span><span id="ftr-status">SAVED</span></div>
  </div>
  <span id="ftr-name" style="display:none">UNTITLED</span>

</div>
<script>
function fitRoot(){
  const r=document.getElementById('root');
  const sw=window.innerWidth, sh=window.innerHeight;
  const s=Math.min(sw/1440, sh/920);
  r.style.transform='scale('+s+')';
  r.style.left=((sw-1440*s)/2)+'px';
  r.style.top=((sh-920*s)/2)+'px';
}
fitRoot();window.addEventListener('resize',fitRoot);

function renderRibbon(slots, curField){
  const c=document.getElementById('ribbon');
  c.innerHTML='';
  slots.forEach((s,i)=>{
    const el=document.createElement('div');
    el.className='rb-cell'+(i===curField?' sel':'')+(s.disabled?' disabled':'')+(s.inherited?' inherited':'');
    el.innerHTML='<div class="rb-v">'+s.value+'</div><div class="rb-n">'+s.label+'</div>';
    if(!s.disabled){
      el.style.cursor='pointer';
      el.onclick = () => {
        const cur = (_state && _state.cur_event) >= 0 ? _state.cur_event : null;
        if(cur !== null && cur >= 0) cmd({cmd:'select_event', idx: cur, field: i});
      };
    }
    c.appendChild(el);
  });
}

function renderEvents(evs, curRow, curField, followRow){
  const c=document.getElementById('evlist');
  c.innerHTML='';
  if(!evs.length){
    c.innerHTML='<div class="ev-empty">— NO EVENTS · PLAY A MIDI NOTE —</div>';
    return;
  }
  // Field index → columna (LOC=0, KIND=1, NOTE=2, VEL=3, LEN=4, VOL=5, MICRO=6, GATE=7, RTCH=8, RDIV=9)
  const fieldToCol={0:2, 1:3, 2:4, 3:5, 4:6, 5:7, 6:8, 7:9, 8:10, 9:11};
  let curCount = 0;
  evs.forEach((ev,i)=>{
    const sel=(i===curRow);
    const row=document.createElement('div');
    const classes=['ev-row'];
    if(sel) classes.push('sel');
    if(ev.is_cur) { classes.push('cur'); curCount++; }
    if(ev.empty) classes.push('empty');
    if(ev.in_sel) classes.push('in-sel');
    if(i===followRow && curRow<0) classes.push('follow');
    row.className=classes.join(' ');
    // colToField inverso de fieldToCol (cols 2-9 → fields 0-7)
    const colToField={2:0, 3:1, 4:2, 5:3, 6:4, 7:5, 8:6, 9:7, 10:8, 11:9};
    const routingCols={10:'program', 11:'bank'};
    (ev.cells||[]).forEach((txt,ci)=>{
      const cell=document.createElement('div');
      let cls = 'ev-cell'+(ci===1?' kind':'');
      if(routingCols[ci]) cls += ' routing';
      cell.className = cls;
      if(sel && !ev.empty && fieldToCol[curField]===ci) cell.classList.add('sel-col');
      cell.textContent=txt;
      if(ev.ev_idx >= 0){
        cell.style.cursor='pointer';
        cell.onclick = () => {
          // Click selecciona evento + field. Para routing cols + ya están mapeadas.
          const payload = {cmd:'select_event', idx: ev.ev_idx};
          if(colToField[ci] !== undefined) payload.field = colToField[ci];
          cmd(payload);
        };
      }
      row.appendChild(cell);
    });
    c.appendChild(row);
  });
  // Sin scroll: la ventana es fija y el locator se centra desde backend
  if(curCount === 0) console.warn('[DEBUG] no row has is_cur=true. locator_tick=', _state && _state.locator_tick, 'res=', _state && _state.resolution);
}

let _confOpen = false;
function renderConf(settings){
  const rows = document.getElementById('conf-rows');
  rows.innerHTML='';
  (settings||[]).forEach(s=>{
    const el = document.createElement('div');
    el.className='cf-row';
    el.innerHTML='<span class="cf-lbl">'+s.label+'</span><span class="cf-val">'+s.value+'</span>';
    el.onclick = ()=> cmd({cmd:'cycle_port', slot:s.slot});
    rows.appendChild(el);
  });
}
function modalAudition(){
  if(!_modal || _modal.cmd !== 'set_routing_both') return;
  const get = k => { const f = _modal.fields.find(x=>x.key===k);
                      return f ? parseInt(f.value,10)||0 : 0; };
  cmd({cmd:'preview_routing', program:get('program'), bank:get('bank')});
}
function toggleConf(){
  _confOpen = !_confOpen;
  document.getElementById('conf').classList.toggle('on', _confOpen);
}
function _fitCanvas(cv, w, h){
  const dpr = window.devicePixelRatio || 1;
  if(cv.width !== Math.round(w*dpr) || cv.height !== Math.round(h*dpr)){
    cv.width = Math.round(w*dpr); cv.height = Math.round(h*dpr);
  }
  cv.style.width = w+'px'; cv.style.height = h+'px';
  const g = cv.getContext('2d');
  g.setTransform(dpr,0,0,dpr,0,0);
  g.clearRect(0,0,w,h);
  return g;
}
function _noteColor(vel, inSel, mute){
  const a = (mute ? 0.3 : 1) * (0.45 + 0.55*Math.min(127,vel)/127);
  return inSel ? 'rgba(91,208,117,'+a+')' : 'rgba(255,255,255,'+a+')';
}
function _pitchPos(lane, note, span){
  const r = lane.hi - lane.lo;
  return r ? (note - lane.lo) / r : 0.5;
}

function drawMacroCol(col, lane, m){
  const cells = col.querySelectorAll('.mc-cell');
  if(!cells.length) return;
  let cv = col.querySelector('.mc-cv');
  if(!cv){ cv = document.createElement('canvas'); cv.className='mc-cv'; col.appendChild(cv); }
  const W = col.clientWidth, H = col.clientHeight;
  const g = _fitCanvas(cv, W, H);
  const c0 = cells[0].offsetTop;
  const stride = cells.length > 1 ? cells[1].offsetTop - c0 : cells[0].offsetHeight;
  const yAt = s => c0 + s * stride;
  const iw = W - 10, span = lane.hi - lane.lo;
  const nw = Math.max(4, Math.min(iw, iw / (span + 1)));
  const tps = m.tps, sr = m.sel_range;
  for(const [t, len, note, vel] of lane.notes){
    const s = t / tps;
    const y = Math.max(c0, yAt(s));
    const y1 = Math.min(yAt(m.total_steps), yAt(s + len / tps)) - 1;
    const x = 5 + _pitchPos(lane, note) * (iw - nw);
    const inSel = sr && s >= sr[0] && s < sr[1];
    g.fillStyle = _noteColor(vel, inSel, lane.mute);
    g.fillRect(x, y, nw, Math.max(2, y1 - y));
  }
  g.fillStyle = 'rgba(58,192,224,0.8)';
  for(const t of lane.marks) g.fillRect(1, yAt(t / tps), 3, 2);
}

function drawOverview(ov, W, H){
  const g = _fitCanvas(document.getElementById('ov-cv'), W, H);
  const totalT = ov.total_steps * ov.bar_ticks;
  const lh = H / 8, xAt = t => t / totalT * W;
  const sr = ov.sel_range;
  for(let b=0; b<ov.total_steps; b++){
    g.fillStyle = '#3A4A53';
    g.fillRect(Math.round(xAt(b*ov.bar_ticks)), 0, 1, H);
  }
  ov.lanes.forEach((lane, t) => {
    const top = t * lh;
    g.fillStyle = t === ov.cur_track ? 'rgba(255,209,58,0.08)' : 'rgba(31,42,51,0.55)';
    g.fillRect(0, top, W, lh - 1);
    const nh = Math.max(1.5, Math.min(lh - 1, (lh - 1) / (lane.hi - lane.lo + 1) * 2));
    for(const [tk, len, note, vel] of lane.notes){
      const bar = tk / ov.bar_ticks;
      const inSel = sr && bar >= sr[0] && bar < sr[1];
      g.fillStyle = _noteColor(vel, inSel, lane.mute);
      const y = top + (1 - _pitchPos(lane, note)) * (lh - 1 - nh);
      g.fillRect(xAt(tk), y, Math.max(1.5, xAt(len) - 0.5), nh);
    }
    g.fillStyle = 'rgba(58,192,224,0.8)';
    for(const tk of lane.marks) g.fillRect(xAt(tk), top + lh - 2, 1.5, 1.5);
  });
}

function renderMacro(m){
  const grid = document.getElementById('mc-grid');
  if(!m) return;
  const total = m.total_steps;
  const spb = m.steps_per_bar;
  // Rebuild columns if steps changed
  const existingCols = grid.querySelectorAll('.mc-col');
  const need = existingCols.length !== 8 ||
    (existingCols[0] && existingCols[0].querySelectorAll('.mc-cell').length !== total);
  if(need){
    grid.innerHTML='';
    for(let t=0; t<8; t++){
      const col = document.createElement('div');
      col.className='mc-col';
      const lbl = document.createElement('div');
      lbl.className='mc-col-lbl';
      lbl.textContent='T'+(t+1);
      col.appendChild(lbl);
      for(let i=0; i<total; i++){
        const c = document.createElement('div');
        c.className = 'mc-cell';
        col.appendChild(c);
      }
      grid.appendChild(col);
    }
  }
  const cols = grid.querySelectorAll('.mc-col');
  for(let t=0; t<8; t++){
    const tr = m.tracks[t] || {steps:[], has:false, mute:false};
    cols[t].classList.toggle('act', t===m.cur_track);
    cols[t].classList.toggle('muted', !!tr.mute);
    const cells = cols[t].querySelectorAll('.mc-cell');
    for(let i=0; i<cells.length; i++){
      const inSel = m.sel_range && i >= m.sel_range[0] && i < m.sel_range[1];
      cells[i].className = 'mc-cell'+((m.start_step+i)%spb===0?' bar':'')+(inSel?' in-sel':'');
    }
    if(tr.notes) drawMacroCol(cols[t], tr, m);
  }
  // Locator y selección: líneas horizontales cruzando todas las columnas
  // Padding columna interno: 6px arriba/abajo + 4px gap entre celdas
  const gh = grid.clientHeight - 12; // padding inner cell
  const stepH = gh / total;
  const baseTop = 32 + 6; // padding-top del #macro + padding columna
  const cells0 = cols[0].querySelectorAll('.mc-cell');
  const y0 = grid.offsetTop + cols[0].offsetTop;
  const rowY = i => {
    if(i < cells0.length) return y0 + cells0[i].offsetTop;
    const last = cells0[cells0.length-1];
    return y0 + last.offsetTop + last.offsetHeight;
  };
  const loc = document.getElementById('mc-loc');
  loc.style.top = rowY(m.loc_step) + 'px';
  renderMacroRuler(m, rowY, stepH);
  const sel = document.getElementById('mc-sel');
  if(m.sel_range){
    sel.style.display='block';
    sel.style.top    = rowY(m.sel_range[0]) + 'px';
    sel.style.height = (rowY(m.sel_range[1]) - rowY(m.sel_range[0])) + 'px';
  } else {
    sel.style.display='none';
  }
}

function renderMacroRuler(m, rowY, stepH){
  const r = document.getElementById('mc-ruler');
  const spb = m.steps_per_bar, spq = m.steps_per_beat || spb;
  const beats = stepH * spq >= 12;
  let h = '';
  for(let i=0; i<m.total_steps; i++){
    const a = m.start_step + i;
    const isBar = a % spb === 0;
    if(!isBar && !(beats && a % spq === 0)) continue;
    const bar = Math.floor(a/spb) + 1;
    const txt = isBar ? String(bar) : bar + '.' + (Math.floor((a%spb)/spq) + 1);
    const isLoc = m.loc_step >= i && m.loc_step < i + (isBar && !beats ? spb : spq);
    h += '<span class="'+(isBar?'bar':'')+(isLoc?' loc':'')+'" style="top:'+
         (rowY(i)+1)+'px">'+txt+'</span>';
  }
  r.innerHTML = h;
}

function renderOvRuler(ov, stepW){
  const r = document.getElementById('ov-ruler');
  let k = 1;
  while(stepW * k < 26) k *= 2;
  let h = '';
  for(let i=0; i<ov.total_steps; i++){
    const isLoc = i === ov.loc_step;
    if(i % k !== 0 && !isLoc) continue;
    if(!isLoc && Math.abs(i - ov.loc_step) * stepW < 22) continue;
    const inSel = ov.sel_range && i >= ov.sel_range[0] && i < ov.sel_range[1];
    h += '<span class="'+(isLoc?'loc':(inSel?'sel':''))+'" style="left:'+(i*stepW)+'px">'+(i+1)+'</span>';
  }
  r.innerHTML = h;
}

function renderOverview(ov){
  const cont = document.getElementById('overview');
  if(!ov){ return; }
  const total = ov.total_steps;
  const spb = ov.steps_per_bar;
  cont.querySelectorAll('.ov-lane').forEach(n=>n.remove());
  // Locator vertical line
  const cw = cont.clientWidth - 12;  // padding 6px x 2
  const stepW = cw / total;
  if(ov.lanes) drawOverview(ov, cw, cont.clientHeight - 6);
  const loc = document.getElementById('ov-loc');
  loc.style.left = (6 + ov.loc_step * stepW) + 'px';
  renderOvRuler(ov, stepW);
  // Selección
  const sel = document.getElementById('ov-sel');
  const lbl = document.getElementById('ov-label');
  if(ov.sel_range){
    sel.style.display='block';
    sel.style.left  = (6 + ov.sel_range[0] * stepW) + 'px';
    sel.style.width = ((ov.sel_range[1] - ov.sel_range[0]) * stepW) + 'px';
    lbl.classList.add('on');
    lbl.textContent = 'SELECTION · '+ov.sel_range[0]+' → '+ov.sel_range[1]+' STEPS';
  } else {
    sel.style.display='none';
    lbl.classList.remove('on');
  }
}

function renderTabs(curTrack, info){
  document.querySelectorAll('#trk-tabs span').forEach((el,i)=>{
    const ti = info && info[i] ? info[i] : {has_events:false, mute:false, solo:false};
    el.classList.toggle('act', i===curTrack);
    el.classList.toggle('has', !!ti.has_events);
    el.classList.toggle('muted', !!ti.mute);
    el.classList.toggle('solo', !!ti.solo);
  });
}

let _state = null;
let _animTime0 = 0;
let _animTick0 = 0;

function fmtLocatorTick(tick, res, timeSigNum, tpq){
  const isT = (typeof res === 'string') && res.endsWith('T');
  const base = isT ? parseInt(res.slice(0,-1),10) : parseInt(res,10);
  const tps = isT ? Math.floor((tpq*4/base)*2/3) : (tpq*4)/base;
  const stepsPerBar = Math.floor((tpq*timeSigNum)/tps);
  const totalSteps = Math.floor(tick / tps);
  const bar = Math.floor(totalSteps / stepsPerBar);
  const step = totalSteps % stepsPerBar;
  const pad = (n,w)=>String(n).padStart(w,'0');
  return pad(bar+1,3)+'.'+pad(step+1,2)+'.'+String(res);
}

let _lastSavedTs = 0;
let _toastTimer = null;
function showToast(msg){
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.classList.add('on');
  if(_toastTimer) clearTimeout(_toastTimer);
  _toastTimer = setTimeout(()=> t.classList.remove('on'), 1500);
}

function applyState(s){
  if(s.last_saved_ts && s.last_saved_ts !== _lastSavedTs){
    if(_lastSavedTs !== 0) showToast('SAVED ✓');
    _lastSavedTs = s.last_saved_ts;
  }
  // Captura de nota desde el LK para modales
  if(_modal && s.modal_captured_note != null && s.modal_captured_ts !== _lastModalCapturedTs){
    _lastModalCapturedTs = s.modal_captured_ts;
    const fcur = _modal.fields[_modal.cur];
    if(fcur && fcur.note){
      fcur.value = s.modal_captured_note;
      renderModal();
    }
  }
  _state = s;
  // Skin + view classes
  let classes = '';
  if(s.skin) classes += 'skin-' + s.skin;
  if(s.view === 'macro') classes += ' view-macro';
  document.body.className = classes.trim();
  if(s.running){
    _animTime0 = performance.now()/1000;
    _animTick0 = s.locator_tick;
  }
  document.getElementById('hdr-bpm').textContent=String(Math.round(s.bpm));
  document.getElementById('hdr-res').textContent='1/'+String(s.resolution);
  const loc=document.getElementById('hdr-locator');
  loc.textContent=s.locator;
  loc.classList.toggle('playing', !!s.running);
  document.getElementById('hdr-rec').classList.toggle('on', !!s.recording);
  document.getElementById('hdr-loop').classList.toggle('on', !!s.loop_on);
  document.getElementById('hdr-click').classList.toggle('on', !!s.click_on);
  let status='SAVED';
  if(s.dirty) status='DIRTY';
  if(s.recording) status='REC';
  if(s.running) status = (s.loop_on && s.sel) ? 'LOOP' : 'PLAYING';
  if(s.running && s.recording) status='REC ●';
  const fs=document.getElementById('ftr-status');
  fs.textContent=status;
  document.getElementById('ftr-song').textContent = (s.song_name||'UNTITLED').toUpperCase();
  fs.dataset.s=status;
  let trkLabel = s.track_name + (s.track_type === 'sampler' ? ' · SMP'
    : ' · ' + (s.track_out||'—').slice(0,14).toUpperCase() + ' · CH' + ((s.track_channel||0)+1));
  if(s.track_type === 'sampler' && s.track_samples && s.track_samples.length > 0){
    const cur = s.track_current_program || 0;
    const samp = s.track_samples[cur] || '—';
    trkLabel += ' · ' + samp.replace(/\.(wav|aif|aiff|flac)$/i,'');
  }
  const th = document.getElementById('trk-hdr');
  th.textContent = trkLabel;
  const vf = s.ev_filter || 'all';
  const vb = document.createElement('span');
  vb.className = 'vbadge' + (vf !== 'all' ? ' on' : '');
  vb.textContent = {all:'ALL', note:'NOTE', cc:'CC'}[vf];
  th.appendChild(vb);
  const ovs = s.overview && s.overview.sel_range;
  if(ovs){
    const sb = document.createElement('span');
    sb.className = 'sel-badge';
    const a = ovs[0]+1, b = Math.max(ovs[0]+1, ovs[1]);
    sb.textContent = 'SEL ' + (a===b ? 'BAR '+a : a+'–'+b);
    th.appendChild(sb);
  }
  renderTabs(s.cur_track, s.tracks_info);
  // Mini-flash (sample/PC/Bank)
  const f = document.getElementById('flash');
  f.classList.toggle('warn', !!s.flash_warn);
  if(s.flash){ f.textContent = s.flash; f.classList.add('on'); }
  else { f.classList.remove('on'); }
  renderOverview(s.overview);
  if(s.view === 'macro') renderMacro(s.macro);
  if(_confOpen) renderConf(s.settings);
  renderRibbon(s.ribbon||[], s.cur_field);
  renderEvents(s.events||[], s.cur_row, s.cur_field, s.follow_row);
}

// Animación predictiva del locator entre SSE pokes
function _animFrame(){
  if(_state && _state.running){
    const dt = performance.now()/1000 - _animTime0;
    const tps = _state.bpm * _state.tpq / 60;
    const tick = _animTick0 + dt * tps;
    document.getElementById('hdr-locator').textContent =
      fmtLocatorTick(tick, _state.resolution, _state.time_sig?_state.time_sig[0]:4, _state.tpq||192);
  }
  requestAnimationFrame(_animFrame);
}
requestAnimationFrame(_animFrame);

function cmd(payload){
  fetch('/api/cmd', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(payload)});
}

function fileAction(action){
  fetch('/api/file', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({action})});
}

// ── Modal genérico (JJOS-style) ──
let _modal = null;
// true = el próximo dígito reemplaza el valor en vez de añadirse al final
let _modalFresh = true;
function curBar(){
  if(!_state || !_state.locator) return 1;
  return parseInt(_state.locator.split('.')[0], 10);
}
function curTrack(){ return _state ? (_state.cur_track+1) : 1; }

function openModal(name){
  _modalFresh = true;
  const hasSel = !!(_state && _state.sel);
  const _rangeField = {key:'use_sel', label:'RANGE',
                        value: hasSel ? 1 : 0, bool:true,
                        labels:['BARS','SELECTION']};
  if(name === 'copy'){
    const b = curBar();
    const bt = (_state && _state.bar_ticks) || 1, st = (_state && _state.step_ticks) || 1;
    const spb = Math.max(1, Math.round(bt / st));
    const endT = hasSel ? _state.sel.tick_end : b * bt;
    const dst = [Math.floor(endT / bt) + 1, Math.floor((endT % bt) / st) + 1];
    _modal = {cmd:'copy_range', title:'COPY EVENTS', cur:0, fields:[
      _rangeField,
      {key:'from_bar', label:'FROM BAR', value: b,   min:1, hideWhenSel:true},
      {key:'to_bar',   label:'TO BAR',   value: b+1, min:1, hideWhenSel:true},
      {key:'from_track', label:'FROM TRK', value: curTrack(), min:1, max:8},
      {key:'to_track',   label:'TO TRK',   value: curTrack(), min:1, max:8},
      {key:'dest_bar',   label:'DEST BAR',  value: dst[0], min:1, dest:true},
      {key:'dest_step',  label:'DEST STEP', value: dst[1], min:1, max: spb, dest:true},
      {key:'times',      label:'TIMES',    value: 1,  min:1},
      {key:'mode',       label:'MODE',     value: 0, bool:true, labels:['MERGE','REPLACE']},
    ], sync: ()=>{
      const F = k => _modal.fields.find(f => f.key === k);
      const db = F('dest_bar'), ds = F('dest_step');
      if(db.touched || ds.touched) return;
      const useSel = F('use_sel').value && hasSel;
      const e = useSel ? _state.sel.tick_end : Math.max(F('from_bar').value, F('to_bar').value - 1) * bt;
      db.value = Math.floor(e / bt) + 1;
      ds.value = Math.floor((e % bt) / st) + 1;
    }};
  } else if(name === 'loop'){
    const b = curBar();
    _modal = {cmd:'loop_range', title:'COPY BARS (REPEAT)', cur:0, fields:[
      _rangeField,
      {key:'from_bar', label:'FROM BAR', value: b,   min:1, hideWhenSel:true},
      {key:'to_bar',   label:'TO BAR',   value: b+1, min:1, hideWhenSel:true},
      {key:'track',    label:'TRK (0=ALL)', value: 0, min:0, max:8},
      {key:'times',    label:'TIMES',    value: 2,   min:1},
      {key:'mode',     label:'MODE',     value: 0, bool:true, labels:['MERGE','REPLACE']},
    ]};
  } else if(name === 'routing'){
    const pg = _state && _state.ev_program;
    const bk = _state && _state.ev_bank;
    _modal = {cmd:'set_routing_both', title:'PROGRAM / BANK', cur:0, fields:[
      {key:'program', label:'PROGRAM', value: pg==null ? 0 : pg, min:0, max:127},
      {key:'bank',    label:'BANK',    value: bk==null ? 0 : bk, min:0, max:127},
      {key:'apply',   label:'APPLY',   value: 0, bool:true, labels:['BOTH','PROG ONLY']},
      {key:'scope',   label:'TO',      value: 0, bool:true, labels:['NOTE','TRACK']},
    ]};
  } else if(name === 'loop_play'){
    const b = curBar();
    const ll = _state && _state.last_loop;
    _modal = {cmd:'set_loop_playback', title:'LOOP PLAYBACK', cur:0, fields:[
      {key:'from_bar', label:'FROM BAR', value: ll ? ll[0] : b,   min:1},
      {key:'to_bar',   label:'TO BAR',   value: ll ? ll[1] : b+2, min:1},
    ]};
  } else if(name === 'track_type'){
    const isSampler = _state && _state.track_type === 'sampler';
    const dir = _state && _state.track_sample_dir || '';
    const samples = _state && _state.track_samples || [];
    const rc = (_state && _state.track_recall) || [false, null, null];
    const rcProg = rc[1] ?? (_state && _state.track_current_program) ?? 0;
    const rcBank = rc[2] ?? 0;
    cmd({cmd:'refresh_outs'});
    const outs = (_state && _state.midi_outs && _state.midi_outs.length) ? _state.midi_outs : ['—'];
    const oi = Math.max(0, outs.indexOf(_state && _state.track_out));
    _modal = {cmd:'set_track_type', title:'TRACK '+(curTrack()), cur:0, fields:[
      {key:'type', label:'TYPE', value: isSampler?1:0, bool:true, labels:['MIDI','SAMPLER']},
      {key:'out', label:'OUTPUT', value: oi, cycle:true, labels: outs, whenType:0},
      {key:'channel', label:'CHANNEL', value: ((_state && _state.track_channel)||0)+1, min:1, max:16, whenType:0},
      {key:'sample_dir', label:'SAMPLE DIR', value: dir, string:true, picker:'dir', whenType:1},
      {key:'_info', label:'SAMPLES', value: samples.length, readonly:true, whenType:1},
      {key:'vol', label:'TRACK VOL', value: (_state && _state.track_vol) ?? 127, min:0, max:127, whenType:1},
      {key:'recall', label:'RECALL', value: rc[0]?1:0, bool:true, labels:['OFF','ON'], whenType:0},
      {key:'recall_prog', label:'RECALL PROG', value: rcProg, min:0, max:127, whenType:0},
      {key:'recall_bank', label:'RECALL BANK', value: rcBank, min:0, max:127, whenType:0},
    ]};
  } else if(name === 'transform'){
    const b = curBar();
    // Campos: showFor especifica en qué ops aparecen (vacío = siempre)
    _modal = {cmd:'transform', title:'TRANSFORM', cur:0, fields:[
      {key:'op', label:'OPERATION', value:0, cycle:true,
       labels:['reverse','stretch','shift','vel_ramp','humanize',
               'scale_quantize','thin','double_oct','set_length',
               'legato','gate_scale','chop',
               'reverse_sample','sample_start','attack','release',
               'move',
               'rand_vel','rand_note','rand_len','rand_ratchet',
               'rand_sample','shuffle']},
      _rangeField,
      {key:'from_bar', label:'FROM BAR', value: b,   min:1, hideWhenSel:true},
      {key:'to_bar',   label:'TO BAR',   value: b+1, min:1, hideWhenSel:true},
      {key:'track',    label:'TRK (0=ALL)', value: curTrack(), min:0, max:8,
       hideFor:['move']},
      {key:'factor',   label:'FACTOR %', value: 100, min:1, max:400,
       showFor:['stretch','gate_scale']},
      {key:'shift_ticks',label:'SHIFT TICKS', value:0, min:-9999, max:9999,
       showFor:['shift']},
      {key:'from_vel', label:'VEL FROM', value: 30,  min:1, max:127,
       showFor:['vel_ramp','rand_vel']},
      {key:'to_vel',   label:'VEL TO',   value: 120, min:1, max:127,
       showFor:['vel_ramp','rand_vel']},
      {key:'note_range', label:'RANGE ± SEMIS', value: 7, min:1, max:24,
       showFor:['rand_note']},
      {key:'len_min', label:'LEN MIN STEPS', value: 1, min:1, max:16,
       showFor:['rand_len']},
      {key:'len_max', label:'LEN MAX STEPS', value: 4, min:1, max:16,
       showFor:['rand_len']},
      {key:'rtch_max', label:'RATCHET MAX', value: 4, min:2, max:8,
       showFor:['rand_ratchet']},
      {key:'timing_ticks',label:'TIMING ±', value: 6, min:0, max:100,
       showFor:['humanize']},
      {key:'vel_amount', label:'VEL ±', value: 10, min:0, max:64,
       showFor:['humanize']},
      {key:'root', label:'SCALE ROOT (0=C)', value: 0, min:0, max:11,
       showFor:['scale_quantize','rand_note']},
      {key:'scale', label:'SCALE', value:0, cycle:true,
       labels:['major','minor','dorian','pent_maj','pent_min','blues','chromatic'],
       showFor:['scale_quantize','rand_note']},
      {key:'percent', label:'THIN %', value: 30, min:1, max:99,
       showFor:['thin']},
      {key:'direction', label:'OCTAVE DIR', value:0, cycle:true,
       labels:['up','down'], showFor:['double_oct']},
      {key:'length_steps',label:'LENGTH STEPS', value:1, min:1, max:16,
       showFor:['set_length']},
      {key:'chop_gate',  label:'CHOP GATE %',  value: 30, min:5, max:99,
       showFor:['chop']},
      {key:'chop_steps', label:'CHOP STEPS',   value: 2,  min:1, max:16,
       showFor:['chop']},
      {key:'reverse_on', label:'REVERSE',      value: 1, bool:true,
       labels:['OFF','ON'], showFor:['reverse_sample']},
      {key:'start_pct',  label:'START %',      value: 0,  min:0, max:95,
       showFor:['sample_start']},
      {key:'attack_ms',  label:'ATTACK ms',    value: 0,  min:0, max:2000,
       showFor:['attack']},
      {key:'release_ms', label:'RELEASE ms',   value: 0,  min:0, max:2000,
       showFor:['release']},
      {key:'src_track', label:'SRC TRK', value: curTrack(), min:1, max:8,
       showFor:['move']},
      {key:'dst_track', label:'DST TRK', value: curTrack(), min:1, max:8,
       showFor:['move']},
    ]};
  } else if(name === 'erase'){
    const b = curBar();
    _modal = {cmd:'erase_range', title:'ERASE EVENTS', cur:0, fields:[
      _rangeField,
      {key:'from_bar', label:'FROM BAR', value: b,   min:1, hideWhenSel:true},
      {key:'to_bar',   label:'TO BAR',   value: b+1, min:1, hideWhenSel:true},
      {key:'track',    label:'TRK (0=ALL)', value: curTrack(), min:0, max:8},
      {key:'event_type', label:'TYPE', value: 0, cycle:true,
       labels:['all','note','cc','prog','bank']},
      {key:'note_lo', label:'NOTE FROM', value: 0,   min:0, max:127, note:true},
      {key:'note_hi', label:'NOTE TO',   value: 127, min:0, max:127, note:true},
      {key:'cc_num',  label:'CC# (-1=ALL)', value: -1, min:-1, max:127},
    ]};
  } else return;
  renderModal();
}
function _visibleFields(){
  if(!_modal) return [];
  const opField = _modal.fields.find(f => f.key === 'op');
  const opName = opField ? opField.labels[opField.value] : null;
  const useSelF = _modal.fields.find(f => f.key === 'use_sel');
  const useSel = useSelF ? !!useSelF.value : false;
  const typeF = _modal.fields.find(f => f.key === 'type');
  const typeV = typeF ? (typeF.value?1:0) : null;
  return _modal.fields.filter(f => {
    if(f.whenType !== undefined && typeV !== null && f.whenType !== typeV) return false;
    if(f.hideWhenSel && useSel) return false;
    if(f.showFor && opName) return f.showFor.includes(opName);
    if(f.hideFor && opName) return !f.hideFor.includes(opName);
    return true;
  });
}

let _lastModalCapturedTs = 0;
function renderModal(){
  const m = document.getElementById('modal');
  if(!_modal){
    m.classList.remove('on');
    if(_state && _state.modal_capture_armed) cmd({cmd:'arm_note_capture', armed:false});
    return;
  }
  m.classList.add('on');
  if(_modal.sync) _modal.sync();
  document.getElementById('modal-title').textContent = _modal.title;
  const c = document.getElementById('modal-fields');
  c.innerHTML='';
  const visible = _visibleFields();
  // Asegurar cur dentro de visible
  const curField = _modal.fields[_modal.cur];
  if(!visible.includes(curField)){
    _modal.cur = _modal.fields.indexOf(visible[0]);
  }
  visible.forEach((f,vi)=>{
    const i = _modal.fields.indexOf(f);
    const row = document.createElement('div');
    row.className = 'mod-row' + (i===_modal.cur && _modal.btn==null ?' act':'');
    let v;
    if(f.cycle) v = (f.labels[f.value]||'?').toUpperCase();
    else if(f.bool) v = f.labels ? f.labels[f.value?1:0] : (f.value?'ON':'OFF');
    else if(f.string) v = (f.value && f.value.length > 32 ? '…'+f.value.slice(-30) : (f.value||'(empty)'));
    else if(f.note){
      const n = f.value|0;
      const NAMES=['C','C#','D','D#','E','F','F#','G','G#','A','A#','B'];
      v = NAMES[n%12] + (Math.floor(n/12)-2) + ' ('+n+')';
      if(_modal && _modal.fields[_modal.cur] === f && _state && _state.modal_capture_armed){
        v = '◉ TOUCH KEY';
      }
    }
    else v = String(f.value);
    if(f.readonly) row.classList.add('readonly');
    row.innerHTML = '<span class="mod-lbl">'+f.label+'</span><span class="mod-val">'+v+'</span>';
    c.appendChild(row);
  });
  const btns = document.createElement('div');
  btns.className = 'mod-btns';
  ['OK','CANCEL'].forEach((t,bi)=>{
    const b = document.createElement('span');
    b.className = 'mod-btn' + (_modal.btn===bi ? ' act' : '');
    b.textContent = t;
    b.onclick = ()=>{ bi===0 ? modalSubmit() : modalClose(); };
    btns.appendChild(b);
  });
  c.appendChild(btns);
}
function modalClose(){ _modal=null; renderModal(); }
function _modalArm(f){
  if(f && f.note) cmd({cmd:'arm_note_capture', armed:true, clear:true});
  else if(_state && _state.modal_capture_armed) cmd({cmd:'arm_note_capture', armed:false});
}
function modalMove(d){
  const vis = _visibleFields().filter(f => !f.readonly);
  // posiciones: campos editables + botones OK(0)/CANCEL(1) al final
  let pos = _modal.btn!=null ? vis.length + _modal.btn : vis.indexOf(_modal.fields[_modal.cur]);
  if(pos < 0) pos = 0;
  const n = vis.length + 2;
  pos = (pos + d + n) % n;
  if(pos >= vis.length){ _modal.btn = pos - vis.length; _modalArm(null); }
  else { _modal.btn = null; _modal.cur = _modal.fields.indexOf(vis[pos]); _modalArm(vis[pos]); }
  _modalFresh = true;
  renderModal();
}
function modalSubmit(){
  if(!_modal) return;
  const p = {cmd: _modal.cmd};
  _visibleFields().forEach(f=>{
    if(f.readonly || f.key.startsWith('_')) return;
    if(f.dest && !_modal.fields.some(x => x.dest && x.touched)) return;
    if(f.cycle) p[f.key] = f.labels[f.value];
    else if(f.bool) p[f.key] = f.labels ? f.labels[f.value?1:0].toLowerCase() : !!f.value;
    else if(f.string) p[f.key] = f.value || '';
    else p[f.key] = parseInt(f.value,10)||0;
  });
  const opF = _modal.fields.find(f => f.key === 'op');
  if(opF && !p.op) p.op = opF.labels[opF.value];
  if((p.use_sel === 'selection' || p.use_sel === true) && _state && _state.sel){
    p.tick_start = _state.sel.tick_start;
    p.tick_end = _state.sel.tick_end;
    delete p.from_bar;
    delete p.to_bar;
  }
  delete p.use_sel;
  if(p.all !== undefined) p.all = !!p.all;
  if(p.track === 0) p.track = null;
  cmd(p);
  modalClose();
}
function modalStep(f, d){
  f.touched = true;
  if(f.cycle){
    const n = f.labels.length;
    f.value = (f.value + d + n) % n;
  } else if(f.bool){
    f.value = !f.value;
  } else {
    const mn = f.min!==undefined ? f.min : 0;
    const mx = f.max!==undefined ? f.max : 9999;
    f.value = Math.max(mn, Math.min(mx, (parseInt(f.value,10)||0) + d));
    _modalFresh = true;
  }
  renderModal(); modalAudition();
}
function modalHandle(e){
  if(!_modal) return false;
  const k = e.key;
  const done = ()=>{ e.preventDefault(); return true; };
  if(k==='Escape'){ modalClose(); return done(); }
  if(k==='Tab'){ modalMove(e.shiftKey?-1:1); return done(); }
  if(_modal.btn!=null){
    if(k.startsWith('Arrow')){ _modal.btn = 1 - _modal.btn; renderModal(); return done(); }
    if(k==='Enter'){ _modal.btn===0 ? modalSubmit() : modalClose(); return done(); }
    return true;
  }
  const f = _modal.fields[_modal.cur];
  if(k==='Enter'){
    if(f && f.string && !e.shiftKey && !e.metaKey){
      if(f.picker === 'dir'){
        fetch('/api/pick_dir', {method:'POST'}).then(r => r.json())
          .then(d => { if(d.path){ f.value = d.path; renderModal(); } });
      } else {
        const v = prompt(f.label+':', f.value||'');
        if(v !== null){ f.value = v; renderModal(); }
      }
      return done();
    }
    modalSubmit(); return done();
  }
  if(!f || f.readonly || f.string) return true;
  const big = e.shiftKey && !f.cycle && !f.bool ? 10 : 1;
  if(k==='ArrowUp' || k==='ArrowRight'){ modalStep(f, big); return done(); }
  if(k==='ArrowDown' || k==='ArrowLeft'){ modalStep(f, -big); return done(); }
  if(f.bool && e.code && (e.code.startsWith('Digit') || e.code==='Space')){ modalStep(f, 1); return done(); }
  if(!f.cycle && !f.bool){
    const mn = f.min!==undefined ? f.min : 0;
    const mx = f.max!==undefined ? f.max : 9999;
    if(e.code && e.code.startsWith('Digit')){
      f.touched = true;
      const dg = e.code.slice(5);
      const v = parseInt(_modalFresh ? dg : String(f.value)+dg, 10) || 0;
      _modalFresh = false;
      f.value = Math.max(mn, Math.min(mx, v));
      renderModal(); modalAudition(); return done();
    }
    if(k==='Backspace'){
      f.touched = true;
      const st = String(f.value);
      const empty = st.length<=1;
      const v = empty ? 0 : parseInt(st.slice(0,-1),10)||0;
      _modalFresh = empty;
      f.value = Math.max(mn, Math.min(mx, v));
      renderModal(); modalAudition(); return done();
    }
  }
  return true;  // bloquea cualquier otra tecla
}

// ── Goto bar buffer (Shift+digits+Enter) ──
let _gotoBuf = '';
let _gotoActive = false;
function showGoto(){
  const g=document.getElementById('goto');
  document.getElementById('goto-lbl').textContent='GOTO BAR: ';
  document.getElementById('goto-buf').textContent=_gotoBuf;
  g.classList.toggle('on', _gotoActive);
}
// ── Modos numéricos: I (insert bars), D (delete bars), T (tempo) ──
let _barBuf = '';
let _barMode = null;  // 'I' | 'D' | 'T'
function showBar(){
  const labels = {I:'INSERT BARS: ', D:'DELETE BARS: ', T:'TEMPO BPM: ',
                  P:'PROGRAM (0-127): ',
                  O:'TRACK PORT (1 or 2): '};
  const g=document.getElementById('goto');
  document.getElementById('goto-lbl').textContent = labels[_barMode] || '';
  document.getElementById('goto-buf').textContent = _barBuf;
  g.classList.toggle('on', !!_barMode);
}

let _uiShift = false;
function _setUiShift(on){
  if(on === _uiShift) return;
  _uiShift = on;
  cmd({cmd:'ui_shift', on});
}
document.addEventListener('keyup', e=>{ if(e.key === 'Shift') _setUiShift(false); });
window.addEventListener('blur', ()=> _setUiShift(false));
let _synths = null, _ccrefIdx = -1, _ccrefRow = -1;
function _esc(t){ return String(t).replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c])); }
function renderCcref(){
  const sy = _synths[_ccrefIdx];
  let h = '', sec = null;
  (sy ? sy.rows : []).forEach((r, i) => {
    if(r.sec !== sec){ sec = r.sec; h += '<div class="sec">' + _esc(sec.toUpperCase()) + '</div>'; }
    h += '<div class="row' + (i === _ccrefRow ? ' sel' : '') + '"><b>' + r.cc + '</b>' + _esc(r.name) + '</div>';
  });
  const r = sy && sy.rows[_ccrefRow];
  document.getElementById('ccref-name').textContent =
    (sy ? sy.name.toUpperCase() : 'NO SYNTHS') + (r ? '  ·  KNOB → CC' + r.cc + ' ' + r.name.toUpperCase() : '');
  document.getElementById('ccref-body').innerHTML = h;
}
async function ccrefNext(){
  if(!_synths) _synths = await fetch('/api/synths').then(r => r.json());
  const el = document.getElementById('ccref');
  if(!el.classList.contains('on')){
    const cur = _state && _state.track_synth;
    const i = _synths.findIndex(s => s.name === cur);
    const ni = i >= 0 ? i : 0;
    if(ni !== _ccrefIdx){ _ccrefRow = -1; cmd({cmd:'set_scout_cc', cc:null}); }
    _ccrefIdx = ni;
    el.classList.add('on');
  } else if(_synths.length){
    _ccrefIdx = (_ccrefIdx + 1) % _synths.length;
    _ccrefRow = -1;
    cmd({cmd:'set_scout_cc', cc:null});
  }
  if(_synths[_ccrefIdx]) cmd({cmd:'set_track_synth', name:_synths[_ccrefIdx].name});
  renderCcref();
}
function ccrefOpen(){ return document.getElementById('ccref').classList.contains('on'); }
function ccrefMove(d){
  const sy = _synths && _synths[_ccrefIdx];
  if(!sy || !sy.rows.length) return;
  _ccrefRow = _ccrefRow < 0 ? (d > 0 ? 0 : sy.rows.length - 1)
                            : Math.max(0, Math.min(sy.rows.length - 1, _ccrefRow + d));
  cmd({cmd:'set_scout_cc', cc: sy.rows[_ccrefRow].cc});
  renderCcref();
}

document.addEventListener('keydown', e=>{
  if(e.key === 'Shift') _setUiShift(true);

  // Modal genérico tiene prioridad absoluta
  if(modalHandle(e)) return;

  if(e.key === '?' && !e.metaKey && !e.altKey){ ccrefNext(); e.preventDefault(); return; }
  if(e.key === 'Escape' && ccrefOpen()){
    document.getElementById('ccref').classList.remove('on'); e.preventDefault(); return;
  }
  if(ccrefOpen() && (e.key === 'ArrowUp' || e.key === 'ArrowDown') && !e.metaKey && !e.altKey){
    ccrefMove((e.key === 'ArrowUp' ? -1 : 1) * (e.shiftKey ? 10 : 1)); e.preventDefault(); return;
  }

  // Retro por vueltas: Alt+Shift+R. WebKit puede dar e.key raro con Alt (‰, ®…)
  if(e.altKey && e.shiftKey && !e.metaKey && !e.ctrlKey){
    const isR = e.code==='KeyR' || e.keyCode===82 || (e.key||'').toLowerCase()==='r';
    cmd({cmd:'key_debug', key:e.key, code:e.code, kc:e.keyCode});
    if(isR){ cmd({cmd:'retro_capture_laps'}); e.preventDefault(); return; }
  }

  // ── Modo numérico activo (I/D/T): solo acepta dígitos, Enter, Esc; cualquier otra cancela
  if(_barMode){
    if(e.code && e.code.startsWith('Digit')){
      _barBuf += e.code.slice(5);
      showBar(); e.preventDefault(); return;
    }
    if(e.key==='Enter'){
      const raw = _barBuf.trim();
      const n = raw === '' ? null : parseInt(raw,10);
      if(_barMode==='I') cmd({cmd:'insert_bars', n: n||1});
      else if(_barMode==='D') cmd({cmd:'delete_bars', n: n||1});
      else if(_barMode==='T') cmd({cmd:'set_bpm', bpm: n||120});
      else if(_barMode==='P') cmd({cmd:'set_routing', idx:-1, key:'program', value:n});
      else if(_barMode==='B') cmd({cmd:'set_routing', idx:-1, key:'bank', value:n});
      else if(_barMode==='O') cmd({cmd:'set_track_port',
                                    port: n!==null ? Math.max(0,Math.min(1,n-1)) : 0});
      _barBuf=''; _barMode=null; showBar();
      e.preventDefault(); return;
    }
    // Cualquier otra tecla: cancelar modo (no consume el evento)
    _barBuf=''; _barMode=null; showBar();
  }

  // ── Goto bar: Shift + dígito empieza modo, dígitos acumulan, Enter confirma
  if(e.shiftKey && e.code && e.code.startsWith('Digit') && !_barMode){
    _gotoActive=true;
    _gotoBuf += e.code.slice(5);
    showGoto();
    e.preventDefault();
    return;
  }
  if(_gotoActive){
    if(e.code && e.code.startsWith('Digit')){
      _gotoBuf += e.code.slice(5);
      showGoto();
      e.preventDefault();
      return;
    }
    if(e.key==='Enter'){
      cmd({cmd:'goto_bar', bar: parseInt(_gotoBuf,10)||1});
      _gotoBuf=''; _gotoActive=false; showGoto();
      e.preventDefault();
      return;
    }
    // Cualquier otra tecla: cancelar modo
    _gotoBuf=''; _gotoActive=false; showGoto();
  }

  if(e.metaKey){
    const all = e.shiftKey;
    const single = e.altKey;
    if(e.code==='KeyC'){ cmd({cmd:'copy', all:all && !single, single:single}); e.preventDefault(); }
    else if(e.key==='v' || e.key==='V'){ cmd({cmd:'paste', all:all}); e.preventDefault(); }
    else if(e.code==='KeyD'){ cmd({cmd:'duplicate', all:all && !single, single:single}); e.preventDefault(); }
    else if(e.key==='s' || e.key==='S'){
      fileAction(e.shiftKey ? 'save_as' : 'save');
      e.preventDefault();
    }
    else if(e.code==='KeyE'){ fileAction('export_mid'); e.preventDefault(); }
    else if(e.code==='KeyY'){
      if(e.altKey) cmd({cmd:'sysex_clear'});
      else cmd({cmd: e.shiftKey ? 'sysex_send' : 'sysex_capture'});
      e.preventDefault();
    }
    else if(e.key==='Backspace' || e.key==='Delete'){
      cmd({cmd:'clear_field'}); e.preventDefault();
    }
    else if(e.key==='o' || e.key==='O'){ fileAction('open'); e.preventDefault(); }
    else if(e.key==='l' || e.key==='L'){ cmd({cmd:'toggle_loop'}); e.preventDefault(); }
    else if(e.code==='KeyK'){ cmd({cmd:'toggle_click'}); e.preventDefault(); }
    else if(e.altKey && (e.key==='n' || e.key==='N' || e.code==='KeyN')){
      if(confirm('New song? Unsaved changes will be lost.')) cmd({cmd:'new'});
      e.preventDefault();
    }
    else if(e.key===','){ toggleConf(); renderConf(_state&&_state.settings); e.preventDefault(); }
    else if(e.key==='z' || e.key==='Z'){
      cmd({cmd: e.shiftKey?'redo':'undo'}); e.preventDefault();
    }
    else if(e.key==='t' || e.key==='T'){
      if(e.shiftKey){
        _barMode='T'; _barBuf=''; showBar();
      } else {
        openModal('track_type');
      }
      e.preventDefault();
    }
    return;
  }

  if(e.key>='1' && e.key<='8'){
    cmd({cmd:'select_track', t: parseInt(e.key,10)-1});
    e.preventDefault();
  } else if(e.key==='ArrowUp')    {
    if(e.shiftKey) cmd({cmd:'extend_sel', dir:'up', gran: e.altKey?'bar':'step'});
    else if(e.altKey) cmd({cmd:'edit', delta: 1});
    else cmd({cmd:'locator', dir:'left'});
    e.preventDefault();
  }
  else if(e.key==='ArrowDown')    {
    if(e.shiftKey) cmd({cmd:'extend_sel', dir:'down', gran: e.altKey?'bar':'step'});
    else if(e.altKey) cmd({cmd:'edit', delta: -1});
    else cmd({cmd:'locator', dir:'right'});
    e.preventDefault();
  }
  else if(e.key==='PageUp'){ cmd({cmd:'nav_event_in_step', dir:'prev'}); e.preventDefault(); }
  else if(e.key==='PageDown'){ cmd({cmd:'nav_event_in_step', dir:'next'}); e.preventDefault(); }
  else if(e.key==='Escape'){
    if(_confOpen){ toggleConf(); }
    else cmd({cmd:'clear_sel'});
    e.preventDefault();
  }
  else if(e.key==='ArrowLeft')    { cmd(e.altKey ? {cmd:'nav_event_in_step', dir:'prev'} : {cmd:'nav_field', dir:'prev'}); e.preventDefault(); }
  else if(e.key==='ArrowRight')   { cmd(e.altKey ? {cmd:'nav_event_in_step', dir:'next'} : {cmd:'nav_field', dir:'next'}); e.preventDefault(); }
  else if(e.key==='Tab'){
    cmd({cmd:'nav_field', dir: e.shiftKey?'prev':'next'});
    e.preventDefault();
  }
  else if(e.key==='['){ cmd({cmd:'res', dir:'down'}); e.preventDefault(); }
  else if(e.key===']'){ cmd({cmd:'res', dir:'up'}); e.preventDefault(); }
  else if(e.key==='Delete' || e.key==='Backspace'){
    if(e.altKey) cmd({cmd:'delete_event'});
    else cmd({cmd:'delete', all: e.shiftKey});
    e.preventDefault();
  }
  else if(e.code==='KeyP'){
    if(e.shiftKey){ _barMode='P'; _barBuf=''; showBar(); }
    else openModal('routing');
    e.preventDefault();
  }
  else if(e.code==='KeyO'){ _barMode='O'; _barBuf=''; showBar(); console.log('[BAR] O'); e.preventDefault(); }
  else if(e.code==='KeyK'){ cmd({cmd:'insert_cc'}); e.preventDefault(); }
  else if(e.code==='KeyF'){ cmd({cmd:'cycle_ev_filter'}); e.preventDefault(); }
  else if(e.code==='KeyU'){ cmd({cmd:'send_recall'}); e.preventDefault(); }
  else if(e.key==='i' || e.key==='I'){ _barMode='I'; _barBuf=''; showBar(); e.preventDefault(); }
  else if(e.code==='KeyT'){
    if(e.altKey) cmd({cmd:'toggle_triplet'});
    else openModal('track_type');
    e.preventDefault();
  }
  else if(e.code==='Period'){ cmd({cmd:'toggle_dotted'}); e.preventDefault(); }
  else if(e.code==='KeyA'){ cmd({cmd:'audition'}); e.preventDefault(); }
  else if(e.code==='KeyN'){
    cmd({cmd:'next_sample', delta: e.shiftKey?-1:1}); e.preventDefault();
  }
  else if(e.code==='KeyX'){ openModal('transform'); e.preventDefault(); }
  else if(e.code==='KeyC'){ openModal('copy'); e.preventDefault(); }
  else if(e.code==='KeyB'){
    if(e.shiftKey){ _barMode='B'; _barBuf=''; showBar(); }
    else openModal('loop');
    e.preventDefault();
  }
  else if(e.code==='KeyL'){ openModal('loop_play'); e.preventDefault(); }
  else if(e.code==='KeyE'){ openModal('erase'); e.preventDefault(); }
  else if(e.key==='q'){ cmd({cmd:'quantize', all:false}); e.preventDefault(); }
  else if(e.key==='Q'){ cmd({cmd:'quantize', all:true}); e.preventDefault(); }
  else if(e.code==='KeyM'){ cmd({cmd:'toggle_mute'}); e.preventDefault(); }
  else if(e.code==='KeyS'){ cmd({cmd:'toggle_solo'}); e.preventDefault(); }
  else if(e.code==='KeyV'){ cmd({cmd:'toggle_macro'}); e.preventDefault(); }
  // Transpose: solo con < > (shift+, shift+.) para no chocar con T/. de resolución
  else if(e.key==='<'){
    cmd({cmd:'transpose', semi: -1, all: false}); e.preventDefault();
  }
  else if(e.key==='>'){
    cmd({cmd:'transpose', semi: 1, all: false}); e.preventDefault();
  }
  else if(e.key==='+' || e.key==='='){
    cmd({cmd:'edit', delta: e.shiftKey?10:1}); e.preventDefault();
  }
  else if(e.key==='-' || e.key==='_'){
    cmd({cmd:'edit', delta: e.shiftKey?-10:-1}); e.preventDefault();
  }
  else if(e.key===' '){ cmd({cmd:'play'}); e.preventDefault(); }
  else if(e.key==='0'){ cmd({cmd:'rewind'}); e.preventDefault(); }
  else if(e.key==='R'){ cmd({cmd:'retro_capture'}); e.preventDefault(); }
  else if(e.key==='r'){ cmd({cmd:'toggle_record'}); e.preventDefault(); }
  // F1-F8 → set resolución directa (1, 2, 4, 8, 16, 32, 64, 128)
  else if(e.key && e.key.startsWith('F') && e.key.length<=3){
    const n=parseInt(e.key.slice(1),10);
    if(n>=1 && n<=8){
      const res=[1,2,4,8,16,32,64,128][n-1];
      cmd({cmd:'set_res', res:res}); e.preventDefault();
    }
  }
  // Alt+digit → resolución rápida. Alt+Shift+digit → triplete.
  // 1=1/1 2=1/2 3=1/4 4=1/8 5=1/16 6=1/32 7=1/64 8=1/128
  else if(e.altKey && e.code && e.code.startsWith('Digit')){
    const n = parseInt(e.code.slice(5), 10);
    if(n >= 1 && n <= 8){
      const recto = [1,2,4,8,16,32,64,128][n-1];
      // Triplete solo desde 1/4 hacia abajo (4T, 8T, 16T, 32T, 64T)
      let res = recto;
      if(e.shiftKey && recto >= 4 && recto <= 64) res = recto + 'T';
      cmd({cmd:'set_res', res: res}); e.preventDefault();
    }
  }
});

const es=new EventSource('/events');
es.onmessage=e=>{ try{ applyState(JSON.parse(e.data)); }catch(_){} };
</script>
</body></html>
'''


# ── Server bootstrap ────────────────────────────────────────────────────────
def _start_server(port):
    import logging
    from werkzeug.serving import make_server
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    srv = make_server('0.0.0.0', port, app, threaded=True)
    srv.serve_forever()


def main():
    global _seq
    _seq = Sequencer()
    _seq.load()
    _seq.open_midi()
    port = config.FLASK_PORT
    print(f"[rrrlinear] http://localhost:{port}")
    threading.Thread(target=_start_server, args=(port,), daemon=True).start()
    try:
        while True:
            time.sleep(0.5)
            _poke()
    except KeyboardInterrupt:
        print("\n[rrrlinear] bye")


if __name__ == '__main__':
    main()
