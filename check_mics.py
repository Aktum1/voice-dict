import sounddevice as sd, numpy as np
devs = sd.query_devices()
for i, d in enumerate(devs):
    if d["max_input_channels"] == 0:
        continue
    try:
        peak = 0
        with sd.InputStream(device=i, samplerate=16000, channels=1, dtype="int16") as s:
            for _ in range(25):
                data, _ = s.read(1600)
                peak = max(peak, int(np.abs(data).max()))
        mark = " <== есть сигнал" if peak > 300 else ""
        print(f"{i:2d} peak={peak:5d}  {d['name']}{mark}")
    except Exception as e:
        print(f"{i:2d} ERROR {e}")
