import time
import board
import neopixel_write
import digitalio
import random

import displayio
import busio
import terminalio
from adafruit_display_text import label
import adafruit_displayio_ssd1306
import i2cdisplaybus

import audiopwmio
import synthio
from array import array
import microcontroller
import struct
import supervisor

# =========================================
#  Zeitbasis (Millisekunden, ohne Kommazahlen)
# =========================================
# time.monotonic() ist ein float und verliert in CircuitPython nach einigen
# Stunden Laufzeit an Genauigkeit. supervisor.ticks_ms() zählt ganze
# Millisekunden und läuft nach 2**29 ms über. Deshalb wird nie direkt
# verglichen, sondern immer mit ticks_diff() gerechnet.

_TICKS_PERIOD = 1 << 29
_TICKS_MAX = _TICKS_PERIOD - 1
_TICKS_HALF = _TICKS_PERIOD // 2

ticks_ms = supervisor.ticks_ms

def ticks_add(t, delta):
    return (t + delta) % _TICKS_PERIOD

def ticks_diff(a, b):
    """a - b in ms, korrekt auch über den Überlauf hinweg."""
    diff = (a - b) & _TICKS_MAX
    return ((diff + _TICKS_HALF) & _TICKS_MAX) - _TICKS_HALF

def timer_active(deadline, now):
    """True, solange der Zeitpunkt 'deadline' (oder None) noch nicht erreicht ist."""
    return deadline is not None and ticks_diff(deadline, now) > 0


# =========================================
#  Einfacher NeoPixel-Treiber (WS2812/WS2812E)
# =========================================

class SimpleNeoPixel:
    def __init__(self, pin, n, brightness=1.0):
        self.pin = digitalio.DigitalInOut(pin)
        self.pin.direction = digitalio.Direction.OUTPUT

        self.n = n
        self.brightness = brightness
        self.buf = bytearray(n * 3)  # GRB

    def encode(self, color):
        """(R, G, B) -> (G, R, B) mit Helligkeit, einmalig vorberechnen."""
        r, g, b = color
        return (
            int(g * self.brightness),
            int(r * self.brightness),
            int(b * self.brightness),
        )

    def fill(self, color):
        g, r, b = self.encode(color)
        buf = self.buf
        for base in range(0, self.n * 3, 3):
            buf[base] = g
            buf[base + 1] = r
            buf[base + 2] = b

    def show(self):
        neopixel_write.neopixel_write(self.pin, self.buf)


# =========================================
#            SPIELKONFIGURATION
# =========================================

NUM_LEDS = 60
PIXEL_PIN = board.GP0

BTN_RED_PIN = board.GP10
BTN_GREEN_PIN = board.GP11
BTN_BLUE_PIN = board.GP12

BRIGHTNESS = 0.4

# Verstärker-Stummschaltung: PAM8302-Pin SD an diesen GPIO (None = nicht angeschlossen)
AMP_SD_PIN = board.GP14
AMP_IDLE_OFF_MS = 1500    # Verstärker aus, wenn so lange kein Sound lief
AMP_WAKE_MS = 30          # Wartezeit nach dem Einschalten, bevor der erste Ton startet

# Farben (R, G, B)
COLORS = [
    (255, 0, 0),      # 0 = Rot
    (0, 255, 0),      # 1 = Grün
    (0, 0, 255),      # 2 = Blau
    (255, 200, 0),    # 3 = Gelb    (Rot + Grün)
    (255, 0, 255),    # 4 = Magenta (Rot + Blau)
    (0, 255, 255),    # 5 = Cyan    (Grün + Blau)
    (170, 170, 170),  # 6 = Weiß    (alle drei, gedimmt wegen Stromverbrauch)
]

# Farbmischung: jede Taste ist ein Bit, die Kombination ergibt die Farbe
BTN_BITS = (1, 2, 4)  # Rot, Grün, Blau
MASK_TO_COLOR = {1: 0, 2: 1, 4: 2, 3: 3, 5: 4, 6: 5, 7: 6}
COLOR_PARTS = (1, 1, 1, 2, 2, 2, 3)  # aus wie vielen Grundfarben eine Farbe besteht

