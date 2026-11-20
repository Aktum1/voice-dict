"""Долгий тест: запись N секунд -> сохранение -> прогон через оба движка."""
import sys
import time

import dictate as d

dur = float(sys.argv[1]) if len(sys.argv) > 1 else 20.0

print(f">> запишем {dur:.0f} секунд. Говори начнём через 5 секунд...")
for i in range(5, 0, -1):
    print(f"   {i}...")
    time.sleep(1)

d._recording.set()
audio = d.record(duration=dur)
d._recording.clear()
if audio is None:
    print(">> тишина, ничего не записано")
    sys.exit(1)

d.save_wav("sample_long.wav", audio)
print(f">> записано {len(audio) / d.SAMPLE_RATE:.1f}с -> sample_long.wav")
print()

for eng in ("whisper", "gigaam"):
    print(f"=== {eng.upper()} ===")
    t0 = time.monotonic()
    if eng == "whisper":
        from faster_whisper import WhisperModel
        m = WhisperModel("small", device="cpu", compute_type="int8")
        text = d.transcribe_whisper(m, audio, "ru")
    else:
        import gigaam
        m = gigaam.load_model("v3_e2e_rnnt")
        text = d.transcribe_gigaam(m, audio, "ru")
    dt = time.monotonic() - t0
    print(f"РЕЗУЛЬТАТ ({dt:.1f}с): {text}")
    print()
