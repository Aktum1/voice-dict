# -*- coding: utf-8 -*-
"""Проверка dictate.py: стриминговая разрезка + пробел между сессиями."""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dictate

# настоящую функцию вставки бережём: ниже по тексту её подменяют на лог
REAL_PASTE_UNICODE = dictate.paste_unicode


# ---------- фиктивные часы и микрофон ----------
class Clock:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s


clock = Clock()
dictate.time = clock          # record()/paste_text() берут время отсюда
dictate.beep = lambda *a, **k: None

BLOCK = int(dictate.SAMPLE_RATE * dictate.BLOCK_SEC)
LOUD = np.full(BLOCK, 5000, dtype=np.int16)
QUIET = np.zeros(BLOCK, dtype=np.int16)


class FakeStream:
    def __init__(self, blocks):
        self.blocks = list(blocks)
        self.i = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n):
        if self.i >= len(self.blocks):          # поток кончился — стопаем запись
            dictate._recording.clear()
            return np.zeros((n, 1), dtype=np.int16), False
        b = self.blocks[self.i]
        self.i += 1
        clock.t += dictate.BLOCK_SEC
        return b.reshape(n, 1), False


def run(blocks):
    """Прогоняет record() на фейковом потоке, возвращает список кусков."""
    got = []
    dictate._recording.clear()
    dictate._session += 1
    sid = dictate._session
    dictate._recording.set()
    old = dictate.sd.InputStream
    dictate.sd.InputStream = lambda **kw: FakeStream(blocks)
    try:
        audio = dictate.record(sid, on_segment=lambda seg, meta=None: got.append(seg))
    finally:
        dictate.sd.InputStream = old
        dictate._recording.clear()
    assert audio is None, "в стриминге record() должен возвращать None"
    return got


fails = []