MIX_START_LEVEL = 3       # ab diesem Level kommen Mischfarben (Gelb, Magenta, Cyan)
WHITE_START_LEVEL = 6     # ab diesem Level kommt Weiß
MIX_CHANCE = 0.25         # Anteil der Mischfarben-Blöcke, sobald freigeschaltet

# Zeiten in Millisekunden
START_STEP_MS = 1500      # Starttempo der Blöcke
MIN_STEP_MS = 50          # schnellstes Tempo
LEVEL_SPEEDUP_MS = 100    # schneller pro Level
MISS_SPEEDUP_MS = 20      # schneller bei falscher Farbe
SHOT_STEP_MS = 10         # Schussgeschwindigkeit (ms pro LED)
FRAME_MS = 16             # LED-Streifen höchstens ~60x pro Sekunde neu zeichnen
DEBOUNCE_MS = 30          # gegen Prellen der Arcade-Taster
COMBO_WINDOW_MS = 60      # Zeitfenster, in dem Tasten als gleichzeitig gelten

START_LIVES = 3
SPAWN_CHANCE = 0.85       # Wahrscheinlichkeit für einen Block statt Lücke
SPEEDUP_EVERY = 10        # alle 10 zerstörten Blöcke ein Level-Up

DEBUG = False             # True = Spielereignisse über USB-Seriell ausgeben

def log(*args):
    if DEBUG:
        print(*args)


# =========================================
#           HARDWARE INITIALISIEREN
# =========================================

pixels = SimpleNeoPixel(PIXEL_PIN, NUM_LEDS, brightness=BRIGHTNESS)
COLOR_GRB = [pixels.encode(c) for c in COLORS]

btn_red = digitalio.DigitalInOut(BTN_RED_PIN)
btn_red.switch_to_input(pull=digitalio.Pull.UP)
btn_green = digitalio.DigitalInOut(BTN_GREEN_PIN)
btn_green.switch_to_input(pull=digitalio.Pull.UP)
btn_blue = digitalio.DigitalInOut(BTN_BLUE_PIN)
btn_blue.switch_to_input(pull=digitalio.Pull.UP)

buttons = [btn_red, btn_green, btn_blue]
prev_button_state = [True, True, True]
_boot = ticks_ms()
last_button_change = [_boot, _boot, _boot]
combo_mask = 0        # gesammelte Tasten im aktuellen Zeitfenster
combo_until = None    # Ende des Zeitfensters (ticks_ms) oder None

# ====== OLED INITIALISIEREN (SSD1306 128x64, CP 10-kompatibel) ======
displayio.release_displays()
i2c = busio.I2C(board.GP5, board.GP4)  # SCL=GP5, SDA=GP4 (anpassen falls nötig)

display_bus = i2cdisplaybus.I2CDisplayBus(i2c, device_address=0x3C)

OLED_WIDTH = 128
OLED_HEIGHT = 64

oled = adafruit_displayio_ssd1306.SSD1306(
    display_bus, width=OLED_WIDTH, height=OLED_HEIGHT
)

oled_root = displayio.Group()
oled.root_group = oled_root

# HUD- und Effekt-Labels einmalig anlegen
hud_label = label.Label(terminalio.FONT, text="", x=0, y=10)
effect_label = label.Label(terminalio.FONT, text="", x=0, y=32)  # mittig

oled_root.append(hud_label)
oled_root.append(effect_label)

# ====== AUDIO INITIALISIEREN (PAM8302 an GP15) ======

# Verstärker beim Booten stumm lassen (kein Knacken beim Start)
amp_sd = None
if AMP_SD_PIN is not None:
    amp_sd = digitalio.DigitalInOut(AMP_SD_PIN)
    amp_sd.direction = digitalio.Direction.OUTPUT
    amp_sd.value = False  # Low = Shutdown

# Pin kurz auf Low ziehen (optional gegen Einschalt-Rauschen)
dummy = digitalio.DigitalInOut(board.GP15)
dummy.direction = digitalio.Direction.OUTPUT
dummy.value = False
dummy.deinit()

