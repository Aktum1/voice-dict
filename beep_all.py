"""Один файл: все 5 вариантов сигналов старта/стопа подряд."""
import numpy as np
import soundfile as sf

SR = 44100


def tone(freq, ms, vol=0.25, shape="sine"):
    n = int(SR * ms / 1000)
    t = np.arange(n) / SR
    wave = np.sin(2 * np.pi * freq * t) if shape == "sine" else np.sign(np.sin(2 * np.pi * freq * t))
    env = np.ones(n)
    a = min(int(SR * 0.008), n // 2)
    env[:a] = np.linspace(0, 1, a)
    env[-a:] = np.linspace(1, 0, a)
    return (wave * env * vol).astype(np.float32)


def click(freq, ms=40, vol=0.3):
    n = int(SR * ms / 1000)
    t = np.arange(n) / SR
    body = np.sin(2 * np.pi * freq * t) * np.exp(-t * 60)
    noise = np.random.default_rng(0).standard_normal(n) * np.exp(-t * 300) * 0.3
    return ((body + noise) * vol).astype(np.float32)


VARIANTS = [
    ("1", tone(880, 80, 0.25, "square"), tone(660, 80, 0.25, "square")),
    ("2", tone(880, 70, 0.15), tone(660, 70, 0.15)),
    ("3", tone(1200, 45, 0.18), tone(500, 45, 0.18)),
    ("4", click(1800), click(900)),
    ("5",
     np.concatenate([tone(880, 60, 0.18), tone(1320, 70, 0.18)]).astype(np.float32),
     np.concatenate([tone(1320, 60, 0.18), tone(660, 70, 0.18)]).astype(np.float32)),
]

def zeros(sec):
    return np.zeros(int(SR * sec), dtype=np.float32)

parts = []
for name, start, stop in VARIANTS:
    # перед каждым вариантом — длинная пауза, чтобы отличать
    parts += [zeros(1.2), start, zeros(0.5), stop, zeros(0.8)]

track = np.concatenate(parts)
sf.write("beep_all.wav", track, SR)
print(f"beep_all.wav записан ({len(track)/SR:.1f}с)")
print("Порядок: вариант 1, пауза, вариант 2, ... вариант 5")
print("Каждый вариант: СТАРТ (пауза 0.5с) СТОП")
