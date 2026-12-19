# -*- coding: utf-8 -*-
"""Тест микрофона: записать фразу и сравнить варианты усиления.

Запуск (говорите 5 секунд после старта):
  python mic_test.py
  python mic_test.py --seconds 7
  python mic_test.py --file my_record.wav

Скрипт сохраняет сырую запись в папку mic_samples и печатает распознанный
текст для трёх наборов усиления — чтобы понять, можно ли говорить тихо,
далеко от микрофона или в сторону, не теряя качество.
"""
import argparse
import datetime
import pathlib
import sys
import time

import numpy as np
import sounddevice as sf_device
import soundfile as sf

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import dictate  # noqa: E402

SAMPLE_RATE = 16000


def save_raw(raw: np.ndarray, seconds: float) -> pathlib.Path:
    folder = HERE / "mic_samples"
    folder.mkdir(exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = folder / f"mic-{stamp}-{seconds:.0f}s.wav"
    with __import__("wave").open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(raw.tobytes())
    return path


def scaled(raw: np.ndarray, gain: float) -> np.ndarray:
    return np.clip(raw.astype(np.int32) * gain, -32768, 32767).astype(np.int16)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--device", type=int, default=None,
                    help="номер микрофона из --list-devices (по умолчанию системный)")
    ap.add_argument("--file", default=None,
                    help="проверить готовый wav вместо записи с микрофона")
    args = ap.parse_args()

    if args.file:
        raw, sr = sf.read(args.file, dtype="int16")
        raw = raw.reshape(-1)
        if sr != SAMPLE_RATE:
            n = int(round(len(raw) * SAMPLE_RATE / sr))
            raw = np.interp(np.linspace(0, len(raw) - 1, n),
                            np.arange(len(raw)), raw).astype(np.int16)
        print(f">> файл: {args.file}, {len(raw) / SAMPLE_RATE:.1f} с")
    else:
        print(f">> запись {args.seconds:g} с — говорите сейчас...", flush=True)
        dev = args.device
        if dev is not None and dev < 0:
            dev = None
        data = sf_device.rec(int(SAMPLE_RATE * args.seconds),
                             samplerate=SAMPLE_RATE, channels=1,
                             dtype="int16", device=dev)
        sf_device.wait()
        raw = data.reshape(-1).copy()
        saved = save_raw(raw, args.seconds)
        print(f">> сохранено: {saved}")

    peak = int(np.abs(raw).max())
    rms = float(np.sqrt(np.mean(np.square(raw.astype(np.float32)))))
    print(f">> сырой сигнал: пик {peak}, средний уровень {rms:.1f}")

    import gigaam
    print(">> загрузка GigaAM v4 и VAD...", flush=True)
    model = gigaam.load_model("v4_rnnt")
    dictate._load_vad_model()

    variants = [
        ("вариант 64 (было): вход x2, до x64, пик 10000", 2.0, 10000, 64.0),
        ("вариант 128 (текущий): вход x2, до x128, пик 10000", 2.0, 10000, 128.0),
        ("вариант 128 с пиком 14000: вход x2, до x128", 2.0, 14000, 128.0),
        ("сильный: вход x4, до x256, пик 16000", 4.0, 16000, 256.0),
    ]
    for label, gain, target, max_gain in variants:
        dictate.TARGET_PEAK = int(target)
        dictate.MAX_AUTO_GAIN = float(max_gain)
        audio = scaled(raw, gain)
        vad_ok = dictate._vad_has_speech(audio)
        t0 = time.monotonic()
        try:
            text = dictate.transcribe_gigaam(model, audio, "ru")
        except Exception as e:
            text = f"[ошибка: {e}]"
        dt = time.monotonic() - t0
        print(f"\n--- {label} ---")
        print(f"VAD слышит речь: {vad_ok}; время распознавания: {dt:.2f} с")
        print(f"Текст: {text or '(пусто)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