audio = audiopwmio.PWMAudioOut(board.GP15)

# Kurze Hüllkurve: Töne setzen weich ein und aus, statt zu knacksen
SFX_ENVELOPE = synthio.Envelope(
    attack_time=0.002,
    decay_time=0.0,
    release_time=0.01,
    attack_level=1.0,
    sustain_level=1.0,
)
synth = synthio.Synthesizer(sample_rate=22050, envelope=SFX_ENVELOPE)

# Synthesizer läuft dauerhaft; Töne werden nur noch an- und ausgeschaltet
audio.play(synth)

# Eigene 16-bit Square-Wave für synthio
SQUARE_WAVE = array('h', [-30000, 30000])

# =========================================
#              SPIELZUSTAND
# =========================================

strip_state = [None] * NUM_LEDS    # fallende Blöcke
shots = []                         # [color_index, position]

score = 0
last_score = 0
highscore = 0
level = 1
lives = START_LIVES

# Waffen / Powerups (Zeitpunkte in ticks_ms oder None = inaktiv)
weapon_slow_until = None       # „Slow Time“
weapon_mono_until = None       # „Mono Color“
weapon_mono_color = None
weapon_rocket_charges = 0      # Anzahl „Durchschuss“-Raketen

# Level-Fortschritt basiert auf zerstörten Blöcken, nicht auf Score
blocks_cleared_total = 0
next_level_blocks = SPEEDUP_EVERY

game_state = "START"   # "START", "RUNNING", "GAME_OVER"

step_ms = START_STEP_MS
last_step = _boot
last_shot_step = _boot
last_frame = _boot
needs_redraw = True

# Effekttexte
effect_text = None
effect_until = None

# Sound-State (non-blocking SFX-Engine)
current_sfx = None       # Liste von (freq, dauer_ms)
sfx_index = 0
sfx_step_end = 0
sfx_playing = False

amp_on = False           # Verstärker eingeschaltet?
amp_ready_at = _boot     # ab hier darf der erste Ton nach dem Aufwachen spielen
last_sound_end = _boot   # Ende des letzten Sounds (für das Abschalten im Leerlauf)


# =========================================
#           HIGHSCORE PERSISTENZ (NVM)
# =========================================

def load_highscore():
    global highscore
    data = microcontroller.nvm[:4]
    if data == b"\xff\xff\xff\xff":
        highscore = 0
    else:
        try:
            highscore = struct.unpack("I", data)[0]
        except struct.error:
            highscore = 0

def save_highscore():
    data = struct.pack("I", highscore)
    microcontroller.nvm[:4] = data


# =========================================
#           SOUND-EFFEKTE (SID-Style, non-blocking)
# =========================================

_note_cache = {}

def start_tone(freq):
    """Spielt einen Ton (freq > 0) oder Stille (freq == 0)."""
    synth.release_all()
    if freq > 0:
        note = _note_cache.get(freq)
        if note is None:
            note = synthio.Note(frequency=freq, waveform=SQUARE_WAVE)
            _note_cache[freq] = note
        synth.press(note)

def start_sfx(seq):
    """
    seq = Liste von (freq, dauer_ms).
    Startet eine neue SFX-Sequenz, überschreibt ggf. laufende.
    """
    global current_sfx, sfx_index, sfx_playing
    current_sfx = seq
    sfx_index = 0
    sfx_playing = False  # wird beim nächsten sound_update gestartet
    amp_wake(ticks_ms())

def amp_wake(now):
    """Verstärker einschalten (falls aus) und kurz einschwingen lassen."""
    global amp_on, amp_ready_at
    if amp_sd is None or amp_on:
        return
    amp_sd.value = True
    amp_on = True
    amp_ready_at = ticks_add(now, AMP_WAKE_MS)