def check(name, cond, detail=""):
    print(("  OK   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not cond:
        fails.append(name)


# ---------- 1. речь / пауза / речь / пауза / речь ----------
print("1) разрезка по паузам (0.5 c)")
segs = run([LOUD] * 10 + [QUIET] * 10 + [LOUD] * 10 + [QUIET] * 10 + [LOUD] * 10)
lens = [len(s) / dictate.SAMPLE_RATE for s in segs]
check("три куска", len(segs) == 3, f"получено {len(segs)}: {[round(x,2) for x in lens]}")
check("в каждом куске есть речь",
      all(int(np.abs(s).max()) > dictate.SILENCE_THRESHOLD for s in segs))
check("длины разумные", all(0.9 <= x <= 2.5 for x in lens), f"{[round(x,2) for x in lens]}")

# ---------- 2. сплошная речь: до дедлайна слово не режем ----------
print("2) сплошная речь 9 c — одного куска, границы нет")
segs = run([LOUD] * 90)
lens = [len(s) / dictate.SAMPLE_RATE for s in segs]
check("один кусок", len(segs) == 1, f"{len(segs)}: {[round(x,2) for x in lens]}")
check("длина ~9 c", len(segs) == 1 and 8.8 <= lens[0] <= 9.2, f"{[round(x,2) for x in lens]}")

# ---------- 2b. дедлайн: совсем сплошная речь ----------
DLINE = dictate.LIVE_MAX_SEC + dictate.LIVE_OVER_SEC
print("2b) дедлайн %.0f c" % DLINE)
segs = run([LOUD] * 120)
lens = [len(s) / dictate.SAMPLE_RATE for s in segs]
check("два куска", len(segs) == 2, f"{len(segs)}: {[round(x,2) for x in lens]}")
check("первый ровно по дедлайну",
      len(segs) == 2 and DLINE - 0.1 <= lens[0] <= DLINE + 0.3,
      f"{[round(x,2) for x in lens]}")

# ---------- 3. одна тишина -> ничего не отправляем ----------
print("3) тишина")
segs = run([QUIET] * 20)
check("нет кусков", len(segs) == 0, f"{len(segs)}")

# ---------- 4. короткая речь до стопа -> уходит хвостом ----------
print("4) короткая фраза до стопа")
segs = run([LOUD] * 4 + [QUIET] * 3)
check("один кусок", len(segs) == 1, f"{len(segs)}")
check("длина ~0.7 c (речь + запас на хвост)",
      len(segs) == 1 and 0.3 <= len(segs[0]) / dictate.SAMPLE_RATE <= 0.9,
      f"{[round(len(s)/dictate.SAMPLE_RATE,2) for s in segs]}")

# ---------- 4b. щелчок в тишине не должен уходить в распознавание ----------
# Кусок короче 0.5 с в логе давал пустой текст: щелчок/шорох + пауза
# набирали LIVE_MIN_SEC, а речи там почти не было. Теперь смотрим на
# длительность ГРОМКОЙ речи, а не на размер куска.
print("4b) щелчок в тишине отбрасывается")
segs = run([LOUD] * 1 + [QUIET] * 20)     # 0.1 с шума, 2 с тишины
check("ни одного куска", len(segs) == 0, f"{len(segs)}")

segs = run([QUIET] * 20)                  # чистая тишина
check("чистая тишина тоже без кусков", len(segs) == 0, f"{len(segs)}")

# ---------- 5. граница куска не должна приходиться на слово ----------
# Паузы 0.4 с — короче LIVE_GAP, значит обычный разрез тут не сработает и
# раньше кусок резался бы ровно на 8.0 с, посреди слова. Теперь после лимита
# ловим короткую паузу, а рубить без паузы можно только на дедлайне.
print("5) границы только внутри пауз (паузы 0.4 c, лимит %.0f c)" % dictate.LIVE_MAX_SEC)
pattern = ([LOUD] * 8 + [QUIET] * 4) * 10     # 12 c: речь 0.8 с / пауза 0.4 с
raw_end_loud = []
orig_emit = dictate._emit_segment

def spy_emit(chunks, on_segment, meta=None):
    a = np.concatenate(chunks).reshape(-1)
    raw_end_loud.append(int(np.abs(a[-BLOCK:]).max()) > dictate.SILENCE_THRESHOLD)
    return orig_emit(chunks, on_segment, meta)

dictate._emit_segment = spy_emit
try:
    segs = run(pattern)
finally:
    dictate._emit_segment = orig_emit
check("два куска", len(segs) == 2, f"{len(segs)}")
check("ни одна граница не упала в речь", not any(raw_end_loud),
      f"последний блок куска громкий: {raw_end_loud}")

# ---------- 6. пробел между сессиями ----------
print("6) пробел при возобновлении записи")
pasted = []
dictate.paste_unicode = pasted.append
dictate.PASTE_MODE = "unicode"
dictate._need_space = False
dictate._pasting = False
dictate._paste_done_at = 0.0

dictate.paste_text("Привет")
dictate.paste_text("мир")
check("вторая вставка через пробел", pasted == ["Привет", " мир"], f"{pasted}")
check("_need_space=True после вставки без пробела", dictate._need_space is True)

dictate.paste_text(" идёт")
check("пробел не удваивается", pasted[-1] == " идёт", f"{pasted[-1]!r}")
check("_need_space=True, хвост — буква", dictate._need_space is True)

dictate.paste_text("конец ")
check("свой пробел в начале не растит чужой", pasted[-1] == " конец ", f"{pasted[-1]!r}")
check("_need_space=False, хвост — пробел", dictate._need_space is False)

dictate.paste_text("новое")
check("после хвоста-пробела пробеля не добавляем",
      pasted[-1] == "новое", f"{pasted[-1]!r}")

# ---------- 7. сброс пробела, если юзер сам печатает ----------
print("7) сброс пробела при ручном наборе")
pasted.clear()
dictate._need_space = False
dictate._paste_done_at = 0.0
dictate.paste_text("мир")
combo = object()
dictate._maybe_drop_space("x", combo)                 # сразу после вставки — ждём
check("в первые 0.5 с пробел не трогаем", dictate._need_space is True)
clock.t += 1.0
dictate._maybe_drop_space(combo, combo)               # это сам хоткей
check("нажатие самого хоткея пробел не сбрасывает", dictate._need_space is True)
check("хоткей не трогает и букву", dictate._need_capital is False)
dictate._maybe_drop_space("x", combo)
check("после ручного нажатия пробел сброшен", dictate._need_space is False)
check("ручное нажатие сбрасывает и букву", dictate._need_capital is True)
check("повторный вызов безопасен", dictate._maybe_drop_space("x", combo) is None)

# ---------- 8. контекст пунктуации ----------
# Точка на границе куска почти ничего не значит: модель её ставит по
# интонации, не зная, что фраза продолжается. Решаем по паузе и по словам.
print("8) точка на границе куска")

short = {"last_loud": clock.t, "resumed": clock.t + 0.4}
check("точка стоит + фраза закончена — оставляем даже при короткой паузе",
      dictate._fix_terminal_punct("Я тут думал.", short) == "Я тут думал.",
      repr(dictate._fix_terminal_punct("Я тут думал.", short)))

long_ = {"last_loud": clock.t, "resumed": clock.t + 2.0}
check("длинная пауза: точка остаётся",
      dictate._fix_terminal_punct("Всё готово.", long_) == "Всё готово.",
      repr(dictate._fix_terminal_punct("Всё готово.", long_)))

check("даже при длинной паузе точка убирается после «и»",
      dictate._fix_terminal_punct("Я пошёл и.", long_) == "Я пошёл и",
      repr(dictate._fix_terminal_punct("Я пошёл и.", long_)))

check("после предлога точка убирается",
      dictate._fix_terminal_punct("Он пошёл в.", long_) == "Он пошёл в")

check("вопросительный знак не трогаем",
      dictate._fix_terminal_punct("Ты там?", long_) == "Ты там?")

check("если точки нет — текст как есть",
      dictate._fix_terminal_punct("Привет", short) == "Привет")

check("meta=None (файл целиком) доверяем модели",
      dictate._fix_terminal_punct("Всё готово.", None) == "Всё готово.")

waiting = {"last_loud": clock.t - 0.7, "resumed": None}
check("речь ещё не возобновилась — ждём и доверяем модели",
      dictate._fix_terminal_punct("Всё готово.", waiting) == "Всё готово.")

# главное: точку мы теперь СТАВИМ, а не снимаем — её как раз и не хватало
final = {"last_loud": clock.t, "resumed": None, "final": True}
check("точки нет + длинная пауза: ставим",
      dictate._fix_terminal_punct("Конец фразы", long_) == "Конец фразы.",
      repr(dictate._fix_terminal_punct("Конец фразы", long_)))
check("конец записи: точку дописываем",
      dictate._fix_terminal_punct("Конец фразы", final) == "Конец фразы.")
check("точки нет + короткая пауза: не ставим",
      dictate._fix_terminal_punct("Продолжение мысли", short) == "Продолжение мысли")
check("точки нет + незаконченное слово: не ставим",
      dictate._fix_terminal_punct("Я пошёл и", long_) == "Я пошёл и")
check("восклицательный не трогаем",
      dictate._fix_terminal_punct("Ура!", short) == "Ура!")
check("meta=None не трогает текст вообще",
      dictate._fix_terminal_punct("Конец", None) == "Конец")

# ---------- 9. вставка идёт партиями, а не по символу ----------
# Раньше: 2 вызова SendInput + пауза 5 мс на каждый символ (100 знаков ~0.5 с).
# Теперь: один вызов на партию из PASTE_BATCH символов.
print("9) вставка одним вызовом SendInput на партию")
import ctypes as _ct

_saved_send = _ct.windll.user32.SendInput
_calls = []


def _fake_send(n, arr, size):
    _calls.append(n)
    return n


_ct.windll.user32.SendInput = _fake_send
try:
    _calls.clear()
    REAL_PASTE_UNICODE("abcdefgh")      # 8 символов -> ровно одна партия
    eight = list(_calls)
    _calls.clear()
    REAL_PASTE_UNICODE("a" * 20)        # 20 символов -> 8 + 8 + 4
    twenty = list(_calls)
finally:
    _ct.windll.user32.SendInput = _saved_send

check("8 символов = один вызов SendInput", eight == [16], f"{eight}")
check("20 символов = партии 8/8/4", twenty == [16, 16, 8], f"{twenty}")
check("событий столько, сколько нужно", sum(twenty) == 40, f"{sum(twenty)}")

# ---------- 10. отложенная точка: текст сразу, точка следом ----------
print("10) отложенная точка")
unknown = {"last_loud": clock.t, "resumed": None}
now = clock.t

check("пауза ещё не ясна — точку откладываем",
      dictate._defer_dot("Конец фразы", unknown) is True)
check("решить можно сразу — не откладываем",
      dictate._defer_dot("Конец фразы", long_) is False)
check("точка модели откладывается — вдруг фраза продолжится",
      dictate._defer_dot("Конец фразы.", unknown) is True)
check("точка после незаконченного слова не откладывается",
      dictate._defer_dot("Я пошёл и.", unknown) is False)
check("восклицание не откладываем",
      dictate._defer_dot("Ура!", unknown) is False)
check("незаконченное слово — не откладываем",
      dictate._defer_dot("Я пошёл и", unknown) is False)
check("вопрос — не откладываем", dictate._defer_dot("Ты там?", unknown) is False)
check("конец записи — решаем сразу",
      dictate._defer_dot("Конец фразы", final) is False)
check("meta=None — не откладываем", dictate._defer_dot("Конец", None) is False)

check("решение: ещё рано -> wait", dictate._dot_decision(unknown, now) == "wait")
check("решение: пауза дозрела -> add",
      dictate._dot_decision(unknown, now + 2.0) == "add")
check("решение: короткая пауза -> skip",
      dictate._dot_decision(short, now) == "skip")
check("решение: длинная пауза -> add",
      dictate._dot_decision(long_, now) == "add")
check("решение: конец записи -> add",
      dictate._dot_decision(final, now) == "add")
check("решение: meta=None -> skip", dictate._dot_decision(None, now) == "skip")

# ---------- 11. Enter: второй стоп ----------
print("11) Enter как второй стоп")

kb = dictate.keyboard
dictate._recording.clear()
check("без записи Enter не стопает",
      dictate._enter_stops(kb.Key.enter) is False)
check("другая клавиша не стопает",
      dictate._enter_stops(kb.Key.space) is False)
check("буква не стопает", dictate._enter_stops("a") is False)

dictate._recording.set()
check("во время записи Enter стопает",
      dictate._enter_stops(kb.Key.enter) is True)
check("правый Ctrl сюда не идёт",
      dictate._enter_stops(kb.Key.ctrl_r) is False)
dictate._recording.clear()
check("после сброса снова не стопает",
      dictate._enter_stops(kb.Key.enter) is False)

# ---------- 12. точка на паузе внутри фразы -> запятая ----------
# Сценарий бага: «Потратил [пауза] Наверное, часов пять...». Модель ставит
# точку по интонации паузы, но фраза продолжается — знак должен решиться
# по началу следующего куска.
print("12) точка -> запятая по продолжению фразы")

check("вводное слово в начале куска — продолжение",
      dictate._continues("Наверное, часов пять") is True)
check("мера количества — продолжение",
      dictate._continues("часов пять") is True)
check("цифра — продолжение", dictate._continues("5 минут назад") is True)
check("неопределённое местоимение — продолжение",
      dictate._continues("«Какой-то» случай") is True)
check("новое предложение — не продолжение",
      dictate._continues("Сходи в магазин") is False)
check("вопрос — не продолжение",
      dictate._continues("Что дальше?") is False)
check("предлог в начале — не продолжение (новое предложение)",
      dictate._continues("В магазин сходи") is False)

pasted.clear()
dictate._need_space = False
dictate._need_capital = True
dictate._pasting = False
dictate._paste_done_at = 0.0
dictate._user_typed = False
dictate._PENDING_DOT = None
dictate._JOIN_NEXT = False

# сам баг: точку модели подержали, пришло продолжение
meta12 = {"last_loud": clock.t, "resumed": None, "model_dot": True}
dictate.paste_text("Потратил")
dictate._PENDING_DOT = {"meta": meta12, "text": "Потратил", "model_dot": True}
dictate._flush_dot("Наверное, часов пять на то, чтобы его допилить")
check("решение — склеить запятой", dictate._JOIN_NEXT is True,
      f"_JOIN_NEXT={dictate._JOIN_NEXT}")
dictate.paste_text("Наверное, часов пять на то, чтобы его допилить")
check("«Потратил, наверное, часов пять...»",
      pasted == ["Потратил", ", наверное, часов пять на то, чтобы его допилить"],
      f"{pasted}")

# продолжения нет — точка модели восстанавливается
pasted.clear()
dictate._need_space = False
dictate._need_capital = True
dictate._user_typed = False
dictate._PENDING_DOT = None
dictate._JOIN_NEXT = False
meta12b = {"last_loud": clock.t, "resumed": None, "model_dot": True}
dictate.paste_text("Всё готово")
dictate._PENDING_DOT = {"meta": meta12b, "text": "Всё готово", "model_dot": True}
dictate._flush_dot("Сходи в магазин")
check("точка восстановлена перед новым предложением",
      pasted == ["Всё готово", "."], f"{pasted}")
dictate.paste_text("Сходи в магазин")
check("новое предложение — с заглавной и пробелом",
      pasted == ["Всё готово", ".", " Сходи в магазин"], f"{pasted}")

# пока запись идёт, таймер точку не решает — ждём следующий кусок
pasted.clear()
dictate._user_typed = False
meta12c = {"last_loud": clock.t - 5.0, "resumed": None}   # пауза уже длинная
dictate._PENDING_DOT = {"meta": meta12c, "text": "Подумал", "model_dot": True}
dictate._recording.set()
clock.t += 1.0
dictate._flush_dot()
check("запись идёт — таймер точку не решает",
      dictate._PENDING_DOT is not None and pasted == [], f"{pasted}")
dictate._recording.clear()
dictate._flush_dot()
check("запись кончилась — точка дописана",
      dictate._PENDING_DOT is None and pasted == ["."], f"{pasted}")

# речь возобновилась: ждём текст следующего куска, а не решаем по паузе
pasted.clear()
dictate._user_typed = False
meta12d = {"last_loud": clock.t - 3.0, "resumed": clock.t - 2.0}
dictate._PENDING_DOT = {"meta": meta12d, "text": "Подумал", "model_dot": False}
dictate._recording.set()
dictate._flush_dot()
check("речь возобновилась — ждём следующий кусок",
      dictate._PENDING_DOT is not None and pasted == [], f"{pasted}")

# пришедшее продолжение решает вопрос даже при длинной паузе
meta12e = {"last_loud": clock.t - 3.0, "resumed": clock.t - 2.0}
dictate._PENDING_DOT = {"meta": meta12e, "text": "Подумал", "model_dot": False}
dictate._JOIN_NEXT = False
dictate._flush_dot("Наверное, он опоздает")
check("длинная пауза + продолжение -> запятая",
      dictate._PENDING_DOT is None and dictate._JOIN_NEXT is True)

dictate._recording.clear()
dictate._PENDING_DOT = None
dictate._JOIN_NEXT = False
dictate._need_capital = True
dictate._need_space = False
dictate._user_typed = False

print()
print("ПРОВАЛЕНО:" if fails else "ВСЁ ОК", fails)
sys.exit(1 if fails else 0)