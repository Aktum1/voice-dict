"""Сохраняет 5 вариантов сигналов старта/стопа в wav-файлы."""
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
    ("1_tekushchiy_rezkii", tone(880, 80, 0.25, "square"), tone(660, 80, 0.25, "square")),
    ("2_myagkiy_sinus", tone(880, 70, 0.15), tone(660, 70, 0.15)),
    ("3_tonkie_tona", tone(1200, 45, 0.18), tone(500, 45, 0.18)),
    ("4_schelchki", click(1800), click(900)),
    ("5_dvuh tonnyy",
     np.concatenate([tone(880, 60, 0.18), tone(1320, 70, 0.18)]).astype(np.float32),
     np.concatenate([tone(1320, 60, 0.18), tone(660, 70, 0.18)]).astype(np.float32),
}

# каждый файл: [пауза 0.4с] старт-сигнал [пауза 0.6с] стоп-сигнал [пауза 0.4с]
gap1 = np.zeros(int(SR * 0.4), dtype=np.float32)
gap2 = np.zeros(int(SR * 0.6), dtype=np.float32)

for name, start, stop in VARIANTS:
    track = np.concatenate([gap1, start, gap2, stop, gap1])
    sf.write(f"beep_{name}.wav", track, SR)
    print(f"beep_{name}.wav  (сначала старт, потом стоп)")

print("\nГотово")