def sound_update(now):
    """Muss in der Hauptschleife aufgerufen werden – spielt SFX ab."""
    global current_sfx, sfx_index, sfx_step_end, sfx_playing
    global amp_on, last_sound_end

    if current_sfx is None:
        # Leerlauf: Verstärker nach einer Weile stumm schalten (kein Rauschen)
        if amp_on and ticks_diff(now, last_sound_end) >= AMP_IDLE_OFF_MS:
            amp_sd.value = False
            amp_on = False
        return

    if not sfx_playing and amp_on and ticks_diff(now, amp_ready_at) < 0:
        return  # Verstärker wacht noch auf

    if sfx_playing:
        if ticks_diff(now, sfx_step_end) < 0:
            return  # aktueller Ton läuft noch
        sfx_index += 1

    if sfx_index >= len(current_sfx):
        synth.release_all()
        current_sfx = None
        sfx_playing = False
        last_sound_end = now
        return

    freq, duration_ms = current_sfx[sfx_index]
    start_tone(freq)
    sfx_step_end = ticks_add(now, duration_ms)
    sfx_playing = True


# Sequenzen: (Frequenz in Hz, Dauer in ms), 0 Hz = Pause

SFX_START = [
    (523, 80),    # C5
    (659, 80),    # E5
    (784, 120),   # G5
    (0,   40),    # Pause
    (784, 80),    # G5
    (988, 80),    # B5
    (1046, 160),  # C6
]
SFX_SHOTS = (
    None,
    [(1400, 30), (900, 40)],                 # Grundfarbe
    [(1400, 25), (1100, 25), (900, 30)],     # Mischfarbe
    [(1800, 25), (1400, 25), (1100, 25), (900, 30)],  # Weiß
)
SFX_HIT = [(1000, 60)]
SFX_WRONG = [(250, 120)]
SFX_LEVEL_UP = [(500, 40), (700, 40), (900, 40), (1200, 40)]
SFX_GAME_OVER = [(600, 120), (450, 120), (320, 120), (220, 120)]
SFX_WEAPON = [(800, 60), (1100, 60), (1500, 100)]
SFX_ROCKET = [
    (400, 40), (600, 40), (900, 60), (1200, 80),
    (0, 40), (1200, 80), (0, 40), (1200, 80),
]

def play_start_new_game():
    start_sfx(SFX_START)

def play_shot(color_idx):
    start_sfx(SFX_SHOTS[COLOR_PARTS[color_idx]])

def play_hit():
    start_sfx(SFX_HIT)

def play_wrong():
    start_sfx(SFX_WRONG)

def play_level_up():
    start_sfx(SFX_LEVEL_UP)

def play_game_over():
    start_sfx(SFX_GAME_OVER)

def play_weapon_unlock():
    start_sfx(SFX_WEAPON)

def play_rocket():
    start_sfx(SFX_ROCKET)


# =========================================
#           DISPLAY-HILFSFUNKTIONEN
# =========================================

def set_label_text(lbl, text):
    """Label nur neu rendern, wenn sich der Text wirklich geändert hat."""
    if lbl.text != text:
        lbl.text = text

