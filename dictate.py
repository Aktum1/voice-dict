"""
Голосовой диктант: офлайн, горячая клавиша (правый Ctrl), вставка текста в любое окно.

Движки:
  --engine gigaam  (по умолчанию, GigaAM v3_e2e_rnnt, Сбер, пунктуация + нормализация)
  --engine whisper (запасной, faster-whisper small)

Стриминг (по умолчанию):
  пока говоришь, речь режется на куски по паузам (пауза >= --live-gap сек).
  Каждый кусок сразу уходит в фоновое распознавание и вставляется в окно, не
  дожидаясь конца записи: текст появляется по ходу речи, распознавание идёт в
  пересчёт с записью.
  Граница куска никогда не ставится посреди слова: разрез происходит только
  внутри паузы. Если же речь идёт без пауз уже --live-max сек, начинаем
  ловить короткую паузу (0.3 с), а совсем без паузы режем лишь на дедлайне
  --live-max + 2 сек — такое случается только на сплошной речи без вздоха.
  --no-live — старое поведение: распознаём всё целиком после стопа.

Пробел между сессиями:
  остановил запись и снова включил — новый текст вставляется через пробел.
  Если ты сам что-то понажимал после вставки — пробел не добавляем.

Хоткей: правый Ctrl (нажал — старт, нажал — стоп). Автостоп через 15 с тишины
(значение --silence-timeout), плюс жёсткий предел длины сессии.
Вставка: посимвольно через Windows SendInput (UNICODE), без Ctrl+V.

Enter — второй стоп: во время записи нажатие Enter гасит запись со всеми
вытекающими (сигнал, дописывание хвоста) — как второй правый Ctrl. Сама
клавиша при этом проходит в приложение как обычно: диктант её не
перехватывает.

Использование:
  python dictate.py                      # демон с GigaAM
  python dictate.py --engine whisper     # демон с Whisper
  python dictate.py --no-live            # как раньше: текст после стопа
  python dictate.py --live-gap 0.4 --live-max 6
  python dictate.py --test               # запись 5 с, вывод, не демон
  python dictate.py --file sample.wav    # расшифровка готового файла
  python dictate.py --list-devices       # список микрофонов

Стиль и голос (модули лежат в ../zhirinovsky):
  --style   переписать распознанный текст манерой Жириновского до вставки
  --voice   озвучить результат его голосом (модель крутится на сервере)
  Независимы: можно только переписывать, только озвучивать или оба сразу.
  python dictate.py --style --voice
  python dictate.py --style --voice --tts-url http://127.0.0.1:8765
  Озвучка ждёт конца записи: сначала диктуешь, потом он говорит.
"""
import argparse
import ctypes
import os
import pathlib
import queue
import sys
import threading
import time
import traceback
import wave
import winsound
from ctypes import wintypes

import numpy as np
import pyperclip
import sounddevice as sd
from pynput import keyboard

# ------------------------- настройки -------------------------
SAMPLE_RATE = 16000
CHANNELS = 1
INPUT_DEVICE = 0
HOTKEY = "ctrl_r"
MAX_DURATION_SEC = 120
SILENCE_TIMEOUT_SEC = 15    # автостоп: сколько тишины ждём, прежде чем закрыть
SILENCE_THRESHOLD = 300
MIN_DURATION_SEC = 0.15

# стриминг: как режем речь на куски
#
# Главное правило: граница куска никогда не должна приходиться на слово.
# Обычный разрез ждёт паузу >= LIVE_GAP_SEC, поэтому он всегда попадает в
# тишину. Если речь идёт без пауз уже LIVE_MAX_SEC — начинаем ловить и короткую
# паузу (LIVE_SHORT_GAP_SEC), а рубить без паузы разрешаем только на дедлайне
# LIVE_MAX_SEC + LIVE_OVER_SEC (такое бывает только на совсем сплошной речи).
BLOCK_SEC = 0.1            # шаг чтения с микрофона
LIVE_GAP_SEC = 0.5         # пауза в речи — на этом разрезаем кусок
LIVE_MAX_SEC = 8.0         # с этого момента начинаем ждать ближайшую паузу
LIVE_SHORT_GAP_SEC = 0.3   # после лимита: пауза, которой уже хватает для разреза
LIVE_OVER_SEC = 2.0        # дедлайн: совсем сплошная речь — режем в любом случае
LIVE_MIN_SEC = 0.5         # кусок короче этого отдельно не отправляем
LIVE_MIN_SPEECH_SEC = 0.4  # минимум именно ГРОМКОЙ речи в куске
# ^ ВАЖНО: считать надо речь, а не размер куска. Щелчок мыши/шорох даёт
#   громкий блок в тишине: кусок набирает 0.5 с почти целиком из паузы, уходит
#   на распознавание и возвращает пустоту. За 24 минуты так накопилось
#   76 мусорных кусков — и все 76 были короче 0.5 с и дали пустой текст.
SILENCE_KEEP_SEC = 1.0     # сколько тишины держим перед началом новой речи

# контекст пунктуации: точка на границе куска почти ничего не значит — модель
# её ставит по интонации, не зная, что фраза продолжается. Мы же знаем паузу:
# короткая (думал, перебираешь слова) — точки не должно, длинная — есть.
SENTENCE_GAP_SEC = 1.0     # пауза длиннее этого — считаем концом предложения
MAX_PUNCT_WAIT = 0.6       # сколько ждать «возобновилась ли речь» перед решением

# слова, которыми предложение в русском языке не заканчивается: если перед
# точкой стоит такое — фраза явно не закончена, точку убираем даже при
# длинной паузе (человек просто долго думал).
_UNFINISHED = {
    "и", "а", "но", "или", "либо", "что", "чтобы", "чтоб", "если", "когда",
    "пока", "ибо", "ведь", "бы", "ли", "да", "как", "чем", "где", "кто",
    "чего", "почему", "зачем", "потому", "поэтому", "однако", "зато",
    "в", "во", "на", "с", "со", "к", "ко", "о", "об", "по", "из", "за",
    "для", "от", "до", "у", "под", "над", "про", "при", "без", "через",
    "между", "перед", "около", "через",
}

