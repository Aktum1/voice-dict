"""Демо сигналов старта/стопа: проигрывает 5 вариантов по порядку."""
import time

import numpy as np
import sounddevice as sd

SR = 44100


def tone(freq: float, ms: int, vol: float = 0.25, shape: str = "sine") -> np.ndarray:
    """Мягкий тон с огибающей (без щелчка на границах)."""
    n = int(SR * ms / 1000)
    t = np.arange(n) / SR
    wave = np.sin(2 * np.pi * freq * t) if shape == "sine" else np.sign(np.sin(2 * np.pi * freq * t))
    env = np.ones(n)
    a = min(int(SR * 0.008), n // 2)  # 8 мс атаки/затухания
    env[:a] = np.linspace(0, 1, a)
    env[-a:] = np.linspace(1, 0, a)
    return (wave * env * vol).astype(np.float32)


def sweep(f1: float, f2: float, ms: int, vol: float = 0.25) -> np.ndarray:
    """Плавный переход тона вверх/вниз (для двухтонных сигналов)."""
    n = int(SR * ms / 1000)
    t = np.arange(n) / SR
    freq = np.linspace(f1, f2, n)
    phase = 2 * np.pi * np.cumsum(freq) / SR
    env = np.ones(n)
    a = min(int(SR * 0.008), n // 2)
    env[:a] = np.linspace(0, 1, a)
    env[-a:] = np.linspace(1, 0, a)
    return (np.sin(phase) * env * vol).astype(np.float32)


def click(freq: float, ms: int = 40, vol: float = 0.3) -> np.ndarray:
    """Мягкий щелчок: затухающий тон + немного «воздуха»."""
    n = int(SR * ms / 1000)
    t = np.arange(n) / SR
    body = np.sin(2 * np.pi * freq * t) * np.exp(-t * 60)
    noise = np.random.default_rng(0).standard_normal(n) * np.exp(-t * 300) * 0.3
    return ((body + noise) * vol).astype(np.float32)


VARIANTS = [
    ("текущий: резкий квадрат 880/660", tone(880, 80, 0.25, "square"), tone(660, 80, 0.25, "square")),
    ("мягкий синус, тише 880/660", tone(880, 70, 0.15), tone(660, 70, 0.15)),
    ("тонкие тона 1200/500, короткие", tone(1200, 45, 0.18), tone(500, 45, 0.18)),
    ("щелчки (как диктофон)", click(1800), click(900)),
    ("двухтонный: вверх=старт, вниз=стоп",
     (np.concatenate([tone(880, 60, 0.18), tone(1320, 70, 0.18)])).astype(np.float32),
     (np.concatenate([tone(1320, 60, 0.18), tone(660, 70, 0.18)])).astype(np.float32)),
]

for i, (name, start, stop) in enumerate(VARIANTS, 1):
    print(f"--- Вариант {i}: {name} ---", flush=True)
    print("    старт:", flush=True)
    sd.play(start, SR); sd.wait()
    time.sleep(0.35)
    print("    стоп:", flush=True)
    sd.play(stop, SR); sd.wait()
    time.sleep(1.0)

print("Готово. Напиши номер понравившегося (можно '1' или '3').", flush=True)