def update_display():
    # HUD-Text aktualisieren
    if game_state == "START":
        hud = "Press any button\nto start\n\nHi: {}".format(highscore)
    elif game_state == "RUNNING":
        hud = "Score: {}\nLevel: {}\nLives: {}\nHi: {}".format(
            score, level, lives, highscore
        )
    else:  # GAME_OVER
        hud = "GAME OVER\nScore: {}\nHi: {}\n\nPress any".format(
            last_score, highscore
        )
    set_label_text(hud_label, hud)

    # Effekttext (Overlay)
    if effect_text:
        char_width = 6
        text_width = len(effect_text) * char_width
        effect_label.x = max(0, (OLED_WIDTH - text_width) // 2)
        set_label_text(effect_label, effect_text)
    else:
        set_label_text(effect_label, "")


def show_effect(msg, duration_ms=1000):
    """Zeigt einen kurzzeitigen Effekttext über dem HUD."""
    global effect_text, effect_until
    effect_text = msg
    effect_until = ticks_add(ticks_ms(), duration_ms)
    update_display()


# =========================================
#           SPIEL-HILFSFUNKTIONEN
# =========================================

def mono_active(now):
    return weapon_mono_color is not None and timer_active(weapon_mono_until, now)


def unlock_random_weapon():
    global weapon_slow_until, weapon_mono_until, weapon_mono_color, weapon_rocket_charges

    w = random.choice(("slow", "mono", "rocket"))
    now = ticks_ms()

    if w == "slow":
        # 5 Sekunden Slow Motion
        weapon_slow_until = ticks_add(now, 5000)
        show_effect("SLOW TIME!", 1000)
        play_weapon_unlock()
        log("Powerup: Slow Time")

    elif w == "mono":
        # 8 Sekunden Monofarben
        weapon_mono_until = ticks_add(now, 8000)
        weapon_mono_color = random_block_color()

        # Alle existierenden Blöcke einfärben
        for i, val in enumerate(strip_state):
            if val is not None:
                strip_state[i] = weapon_mono_color

        # Bereits abgefeuerte Schüsse anpassen
        for shot in shots:
            shot[0] = weapon_mono_color

        show_effect("MONO COLOR!", 1000)
        play_weapon_unlock()
        log("Powerup: Mono Color", weapon_mono_color)

    elif w == "rocket":
        weapon_rocket_charges += 1
        show_effect("ROCKET +1", 1000)
        play_weapon_unlock()
        log("Powerup: Rocket Charges:", weapon_rocket_charges)


def random_block_color():
    """Zufällige Blockfarbe passend zum aktuellen Level."""
    if level >= MIX_START_LEVEL and random.random() < MIX_CHANCE:
        if level >= WHITE_START_LEVEL:
            return random.randint(3, 6)
        return random.randint(3, 5)
    return random.randint(0, 2)


def spawn_top(now):
    """Neue Farbe oben spawnen oder Lücke."""
    if random.random() >= SPAWN_CHANCE:
        return None
    if mono_active(now):
        return weapon_mono_color
    return random_block_color()


def shift_down(now):
    """Alle Blöcke einen Schritt nach unten schieben."""
    for i in range(NUM_LEDS - 1):
        strip_state[i] = strip_state[i + 1]
    strip_state[NUM_LEDS - 1] = spawn_top(now)


def find_chain(index):
    """Grenzen (start, end) der gleichfarbigen Kette um 'index'."""
    color = strip_state[index]
    start = index
    while start > 0 and strip_state[start - 1] == color:
        start -= 1
    end = index
    while end < NUM_LEDS - 1 and strip_state[end + 1] == color:
        end += 1
    return start, end


def clear_chain_at(index):
    """
    Löscht die zusammenhängende Kette gleicher Farbe um 'index' herum
    und komprimiert nach unten.
    """
    if strip_state[index] is None:
        return 0

    start, end = find_chain(index)
    length = end - start + 1

    # alles darüber nach unten schieben
    for i in range(end + 1, NUM_LEDS):
        strip_state[i - length] = strip_state[i]

    # oben auffüllen
    for i in range(NUM_LEDS - length, NUM_LEDS):
        strip_state[i] = None

    return length


def clear_chain_rocket(index):
    """
    Raketen-Clear:
    - löscht die getroffene Kette
    - plus alle Blöcke darüber
    - komprimiert danach das Feld nach unten
    """
    if strip_state[index] is None:
        return 0

    start, _ = find_chain(index)

    # Rakete: alles ab 'start' nach oben wegblasen
    cleared = 0
    for i in range(start, NUM_LEDS):
        if strip_state[i] is not None:
            strip_state[i] = None
            cleared += 1

    # jetzt alles nach unten komprimieren (Lücken verschwinden)
    write = 0
    for i in range(NUM_LEDS):
        if strip_state[i] is not None:
            strip_state[write] = strip_state[i]
            write += 1
    for i in range(write, NUM_LEDS):
        strip_state[i] = None

    return cleared


def update_shots_and_collisions():
    """
    Schüsse nach oben bewegen, Kollisionen mit Blöcken prüfen.
    - Richtige Farbe: Kette weg + Score + evtl. Speedup.
    - Falsche Farbe: Leben runter + evtl. Game Over.
    """
    global score, lives, step_ms, level
    global blocks_cleared_total, next_level_blocks
    global weapon_rocket_charges, needs_redraw

    if game_state != "RUNNING" or not shots:
        return

    needs_redraw = True
    i = 0
    while i < len(shots):
        shot = shots[i]
        shot[1] += 1  # Schuss nach oben
        color_idx, pos = shot

        if pos >= NUM_LEDS:
            shots.pop(i)  # vom Strip geflogen
            continue

        block = strip_state[pos]
        if block is None:
            i += 1  # kein Block, Flug geht weiter
            continue

        # Kollision mit Block – Schuss ist verbraucht
        shots.pop(i)

        if block == color_idx:
            # Treffer – Rakete verfügbar?
            rocket_used = weapon_rocket_charges > 0
            if rocket_used:
                cleared = clear_chain_rocket(pos)
                weapon_rocket_charges -= 1
                show_effect("ROCKET!", 500)
                play_rocket()
            else:
                cleared = clear_chain_at(pos)
                show_effect("HIT!", 200)
                play_hit()

            # Punkte berechnen (abhängig vom Level, Mischfarben zählen mehr)
            points = cleared * level * COLOR_PARTS[block]
            score += points

            # Fortschritt für Level (nur zerstörte Blöcke zählen)
            blocks_cleared_total += cleared
            log("Treffer! Kette:", cleared, "Punkte +", points, "Score:", score)

            # Waffen-Freischaltung:
            # - ab 3er-Kette
            # - oder wenn das Feld komplett leer ist (Perfect Clear)
            if cleared >= 3 or all(v is None for v in strip_state):
                unlock_random_weapon()

            # Levelaufstieg + Speedup, basierend auf zerstörten Blöcken
            if blocks_cleared_total >= next_level_blocks and step_ms > MIN_STEP_MS:
                level += 1
                step_ms = max(MIN_STEP_MS, step_ms - LEVEL_SPEEDUP_MS)
                next_level_blocks += SPEEDUP_EVERY
                if level == MIX_START_LEVEL:
                    show_effect("NEW: MIX COLORS", 1500)
                elif level == WHITE_START_LEVEL:
                    show_effect("NEW: WHITE", 1500)
                else:
                    show_effect("LEVEL UP!", 1000)
                play_level_up()
                log("LEVEL UP! Level:", level, "Step:", step_ms)
        else:
            # Falsche Farbe
            lives -= 1
            step_ms = max(MIN_STEP_MS, step_ms - MISS_SPEEDUP_MS)
            show_effect("MISS!", 300)
            play_wrong()
            log("Falsche Farbe! Leben:", lives)

            if lives <= 0:
                game_over("Keine Leben mehr")
                return

        update_display()


def render_strip():
    """Blöcke + Schüsse in den LED-Puffer schreiben und ausgeben."""
    buf = pixels.buf
    base = 0
    for val in strip_state:
        if val is None:
            buf[base] = 0
            buf[base + 1] = 0
            buf[base + 2] = 0
        else:
            g, r, b = COLOR_GRB[val]
            buf[base] = g
            buf[base + 1] = r
            buf[base + 2] = b
        base += 3

    for color_idx, pos in shots:
        if 0 <= pos < NUM_LEDS:
            g, r, b = COLOR_GRB[color_idx]
            base = pos * 3
            buf[base] = g
            buf[base + 1] = r
            buf[base + 2] = b

    pixels.show()


def wait_with_sound(duration_ms):
    """Wartet 'duration_ms', spielt dabei laufende SFX weiter ab."""
    end = ticks_add(ticks_ms(), duration_ms)
    while True:
        now = ticks_ms()
        if ticks_diff(now, end) >= 0:
            break
        sound_update(now)
        time.sleep(0.002)


def reset_game_state():
    """Gemeinsamer Reset für neues Spiel und Game Over."""
    global strip_state, shots, score, lives, level, step_ms
    global last_step, last_shot_step, needs_redraw
    global blocks_cleared_total, next_level_blocks
    global weapon_slow_until, weapon_mono_until, weapon_mono_color, weapon_rocket_charges
    global combo_mask, combo_until

    now = ticks_ms()
    combo_mask = 0
    combo_until = None
    strip_state = [None] * NUM_LEDS
    shots = []
    score = 0
    lives = START_LIVES
    level = 1
    blocks_cleared_total = 0
    next_level_blocks = SPEEDUP_EVERY
    step_ms = START_STEP_MS
    last_step = now
    last_shot_step = now
    needs_redraw = True

    weapon_slow_until = None
    weapon_mono_until = None
    weapon_mono_color = None
    weapon_rocket_charges = 0


def game_over(reason=""):
    global last_score, highscore, game_state

    log("GAME OVER!", reason, "Finaler Score:", score)

    last_score = score
    if score > highscore:
        highscore = score
        save_highscore()
        show_effect("NEW HIGHSCORE!", 2000)
    else:
        show_effect("GAME OVER", 1500)

    play_game_over()

    for _ in range(3):
        pixels.fill((255, 0, 0))
        pixels.show()
        wait_with_sound(200)
        pixels.fill((0, 0, 0))
        pixels.show()
        wait_with_sound(200)

    reset_game_state()
    game_state = "GAME_OVER"
    update_display()


def start_new_game():
    """Spielzustand für einen neuen Run initialisieren."""
    global last_score, game_state

    reset_game_state()
    last_score = 0
    game_state = "RUNNING"

    update_display()
    show_effect("READY!", 700)
    play_start_new_game()


# =========================================
#              STARTSETUP
# =========================================

load_highscore()
update_display()


# =========================================
#                 HAUPTSCHLEIFE
# =========================================

while True:
    now = ticks_ms()

    # Sound-Sequenzen non-blocking updaten
    sound_update(now)

    # Abgelaufene Timer zurücksetzen (verhindert Fehler beim Tick-Überlauf)
    if effect_text and not timer_active(effect_until, now):
        effect_text = None
        effect_until = None
        update_display()
    if weapon_slow_until is not None and not timer_active(weapon_slow_until, now):
        weapon_slow_until = None
    if weapon_mono_until is not None and not timer_active(weapon_mono_until, now):
        weapon_mono_until = None
        weapon_mono_color = None

    # === Schüsse: schneller Takt ===
    if game_state == "RUNNING" and ticks_diff(now, last_shot_step) >= SHOT_STEP_MS:
        last_shot_step = now
        update_shots_and_collisions()

    # === Blöcke: langsamerer Takt (mit Slow-Powerup) ===
    current_step_ms = step_ms
    if weapon_slow_until is not None:
        current_step_ms = step_ms * 3 // 2  # 50% langsamer

    if game_state == "RUNNING" and ticks_diff(now, last_step) >= current_step_ms:
        last_step = now
        shift_down(now)
        needs_redraw = True

        if strip_state[0] is not None:
            game_over("Block hat den Boden erreicht")
            continue

    # Button-Handling (Flankenerkennung mit Entprellung)
    for idx, btn in enumerate(buttons):
        current = btn.value  # True = nicht gedrückt, False = gedrückt
        if current == prev_button_state[idx]:
            continue
        if ticks_diff(now, last_button_change[idx]) < DEBOUNCE_MS:
            continue  # Prellen ignorieren
        last_button_change[idx] = now
        prev_button_state[idx] = current
        if not current:
            # Erste Taste öffnet das Zeitfenster für Kombinationen
            if combo_until is None:
                combo_until = ticks_add(now, COMBO_WINDOW_MS)
            combo_mask |= BTN_BITS[idx]

    # Zeitfenster abgelaufen -> Schuss in der gemischten Farbe
    if combo_until is not None and not timer_active(combo_until, now):
        color_idx = MASK_TO_COLOR[combo_mask]
        combo_mask = 0
        combo_until = None

        if game_state in ("START", "GAME_OVER"):
            start_new_game()
        elif game_state == "RUNNING":
            if mono_active(now):
                color_idx = weapon_mono_color
            shots.append([color_idx, 0])
            play_shot(color_idx)
            needs_redraw = True

    # === LED-Streifen: fester Bild-Takt, nur wenn sich etwas geändert hat ===
    if needs_redraw and ticks_diff(now, last_frame) >= FRAME_MS:
        last_frame = now
        needs_redraw = False
        render_strip()

    time.sleep(0.002)