# глобальное состояние
_recording = threading.Event()
_session = 0                        # номер сессии записи (гонка старт/старт)
_producer_lock = threading.Lock()   # новая запись ждёт, пока старая допишет хвост
_QUEUE: "queue.Queue" = queue.Queue()        # куски аудио -> распознавание
_PASTE_QUEUE: "queue.Queue" = queue.Queue()  # готовый текст -> вставка
_META_QUEUE: "queue.Queue" = queue.Queue()   # метки кусков, парные тексту
_PENDING_DOT = None       # отложенная точка: ждём, пока прояснится пауза
_user_typed = False       # юзер сам печатал — точку в чужое место не лезем
_STYLE_QUEUE: "queue.Queue" = queue.Queue()  # распознано -> переписать стилем
_TTS_QUEUE: "queue.Queue" = queue.Queue()    # готовый текст -> озвучка голосом
PASTE_MODE = "unicode"
# Вставка. Раньше: два вызова SendInput И пауза 5 мс на КАЖДЫЙ символ —
# 100 знаков набирались ~0.5 с, и это целиком шло в видимую задержку.
# Теперь складываем по PASTE_BATCH символов в один буфер и зовём SendInput
# партиями: те же 100 знаков уходят за ~0.07 с.
PASTE_BATCH = 8
PASTE_PAUSE = 0.004

# пробел и заглавная буква между сессиями
_need_space = False
_paste_done_at = 0.0
_pasting = False
_need_capital = True   # ставить ли заглавную в начале следующего куска

# ---------- Лог ----------
# Консоль закрывается вместе с процессом — вместе с ней исчезают и traceback,
# и история. Дублируем весь вывод в dictate.log рядом со скриптом, с меткой
# времени: так всегда видно, чем всё закончилось.
LOG_NAME = "dictate.log"
LOG_LIMIT = 1_000_000

class _Tee:
    def __init__(self, console, log):
        self._c, self._l, self._buf = console, log, ""

    def write(self, s):
        try:
            self._c.write(s)
        except Exception:
            pass
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._l.write(time.strftime("%H:%M:%S ") + line + "\n")
            self._l.flush()

    def flush(self):
        try:
            self._c.flush()
        except Exception:
            pass
        if self._buf:
            self._l.write(time.strftime("%H:%M:%S ") + self._buf)
            self._l.flush()
            self._buf = ""

def setup_log() -> None:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), LOG_NAME)
    try:
        if os.path.exists(path) and os.path.getsize(path) > LOG_LIMIT:
            os.replace(path, path + ".1")
        log = open(path, "a", encoding="utf-8", buffering=1)
    except OSError as e:
        print(">> лог не открылся:", e, flush=True)
        return
    sys.stdout = _Tee(sys.__stdout__, log)
    sys.stderr = _Tee(sys.__stderr__, log)   # traceback'и тоже попадут в файл
    print(f">> --- старт {time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} "
          f"argv={' '.join(sys.argv[1:])} ---", flush=True)

_SINGLETON = None

def _acquire_singleton() -> bool:
    """Разрешает только одну живую копию диктанта.

    Нужно из-за автозапуска: если демон уже работает от входа в систему, а
    поверх него запустить вторую копию, обе поймают один хоткей и каждая
    вставит по своему варианту текста.
    """
    global _SINGLETON
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [ctypes.c_wchar_p, ctypes.c_int, ctypes.c_wchar_p]
        k32.CreateMutexW.restype = ctypes.c_void_p
        ctypes.set_last_error(0)
        handle = k32.CreateMutexW(None, False, r"Local\voice_dictate_singleton")
        if not handle:
            return True                      # не получилось — не мешаем старту
        _SINGLETON = handle                  # держим ручку, пока жив процесс
        return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return True

def _raise_priority(level: str = "high") -> None:
    """Поднимаем приоритет демона, чтобы он не стоял в очереди за ядрами.

    Фон (браузер, синхронизация, мессенджеры) заполняет все ядра, и без этого
    распознавание ждёт своей доли — замер показывал 4-7-кратное замедление.

    Важно понимать, что это делает: приоритет НЕ снижает загрузку процессора
    и не резервирует пустые ядра — в Диспетчере задач может оставаться 100%.
    Он заставляет ОС отдавать ядра нам в первую очередь. Пока диктовка думает,
    остальные процессы откладываются на те доли секунды, а это и есть
    «резерв времени под диктовку».
    """
    classes = {"normal": 0x00000020, "above": 0x00008000, "high": 0x00000080}
    names = {"normal": "обычный", "above": "выше обычного", "high": "высокий"}
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        k32.SetPriorityClass.restype = ctypes.c_int
        ctypes.set_last_error(0)
        if not k32.SetPriorityClass(k32.GetCurrentProcess(),
                                    classes.get(level, classes["high"])):
            raise ctypes.WinError(ctypes.get_last_error())
        print(f">> приоритет процесса: {names.get(level, level)}", flush=True)
    except Exception as e:
        print(">> приоритет не поднялся:", e, flush=True)

# ---------- Paste ----------
# ---------- WinAPI: структуры SendInput ----------
# Определяем один раз на модуль — их использует вставка текста. На 64-битном
# Python sizeof(INPUT) обязан быть 40 байт — иначе SendInput молча портит
# ввод, поэтому проверяем сразу при импорте.
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD)]


class INPUT(ctypes.Structure):
    class _UNION(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT),
                    ("hi", HARDWAREINPUT)]
    _fields_ = [("type", wintypes.DWORD), ("union", _UNION)]


_INPUT_SIZE = ctypes.sizeof(INPUT)
assert _INPUT_SIZE == 40, f"sizeof(INPUT)={_INPUT_SIZE}"


def paste_unicode(text: str) -> None:
    # на каждый символ — пара down/up, но вызов SendInput один на партию
    buf = (INPUT * (PASTE_BATCH * 2))()
    n = 0
    for ch in text:
        code = ord(ch)
        buf[n].type = INPUT_KEYBOARD
        buf[n].union.ki = KEYBDINPUT(0, code, KEYEVENTF_UNICODE, 0, 0)
        n += 1
        buf[n].type = INPUT_KEYBOARD
        buf[n].union.ki = KEYBDINPUT(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0)
        n += 1
        if n == PASTE_BATCH * 2:
            sent = ctypes.windll.user32.SendInput(n, buf, ctypes.sizeof(INPUT))
            if sent != n:
                print(f"[dbg] SendInput: дошло {sent} из {n}", flush=True)
            n = 0
            if PASTE_PAUSE > 0:
                time.sleep(PASTE_PAUSE)
    if n:
        ctypes.windll.user32.SendInput(n, buf, ctypes.sizeof(INPUT))

