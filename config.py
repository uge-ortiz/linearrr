# Puertos MIDI (puede leer de ~/Library/Application Support/rrresponseq/settings.json)
MIDI_OUT_PORT  = "MIDI4x4 Midi Out 3"
MIDI_OUT_PORT2 = "MIDI4x4 Midi Out 2"
MIDI_KB_PORT   = "Launchkey MK4 49 MIDI Out"
NK_IN_PORT     = "nanoKONTROL SLIDER/KNOB"
NK_OUT_PORT    = "nanoKONTROL"
LAUNCHPAD_PORT = "Launchpad"

NK_KNOB_BASE  = 11
NK_FADER_BASE = 1
NK_BTN_S_BASE = 21
NK_BTN_M_BASE = 31
NK_BPM_CC     = 19

BPM = 120
FLASK_PORT = 5002

TIMING_LOG = False   # imprime jitter (ms) cada 200 eventos

# Por qué CC se manda el Bank Select. Varía por fabricante:
#   0    = MSB (Yamaha, Waldorf y la mayoría)
#   32   = LSB (Roland JV/XV y similares)
#   'both' = manda MSB y LSB (el valor va en el LSB, MSB a 0)
BANK_SELECT_CC = 0

# Timing feel — los sobreescribe el preset FEEL de CONF (CLEAN / HW)
MACHINE_PPQN  = 0       # 0 = off; 96 = rejilla MMT-8/MPC60, 24 = TR/DIN sync
HW_FEEL       = False   # activa wobble + swing + fixed len
HW_WOBBLE_MS  = 2.0     # ±ms aleatorio por hit (clock drift)
HW_SWING_MPC  = 0.58    # 0.5=straight, 0.58=MPC classic, 0.62=heavy
HW_FIXED_LEN  = True    # ignora gate: nota dura todo el step