def _show(text: str) -> None:
    print(f">> вставлено: {text[:120]}{'…' if len(text) > 120 else ''}", flush=True)

def _sentence_closed(text: str) -> bool:
    """Закончилось ли предложение знаком, после которого нужна заглавная.

    GigaAM считает каждый кусок отдельным предложением и пишет первую букву
    с заглавной. Но если это просто длинная пауза внутри фразы — буква должна
    остаться строчной.

    По правилам русского языка конец предложения — точка, вопросительный,
    восклицательный знак и многоточие (в том числе в сочетаниях вроде «?!»).
    Двоеточие, запятая и точка с запятой сюда НЕ входят: после «сказал:»
    новое слово пишется строчным, и точка ставится только перед прямой речью.
    """
    if text.endswith(("\n", "\t")):
        return True
    s = text.rstrip()
    if not s:
        return True
    while s and s[-1] in ")]}\"'»”’":
        s = s[:-1].rstrip()
    return s.endswith((".", "!", "?", "…"))

def paste_text(text: str, join: bool = False) -> None:
    """Вставляет текст выбранным способом.

    Между сессиями ставит пробел, а строчную первую букву — если предыдущее
    вставленное не кончилось знаком препинания.
    join=True — дописываем к тому, что уже вставлено (точку): без пробела
    впереди, иначе получилось бы «слово .».
    """
    global _need_space, _pasting, _paste_done_at, _need_capital, _user_typed

    if not text:
        return

    if not join and _need_space and not text[0].isspace():
        text = " " + text
        print("[dbg] добавлен пробел перед вставкой", flush=True)

    if not _need_capital:
        for i, ch in enumerate(text):
            if not ch.isspace():
                if ch.isupper():
                    text = text[:i] + ch.lower() + text[i + 1:]
                    print("[dbg] заглавная убрана — знака препинания не было",
                          flush=True)
                break

    _need_space = False

    _pasting = True
    try:
        if PASTE_MODE == "unicode":
            paste_unicode(text)
            _show(text)
        else:
            try:
                old = pyperclip.paste()
            except Exception:
                old = None
            pyperclip.copy(text)
            time.sleep(0.15)
            kb = keyboard.Controller()
            if PASTE_MODE == "shiftins":
                with kb.pressed(keyboard.Key.shift):
                    kb.press("insert")
                    kb.release("insert")
            else:
                with kb.pressed(keyboard.Key.ctrl):
                    kb.press("v")
                    kb.release("v")
            time.sleep(0.6)
            if old is not None:
                pyperclip.copy(old)
            _show(text)
        _need_space = not text.endswith((" ", "\n", "\t"))
        _need_capital = _sentence_closed(text)
    finally:
        _paste_done_at = time.monotonic()
        _pasting = False
        _user_typed = False   # сбрасываем: дальше решаем за свою вставку

# ---------- Beep ----------
def beep(freq: int, ms: int) -> None:
    try:
        winsound.Beep(freq, ms)
    except Exception:
        sys.stdout.write('\a'); sys.stdout.flush()

# ---------- Запись ----------
def _trim_audio(audio: np.ndarray) -> np.ndarray | None:
    """Отрезает тишину по краям (с запасом 0.1 с). None, если внутри только тишина."""
    idx = np.where(np.abs(audio) > SILENCE_THRESHOLD)[0]
    if len(idx) == 0:
        return None
    lo = max(0, idx[0] - SAMPLE_RATE // 10)
    hi = min(len(audio), idx[-1] + SAMPLE_RATE // 10)
    return audio[lo:hi]

def _emit_segment(chunks: list[np.ndarray], on_segment, meta=None) -> None:
    seg = np.concatenate(chunks).reshape(-1)
    seg = _trim_audio(seg)
    if seg is None or len(seg) / SAMPLE_RATE < MIN_DURATION_SEC:
        return
    try:
        on_segment(seg, meta)
    except Exception as e:
        print(">> ошибка отправки куска:", e, flush=True)

# ---------- контекст пунктуации ----------
def _sentence_end(meta) -> bool:
    """Правда ли, что кусок закончил предложение.

    meta — общий для записи и распознавания словарь: запись пишет туда
    «resumed» в момент, когда после паузы снова заговорили. Распознавание
    читает его перед вставкой — к этому времени пауза обычно уже разрешена,
    и добавочной задержки это не даёт.
    """
    if not meta:
        return False                      # файл целиком — не гадаем, не лезем
    if meta.get("final"):
        return True                       # запись кончилась — это настоящий конец
    resumed = meta.get("resumed")
    if resumed is None:
        # речь ещё не возобновилась — даём паузе дожить до порога
        wait = meta["last_loud"] + SENTENCE_GAP_SEC - time.monotonic()
        if 0 < wait <= MAX_PUNCT_WAIT:
            time.sleep(wait)
            resumed = meta.get("resumed")
        if resumed is None:
            return True                   # тишина длинная — скорее всего конец
    return (resumed - meta["last_loud"]) >= SENTENCE_GAP_SEC

def _looks_finished(text: str) -> bool:
    """Закончена ли мысль по самим словам (проверка по контексту)."""
    s = text.rstrip().rstrip(".!?…").rstrip()
    if not s:
        return True
    words = s.split()
    last = words[-1].strip("«»()—–,-").lower()
    return last not in _UNFINISHED

def _fix_terminal_punct(text: str, meta=None) -> str:
    """Приводит знак в конце куска к правилу «точку лучше поставить».

    Порядок правил (по обратной связи: ложная точка лучше, чем её отсутствие):
      * meta не передан (файл целиком) — текст не трогаем вовсе;
      * вопросительный/восклицательный уже стоит — не трогаем никогда;
      * перед точкой слово, которым фраза не заканчивается (и, но, в…) —
        точку убираем: тут контекст однозначный;
      * точка уже стоит — оставляем, какой бы ни была пауза;
      * точки нет — ставим, только если пауза явно концевая.
    """
    if meta is None:
        return text
    t = text.rstrip()
    if not t:
        return text
    if t.endswith(("!", "?", "…")):
        return text
    if not t.endswith("."):
        if _looks_finished(t) and _sentence_end(meta):
            print("[dbg] точка добавлена — пауза концевая", flush=True)
            return t + "."
        return text
    if not _looks_finished(t):
        print("[dbg] точка убрана — фраза не закончена", flush=True)
        return t[:-1].rstrip()
    return text

def _defer_dot(text: str, meta=None) -> bool:
    """Правда ли, что точку нужно дописать ПОЗЖЕ, когда прояснится пауза.

    Откладываем только одну ситуацию: движок точку не поставил, фраза по
    словам закончена, а ясно ли это по паузе — мы ещё не знаем. Тогда текст
    вставляется сразу, а точка приезжает следом, как только пауза дозреет.
    """
    if not meta:
        return False
    t = text.rstrip()
    if not t or t.endswith(("!", "?", "…", ".")):
        return False
    if not _looks_finished(t):
        return False
    if meta.get("final") or meta.get("resumed") is not None:
        return False                    # решить можно прямо сейчас
    return True

def _dot_decision(meta, now: float) -> str:
    """Решение по отложенной точке: 'wait' / 'add' / 'skip'."""
    if not meta:
        return "skip"
    if meta.get("final"):
        return "add"                     # запись кончилась — это конец фразы
    resumed = meta.get("resumed")
    if resumed is None:
        return "add" if now >= meta["last_loud"] + SENTENCE_GAP_SEC else "wait"
    return "add" if (resumed - meta["last_loud"]) >= SENTENCE_GAP_SEC else "skip"

def _flush_dot() -> None:
    """Дописывает отложенную точку, когда пауза дозрела до конца фразы.

    Живёт в потоке вставки: таймер гоняется, пока точка не решится. Если
    пользователь успел сам что-то напечатать — в чужое место не лезем.
    """
    global _PENDING_DOT
    p = _PENDING_DOT
    if not p:
        return
    if _user_typed:
        print("[dbg] точка не дописана — юзер сам печатал", flush=True)
        _PENDING_DOT = None
        return
    decision = _dot_decision(p["meta"], time.monotonic())
    if decision == "wait":
        return
    _PENDING_DOT = None
    if decision == "add":
        try:
            paste_text(".", join=True)
            print("[dbg] точка дописана — пауза концевая", flush=True)
        except Exception:
            print(">> не дописалась точка:", flush=True)
            traceback.print_exc()

def record(sid: int, duration: float | None = None, on_segment=None) -> np.ndarray | None:
    """Записывает звук, пока не отпустят хоткей (или duration секунд).

    on_segment=None — копит всё и возвращает аудио (старое поведение).
    on_segment=fn   — стриминг: режет речь на куски и шлёт их в fn прямо во
                      время записи, возвращается None.
    sid             — номер сессии: при старте новой сессии старая запись
                      корректно завершается, а её хвост успевает уйти в очередь.
    """
    _producer_lock.acquire()
    try:
        print(">> запись... говори", flush=True)
        beep(880, 80)
        blocks: list[np.ndarray] = []
        pending: list[np.ndarray] = []
        pending_sec = 0.0
        speech_sec = 0.0     # сколько в куске громкой речи (не тишины)
        heard_speech = False
        pending_meta = None  # метка куска: сюда запишем, когда речь возобновится
        block_n = int(SAMPLE_RATE * BLOCK_SEC)

        def cut() -> None:
            """Отдаёт кусок и запоминает, на какой паузе он возник."""
            nonlocal pending, pending_sec, speech_sec, heard_speech, pending_meta
            meta = {"last_loud": last_loud, "resumed": None}
            pending_meta = meta
            _emit_segment(pending, on_segment, meta)
            pending, pending_sec, speech_sec = [], 0.0, 0.0
            heard_speech = False
        with sd.InputStream(device=INPUT_DEVICE, samplerate=SAMPLE_RATE,
                             channels=CHANNELS, dtype="int16",
                             blocksize=block_n) as stream:
            t0 = time.monotonic()
            last_loud = t0
            while _recording.is_set() and _session == sid:
                data, overflowed = stream.read(block_n)
                if overflowed:
                    # значит, CPU был занят так, что не успели прочитать звук
                    print(">> переполнение буфера микрофона — потерялся кусок звука",
                          flush=True)
                data = data.copy()
                if on_segment is None:
                    blocks.append(data)
                else:
                    pending.append(data)
                    pending_sec += BLOCK_SEC
                if int(np.abs(data).max()) > SILENCE_THRESHOLD:
                    # речь пошла после паузы — фиксируем в метке куска
                    if not heard_speech and pending_meta is not None:
                        pending_meta["resumed"] = time.monotonic()
                        pending_meta = None
                    last_loud = time.monotonic()
                    heard_speech = True
                    speech_sec += BLOCK_SEC

                now = time.monotonic()
                if on_segment is not None:
                    # тишину перед новой речью не копим, иначе кусок "длиннее
                    # LIVE_MAX" наберётся на одном молчании
                    if not heard_speech and pending_sec >= SILENCE_KEEP_SEC:
                        pending = pending[-2:]
                        pending_sec = BLOCK_SEC * len(pending)
                    gap = now - last_loud
                    # щелчок в тишине: громких блоков почти нет — речи в куске
                    # не было, выбрасываем, чтобы не гнать мусор в модель
                    if (heard_speech and gap >= SILENCE_KEEP_SEC
                            and speech_sec < MIN_DURATION_SEC):
                        pending, pending_sec = [], 0.0
                        heard_speech, speech_sec = False, 0.0
                    # режем, только если это НАСТОЯЩАЯ речь (не один щелчок)
                    # и перед границей есть тишина:
                    # 1) обычная пауза >= LIVE_GAP_SEC;
                    # 2) после лимита хватает и короткой паузы — иначе резали бы
                    #    слово пополам ровно на LIVE_MAX_SEC;
                    # 3) совсем сплошная речь — рубим по дедлайну (по слову,
                    #    но другого выхода нет: паузы не было 10 секунд).
                    if heard_speech and speech_sec >= LIVE_MIN_SPEECH_SEC and (
                        gap >= LIVE_GAP_SEC
                        or (pending_sec >= LIVE_MAX_SEC and gap >= LIVE_SHORT_GAP_SEC)
                    ):
                        cut()
                    elif heard_speech and pending_sec >= LIVE_MAX_SEC + LIVE_OVER_SEC:
                        # Предохранитель сработал НЕЗАВИСИМО от порога речи.
                        # Раньше он был привязан к тому же порогу — и пара
                        # шумовых вспышек тянула кусок до 19 секунд тишины,
                        # а модель потрясала над пустотой почти 3 секунды.
                        if speech_sec >= MIN_DURATION_SEC:
                            cut()
                        else:
                            pending, pending_sec = [], 0.0
                            heard_speech, speech_sec = False, 0.0

                if now - last_loud > SILENCE_TIMEOUT_SEC:
                    print(f">> тишина {SILENCE_TIMEOUT_SEC:g} с — автоостановка", flush=True)
                    break
                if duration is not None and now - t0 >= duration:
                    break
                if now - t0 > MAX_DURATION_SEC:
                    print(">> достигнут лимит записи", flush=True)
                    break
        # запись кончилась сама (тишина или предел длины) — флаг нужно снять,
        # иначе следующее нажатие хоткея попытается "остановить" уже
        # остановленное. Если уже стартовала новая сессия — не трогаем её флаг.
        if _session == sid:
            _recording.clear()
        beep(660, 80)

        if on_segment is not None:
            # хвост: всё, что не успело уйти куском. Здесь критерий мягче —
            # короткое «Да» должно доехать, даже если это последнее слово.
            if heard_speech and speech_sec >= MIN_DURATION_SEC:
                # запись кончилась — это настоящий конец фразы, поэтому
                # можно дописать точку, если движок её не поставил
                _emit_segment(pending, on_segment,
                              {"last_loud": last_loud, "resumed": None,
                               "final": True})
            return None

        if not blocks:
            return None
        audio = _trim_audio(np.concatenate(blocks).reshape(-1))
        if audio is None or len(audio) / SAMPLE_RATE < MIN_DURATION_SEC:
            return None
        return audio
    except Exception as e:
        _recording.clear()
        print(">> ошибка записи:", e, flush=True)
        return None
    finally:
        _producer_lock.release()

def save_wav(path: str, audio: np.ndarray) -> None:
    with wave.open(path, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(audio.tobytes())

# ---------- Транскрипция ----------
def split_on_silence(audio: np.ndarray, max_sec: float = 20.0,
                     min_silence_sec: float = 0.5) -> list[np.ndarray]:
    max_len = int(max_sec * SAMPLE_RATE)
    if len(audio) <= max_len:
        return [audio]
    silence = np.abs(audio) < SILENCE_THRESHOLD
    chunks: list[np.ndarray] = []
    start = 0
    while len(audio) - start > max_len:
        target = start + max_len
        window = int(min_silence_sec * SAMPLE_RATE)
        lo, hi = max(start, target - window), min(len(audio), target + window)
        region_silence = silence[lo:hi]
        if region_silence.any():
            idx = np.flatnonzero(region_silence)
            cut = lo + idx[np.argmin(np.abs(idx + lo - target))]
        else:
            cut = target
        chunks.append(audio[start:cut])
        start = cut
    chunks.append(audio[start:])
    return chunks

def transcribe_whisper(model, audio: np.ndarray, lang: str | None) -> str:
    # массив отдаём напрямую: без temp-файла и без ffmpeg
    samples = audio.astype(np.float32) / 32768.0
    segments, info = model.transcribe(
        samples,
        language=None if lang in (None, "", "auto") else lang,
        beam_size=5,
        without_timestamps=True,      # таймстемпы не нужны — быстрее декод
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=300))
    text = "".join(seg.text for seg in segments).strip()
    if lang in (None, "", "auto"):
        print(f">> язык: {info.language} ({info.language_probability:.0%})", flush=True)
    return text

def _gigaam_one(model, audio: np.ndarray) -> str:
    """Одна расшифровка GigaAM напрямую из тензора.

    Стандартный model.transcribe(path) на каждый кусок порождает temp-файл и
    запускает ffmpeg (см. gigaam.preprocess.load_audio) — это лишние ~0.5 с на
    кусок. Наш путь делает ровно то же самое, но минуя файл и subprocess.
    """
    import torch
    try:
        wav = torch.from_numpy(np.ascontiguousarray(audio, dtype=np.float32) / 32768.0)
        wav = wav.to(model._device).to(model._dtype).unsqueeze(0)
        length = torch.full([1], wav.shape[-1], device=model._device)
        with torch.inference_mode():
            encoded, encoded_len = model.forward(wav, length)
            text, _ = model._decode(encoded, encoded_len, length, False)[0]
        return str(text).strip()
    except Exception as e:
        # запасной путь — как раньше, через файл
        print(f"[dbg] быстрый путь не сработал ({e}), пишу wav", flush=True)
        import tempfile, os
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            save_wav(path, audio)
            return str(model.transcribe(path)).strip()
        finally:
            try: os.remove(path)
            except OSError: pass

def transcribe_gigaam(model, audio: np.ndarray, lang: str | None) -> str:
    return " ".join(t for t in (_gigaam_one(model, c) for c in split_on_silence(audio)) if t)

# ---------- Хоткей ----------
def _maybe_drop_space(key, combo_key) -> None:
    """Пользователь сам что-то понажимал спустя 0.5 с после вставки —
    автоматический пробел и заглавная буква перед следующим куском ему уже
    не нужны.

    Клавиша самого хоткея сюда не попадает: нажал-стоп / нажал-старт —
    значит, продолжаем думать одной фразой и пишем через пробел и строчную.
    """
    global _need_space, _need_capital, _user_typed
    if _pasting:
        return
    if time.monotonic() - _paste_done_at <= 0.5 or key == combo_key:
        return
    _need_capital = True      # человек сам вмешался — не гадаем про букву
    _user_typed = True        # и не дописываем ему точку в чужое место
    if _need_space:
        _need_space = False
        print("[dbg] юзер нажал клавишу — пробел не нужен", flush=True)

def parse_combo(hotkey: str) -> dict:
    tokens = [t.strip().lower() for t in hotkey.split("+") if t.strip()]
    aliases = {"control": "ctrl", "ctl": "ctrl", "rshift": "shift_r",
               "lshift": "shift_l", "rctrl": "ctrl_r", "lctrl": "ctrl_l"}
    tokens = [aliases.get(t, t) for t in tokens]
    single_keys = {"shift_l": keyboard.Key.shift_l, "shift_r": keyboard.Key.shift_r,
                   "ctrl_l": keyboard.Key.ctrl_l, "ctrl_r": keyboard.Key.ctrl_r,
                   "alt_l": keyboard.Key.alt_l, "alt_r": keyboard.Key.alt_r,
                   "space": keyboard.Key.space}
    if len(tokens) == 1 and tokens[0] in ("shift", "ctrl", "alt"):
        return {"mods": {}, "key": single_keys[tokens[0] + "_r"]}
    mods, main = {}, None
    for t in tokens:
        if t in ("ctrl", "alt", "shift"): mods[t] = True
        else: main = t
    if main is None:
        raise ValueError(f"нет основной клавиши: {hotkey}")
    key = single_keys.get(main)
    if key is None:
        if main.startswith("f") and main[1:].isdigit():
            key = getattr(keyboard.Key, main)
        elif len(main) == 1:
            key = main
        else:
            raise ValueError(f"неизвестная клавиша: {main}")
    return {"mods": mods, "key": key}

def _enter_stops(key) -> bool:
    """Правда ли, что это нажатие Enter во время записи — сигнал остановки.

    Enter работает как второй стоп (второй правый Ctrl): гасит запись со
    всеми вытекающими — сигнал и дописывание хвоста идут как обычно.
    Клавиша не перехватывается: пойманное нажатие приложение получает само.
    """
    return key == keyboard.Key.enter and _recording.is_set()

def run_hotkey_loop(hotkey: str, on_start, on_stop, mode: str = "toggle"):
    combo = parse_combo(hotkey)
    mods = {"ctrl": False, "alt": False, "shift": False}
    main_down = False
    mod_keys = {"ctrl": (keyboard.Key.ctrl_l, keyboard.Key.ctrl_r),
                "alt": (keyboard.Key.alt_l, keyboard.Key.alt_r),
                "shift": (keyboard.Key.shift_l, keyboard.Key.shift_r)}

    def mods_ok():
        return all(mods[m] == need for m, need in combo["mods"].items())

    def on_press(key):
        nonlocal main_down
        try:
            _maybe_drop_space(key, combo["key"])

            # Enter во время записи — второй стоп (сама клавиша при этом
            # уходит в окно как обычно). Если Enter же и есть хоткей —
            # остановит его toggle-логика ниже, здесь не мешаем.
            if key != combo["key"] and _enter_stops(key):
                on_stop()
                print(">> Enter: запись остановлена", flush=True)

            for m, ks in mod_keys.items():
                if key in ks: mods[m] = True
            if key == combo["key"] and not main_down and mods_ok():
                main_down = True
                if mode == "toggle":
                    if _recording.is_set(): on_stop()
                    else: on_start()
                else: on_start()
        except Exception as e:
            print("hotkey press error:", e, flush=True)

    def on_release(key):
        nonlocal main_down
        try:
            for m, ks in mod_keys.items():
                if key in ks: mods[m] = False
            if key == combo["key"] and main_down:
                main_down = False
                if mode != "toggle": on_stop()
        except Exception as e:
            print("hotkey release error:", e, flush=True)

    with keyboard.Listener(on_press=on_press, on_release=on_release) as listener:
        print(f">> хоткей: {hotkey}", flush=True)
        # окна у демона нет — поэтому сигналом сообщаем, что хоткей реально
        # повешен. До этого сигнала нажатия правого Ctrl никто не ловит.
        beep(880, 120)
        time.sleep(0.09)
        beep(1320, 200)
        listener.join()

# ---------- Main ----------
def main() -> int:
    global PASTE_MODE, _session, LIVE_GAP_SEC, LIVE_MAX_SEC, SENTENCE_GAP_SEC, PASTE_PAUSE, SILENCE_TIMEOUT_SEC
    setup_log()          # консоль могут закрыть — оставляем копию в файле

    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="small", help="Whisper-модель: tiny/base/small/medium")
    ap.add_argument("--engine", default="gigaam", choices=["whisper", "gigaam"],
                    help="движок распознавания (по умолчанию gigaam)")
    ap.add_argument("--lang", default="ru", help="язык: ru, en, auto (по умолчанию ru)")
    ap.add_argument("--hotkey", default=HOTKEY)
    ap.add_argument("--mode", default="toggle", choices=["toggle", "push"],
                    help="toggle: нажал-старт/нажал-стоп; push: зажал-говоришь")
    ap.add_argument("--paste", default="unicode", choices=["unicode", "ctrlv", "shiftins"],
                    help="способ вставки: unicode (посимвольно, без Ctrl), ctrlv, shiftins")
    ap.add_argument("--no-live", action="store_true",
                    help="без стриминга: распознаём всё после стопа (как раньше)")
    ap.add_argument("--live-fast", action="store_true",
                    help="режим реального времени: режем чаще (пауза 0.35 с, "
                         "после 3 с ловим короткую паузу) — текст появляется "
                         "быстрее, куски короче")
    ap.add_argument("--live-gap", type=float, default=None,
                    help="пауза в речи, по которой режем кусок, сек "
                         "(по умолчанию 0.5, с --live-fast 0.35)")
    ap.add_argument("--live-max", type=float, default=None,
                    help="с этого момента режем по ближайшей паузе, сек "
                         "(по умолчанию 8, с --live-fast 3)")
    ap.add_argument("--silence-timeout", type=float, default=SILENCE_TIMEOUT_SEC,
                    help="тишина, после которой запись закрывается сама, сек "
                         f"(по умолчанию {SILENCE_TIMEOUT_SEC})")
    ap.add_argument("--sentence-gap", type=float, default=SENTENCE_GAP_SEC,
                    help="пауза, после которой точка считается концом "
                         f"предложения, сек (по умолчанию {SENTENCE_GAP_SEC}; "
                         "меньше — точек будет больше, больше — меньше)")
    ap.add_argument("--priority", default="high",
                    choices=["normal", "above", "high"],
                    help="приоритет процесса: high — распознавание не ждёт "
                         "своей очереди, когда CPU занят фоном "
                         "(по умолчанию high)")
    ap.add_argument("--paste-pause", type=float, default=PASTE_PAUSE,
                    help="пауза между партиями вставки, сек "
                         f"(по умолчанию {PASTE_PAUSE}; подними, если какое-то "
                         "окно теряет символы)")
    ap.add_argument("--threads", type=int, default=8,
                    help="потоки распознавания (по умолчанию 8; пробовал 16 — "
                         "на этом CPU выигрыш нестабилен из-за троттлинга)")
    ap.add_argument("--style", action="store_true",
                    help="переписать распознанный текст манерой Жириновского "
                         "(../zhirinovsky/style.py) перед вставкой")
    ap.add_argument("--voice", action="store_true",
                    help="озвучить результат голосом Жириновского "
                         "(../zhirinovsky/tts_client.py, нужен сервер)")
    ap.add_argument("--tts-url", default=None,
                    help="адрес TTS-сервера (по умолчанию из ZH_TTS_URL или 127.0.0.1:8765)")
    ap.add_argument("--style-model", default=None,
                    help="модель LLM для рерайта (по умолчанию deepseek-flash на OpenRouter)")
    ap.add_argument("--test", action="store_true", help="записать один раз, расшифровать и вывести")
    ap.add_argument("--file", help="расшифровать готовый файл (wav) выбранным движком")
    ap.add_argument("--list-devices", action="store_true")
    args = ap.parse_args()
    PASTE_MODE = args.paste
    if args.live_fast:
        LIVE_GAP_SEC = 0.35     # режем на первой же заметной паузе
        LIVE_MAX_SEC = 3.0      # и через 3 с сплошной речи ищем короткую паузу
    if args.live_gap is not None:
        LIVE_GAP_SEC = max(0.1, args.live_gap)
    if args.live_max is not None:
        LIVE_MAX_SEC = max(LIVE_MIN_SEC, args.live_max)
    SENTENCE_GAP_SEC = max(0.1, args.sentence_gap)
    PASTE_PAUSE = max(0.0, args.paste_pause)
    SILENCE_TIMEOUT_SEC = max(1.0, args.silence_timeout)

    if args.list_devices:
        for i, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] > 0:
                print(i, d["name"], d["max_input_channels"])
        return 0

    if not args.file and not _acquire_singleton():
        print(">> диктант уже запущен — эту копию закрываем", flush=True)
        return 1

    if not args.file:
        _raise_priority(args.priority)

    # сигнал «загружаюсь»: окна нет, так что до двух коротких тонов в конце
    # загрузки нажатия работать не будут
    if not args.file and not args.test:
        beep(440, 150)

    # загрузка движка
    threads = max(0, args.threads)
    if args.engine == "whisper":
        print(f">> загрузка Whisper '{args.model}'...", flush=True)
        from faster_whisper import WhisperModel
        kw = {"cpu_threads": threads} if threads else {}
        engine_model = WhisperModel(args.model, device="cpu", compute_type="int8", **kw)
        do_transcribe = lambda audio, lang: transcribe_whisper(engine_model, audio, lang)
    else:
        name = args.model if args.model.startswith("v3") else "v3_e2e_rnnt"
        print(f">> загрузка GigaAM '{name}'...", flush=True)
        if threads:
            import torch
            torch.set_num_threads(threads)
        import gigaam
        engine_model = gigaam.load_model(name)
        do_transcribe = lambda audio, lang: transcribe_gigaam(engine_model, audio, lang)
    print(f">> движок готов (потоки: {threads or 'по умолчанию'})", flush=True)

    if args.file:
        import soundfile as sf
        audio, sr = sf.read(args.file, dtype="int16")
        if sr != SAMPLE_RATE:
            import subprocess, tempfile, os
            fd, out = tempfile.mkstemp(suffix=".wav"); os.close(fd)
            subprocess.run(["ffmpeg", "-y", "-i", args.file, "-ar", str(SAMPLE_RATE),
                            "-ac", "1", out], capture_output=True)
            audio, _ = sf.read(out, dtype="int16")
            os.remove(out)
        print(">> РЕЗУЛЬТАТ:", do_transcribe(audio, args.lang), flush=True)
        return 0

    if args.test:
        print(">> тест начнётся через 10 секунд — говори 5 секунд", flush=True)
        for i in range(10, 0, -1):
            print(f"   {i}...", flush=True); time.sleep(1)
        _recording.set()
        audio = record(_session, duration=5)
        _recording.clear()
        if audio is None:
            print(">> тишина", flush=True); return 1
        save_wav("test_sample.wav", audio)
        print(">> сохранено test_sample.wav", flush=True)
        print(">> РЕЗУЛЬТАТ:", do_transcribe(audio, args.lang), flush=True)
        return 0

    # прогрев: первый проход по графу дорогой, лучше сделать его заранее
    t0 = time.monotonic()
    try:
        do_transcribe(np.zeros(SAMPLE_RATE, dtype=np.int16), args.lang)
        print(f">> прогрев: {time.monotonic() - t0:.1f} c", flush=True)
    except Exception as e:
        print(">> прогрев не удался:", e, flush=True)

    # демон
    live = not args.no_live
    print(f">> диктант запущен (режим: {args.mode}"
          f"{', стриминг' if live else ', без стриминга'}). Выход: Ctrl+C", flush=True)

    # ---------- стиль и голос ----------
    zh_root = pathlib.Path(__file__).resolve().parent.parent / "zhirinovsky"
    style_rewrite = None
    tts_speak = None

    if args.style or args.voice:
        if str(zh_root) not in sys.path:
            sys.path.insert(0, str(zh_root))
        print(f">> модули: {zh_root}", flush=True)

    if args.style:
        from style import rewrite as style_rewrite
        print(">> стиль Жириновского: включён (рерайт перед вставкой)", flush=True)

    if args.voice:
        import tts_client
        if args.tts_url:
            tts_client.URL = args.tts_url
        tts_speak = tts_client.speak
        print(f">> голос Жириновского: сервер {tts_client.URL}", flush=True)
        if tts_client.health(tts_client.URL) is None:
            print(">> !! TTS-сервер не отвечает — озвучку пропустим", flush=True)

    def route(text: str) -> None:
        """Куда идёт готовый текст: через рерайт (если он включён) — и лишь потом
        в вставку и озвучку. Без --style — сразу в обе."""
        if args.style:
            _STYLE_QUEUE.put(text)
        else:
            _PASTE_QUEUE.put(text)
            if args.voice:
                _TTS_QUEUE.put(text)

    def styler():
        """Переписывает текст манерой Жириновского.

        Отдельный поток: запрос к LLM занимает секунды, а распознавание
        следующего куска не должно на этом стоять.
        """
        n = 0
        while True:
            text = _STYLE_QUEUE.get()
            if text is None:
                continue
            n += 1
            out = text
            try:
                t0 = time.monotonic()
                kw = {"model": args.style_model} if args.style_model else {}
                out = style_rewrite(text, **kw) or text
                print(f">> стиль #{n}: {time.monotonic() - t0:.1f} c -> {out[:90]!r}",
                      flush=True)
            except Exception:
                print(f">> ошибка рерайта #{n}:", flush=True)
                traceback.print_exc()
                out = text
            _PASTE_QUEUE.put(out)
            if args.voice:
                _TTS_QUEUE.put(out)

    def speaker():
        """Озвучка готового текста.

        Ждём, пока диктаешь: если он заговорит во время записи, микрофон
        подхватит его голос и распознавание начнёт слушать синтез.
        """
        n = 0
        while True:
            text = _TTS_QUEUE.get()
            if text is None:
                continue
            n += 1
            try:
                while _recording.is_set():
                    time.sleep(0.2)
                # Синтез медленный, и пока он шёл, в очереди могло накопиться.
                # После паузы берём самое свежее, остальное отбрасываем:
                # в диктанте полезнее услышать последнее, чем отставать.
                skipped = 0
                while not _TTS_QUEUE.empty():
                    cand = _TTS_QUEUE.get_nowait()
                    if cand is None:
                        break
                    text = cand
                    skipped += 1
                if skipped:
                    print(f">> голос: пропущено устаревших {skipped}", flush=True)
                t0 = time.monotonic()
                ok = tts_speak(text)
                print(f">> голос #{n}: {'услышал?' if ok else 'не сыграло'} "
                      f"за {time.monotonic() - t0:.1f} c", flush=True)
            except Exception:
                print(f">> ошибка озвучки #{n}:", flush=True)
                traceback.print_exc()

    def paster():
        """Вставка и отложенная точка живут в своём потоке.

        Текст вставляем сразу, не дожидаясь решения о точке — она дописывается
        следом, когда пауза дозреет (таймер 0.25 с) либо когда придёт
        следующий кусок. Поэтому текст появляется раньше, а точка догоняет.
        """
        global _PENDING_DOT
        while True:
            try:
                text = _PASTE_QUEUE.get(timeout=0.25)
            except queue.Empty:
                _flush_dot()
                continue
            if text is None:
                _flush_dot()
                continue
            # метка идёт в очередь раньше текста — пара не разъезжается
            meta = _META_QUEUE.get() if not _META_QUEUE.empty() else None
            _flush_dot()                 # точка прошлой фразы — до новой
            try:
                paste_text(text)
            except Exception:
                print(">> ошибка вставки:", flush=True)
                traceback.print_exc()
                continue
            if meta and meta.get("pending_dot"):
                _PENDING_DOT = {"meta": meta, "text": text}

    def recognizer():
        """Единственный поток распознавания: куски идут строго по порядку.

        Всё внутри try: упасть здесь — значит навсегда потерять диктовку, и
        консоль при этом останется живой, так что ошибка была бы незаметна.
        """
        n = 0
        while True:
            item = _QUEUE.get()
            if item is None:
                continue
            seg, meta = item
            n += 1
            try:
                t0 = time.monotonic()
                text = do_transcribe(seg, args.lang)
                dt = time.monotonic() - t0
                # Точку решаем по возможности сразу; если пауза ещё не ясна —
                # текст уходит сразу, а точка допишется позже (_defer_dot).
                defer = _defer_dot(text, meta)
                if not defer:
                    text = _fix_terminal_punct(text, meta)
                mark = " +точка позже" if defer else ""
                print(f">> кусок #{n}: {len(seg) / SAMPLE_RATE:.1f} c речи -> {dt:.1f} c, "
                      f"{text[:90]!r}{mark}", flush=True)
                if text:
                    m = dict(meta) if meta else {}
                    m["pending_dot"] = defer
                    _META_QUEUE.put(m)
                    route(text)
            except Exception:
                print(f">> ошибка на куске #{n}:", flush=True)
                traceback.print_exc()

    threading.Thread(target=paster, daemon=True).start()
    threading.Thread(target=recognizer, daemon=True).start()
    if args.style:
        threading.Thread(target=styler, daemon=True).start()
    if args.voice:
        threading.Thread(target=speaker, daemon=True).start()

    def start():
        global _session
        if _recording.is_set():
            return
        _session += 1
        _recording.set()
        threading.Thread(target=_worker, args=(_session,), daemon=True).start()

    def stop():
        _recording.clear()
        if not _QUEUE.empty() or not _PASTE_QUEUE.empty():
            print(">> запись окончена, дописываю остаток...", flush=True)

    def _worker(sid):
        print("[dbg] worker: start", flush=True)
        sent = [0]

        def on_segment(seg, meta):
            sent[0] += 1
            _QUEUE.put((seg, meta))

        audio = record(sid, on_segment=on_segment if live else None)
        if audio is not None:
            _QUEUE.put((audio, None))   # режим --no-live: кусок один, целиком
        elif live and sent[0] == 0:
            print(">> речь не распознана", flush=True)
        elif not live:
            print(">> тишина/коротко", flush=True)

    # Петля вместо одного вызова: если слушатель хоткея умрёт (или зависнет
    # без исключения), демон не должен закрываться вместе с консолью —
    # перезапускаем и продолжаем. Ctrl+C — это по-прежнему выход.
    try:
        while True:
            try:
                run_hotkey_loop(args.hotkey, start, stop, mode=args.mode)
            except KeyboardInterrupt:
                raise
            except Exception:
                print(">> петля хоткея упала, перезапуск через 2 с:", flush=True)
                traceback.print_exc()
                _recording.clear()
                time.sleep(2)
                continue
            print(">> слушатель хоткея остановился — перезапускаю", flush=True)
            _recording.clear()
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n>> выходим", flush=True)
    return 0

if __name__ == "__main__":
    sys.exit(main())