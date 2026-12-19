"""
Голосовой диктант: офлайн, горячая клавиша (правый Ctrl), вставка текста в любое окно.

Движки:
  --engine gigaam  (по умолчанию, GigaAM v4_rnnt, Сбер, пунктуация + нормализация)
  --engine whisper (запасной, faster-whisper small)

Стриминг (--live, по желанию):
  пока говоришь, речь режется на куски по паузам (пауза >= --live-gap сек).
  Каждый кусок сразу уходит в фоновое распознавание и вставляется в окно, не
  дожидаясь конца записи: текст появляется по ходу речи, распознавание идёт в
  пересчёт с записью.
  Граница куска никогда не ставится посреди слова: разрез происходит только
  внутри паузы. Если же речь идёт без пауз уже --live-max сек, начинаем
  ловить короткую паузу (0.3 с), а совсем без паузы режем лишь на дедлайне
  --live-max + 2 сек — такое случается только на сплошной речи без вздоха.
  По умолчанию стриминга нет: текст вставляется целиком после остановки
  записи.

Пунктуация между кусками:
  точка на границе куска откладывается и решается по НАЧАЛУ следующего
  куска: если тот начинается с продолжения фразы («Наверное», «часов»,
  цифра, «какой-то»), точка превращается в запятую — «Потратил, наверное,
  часов пять», а не «Потратил. Наверное, часов пять».

Пробел между сессиями:
  остановил запись и снова включил — новый текст вставляется через пробел.
  Если ты сам что-то понажимал после вставки — пробел не добавляем.

Хоткей: правый Ctrl (нажал — старт, нажал — стоп). Автостоп через 30 с тишины
(значение --silence-timeout), плюс жёсткий предел длины сессии 300 с.
Вставка: посимвольно через Windows SendInput (UNICODE), без Ctrl+V.

Enter запись не останавливает — клавиша работает в приложении как обычно.
Остановить запись можно только правым Ctrl, автостопом или крестиком на плашке.

Использование:
  python dictate.py                      # демон с GigaAM, текст после остановки
  python dictate.py --engine whisper     # демон с Whisper
  python dictate.py --live               # стриминг: текст по ходу речи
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
import json
import math
import os
import pathlib
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import wave
import winsound
import urllib.request
from collections import deque
from ctypes import wintypes

import numpy as np
import pyperclip
import sounddevice as sd
from pynput import keyboard

# ------------------------- настройки -------------------------
SAMPLE_RATE = 16000
CHANNELS = 1
INPUT_DEVICE = None         # None — системное устройство ввода по умолчанию
INPUT_GAIN = 2.0            # усиление микрофона (тихие записи слышнее модели)
HOTKEY = "ctrl_r"
SOUND_ENABLED = True
MAX_DURATION_SEC = 300
SILENCE_TIMEOUT_SEC = 30    # автостоп: сколько тишины ждём, прежде чем закрыть
SILENCE_THRESHOLD = 120     # ниже — чувствительнее к тихому микрофону
SPEECH_RMS_MIN = 12.0       # минимальный средний уровень блока, чтобы счесть его речью
NOISE_RMS_FACTOR = 2.0      # во сколько раз речь должна быть громче фона
# обрезка тишины по краям: отдельный, гораздо более низкий порог — иначе
# последнее слово, сказанное тише остальных, отрезалось вместе с тишиной
TRIM_THRESHOLD = 12
TRIM_PAD_HEAD_SEC = 0.25
TRIM_PAD_TAIL_SEC = 0.45

# GigaAM VAD: отдельная крошечная модель (vad.ckpt, ~5.4 МБ). Загружается в
# фоне при старте и используется, чтобы: подтверждать автостоп по тишине
# (шум/вентилятор не считаются речью) и точно резать длинные записи по речи.
# Если модель не загрузилась, всё работает по прежнему порогу громкости.
VAD_MODEL = None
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
PENDING_MAX_SEC = 90.0     # страховка: отложенный знак не живёт дольше этого
TEXT_TAIL_SEC = 10.0       # после стопа: сколько ждать кусок, который уже в пути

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

# слова, с которых НОВОЕ предложение после паузы почти не начинается. Если
# следующий кусок начинается с такого — предыдущая точка превращается в
# запятую: «Потратил. Наверное, часов пять» -> «Потратил, наверное, часов пять».
# Сюда сознательно НЕ входят предлоги и вопросительные слова: «Всё готово.
# В магазин сходи» или «... Что дальше?» — законченные предложения, точка
# там правильная.
_CONT_START = {
    # вводные наречия
    "наверное", "наверняка", "возможно", "пожалуй", "честно", "правда",
    "кстати", "вообще-то", "собственно", "конечно", "типа", "скажем",
    "словом", "разумеется", "действительно", "именно", "просто",
    "естественно", "похоже", "по-моему", "по-твоему", "общем", "итоге",
    "видимо", "очевидно", "впрочем", "например", "наоборот", "допустим",
    # оценка количества
    "примерно", "около", "где-то", "почти", "ровно", "всего", "порядка",
    "минимум", "максимум", "суммарно", "ориентировочно", "чуть", "едва",
    "столько", "хватит", "нужно", "надо", "можно",
    # меры количества: «часов пять», «минут двадцать», «5 рублей»
    "часов", "часа", "час", "часы", "минут", "минуты", "минуту",
    "секунд", "секунды", "секунду", "дней", "дня", "года", "год", "лет",
    "месяцев", "месяца", "рублей", "рубля", "долларов", "евро", "метров",
    "метр", "километров", "килограммов", "граммов", "грамм", "штук",
    "раз", "раза", "процентов", "процента", "человек", "человека",
    "литров", "баллов", "страниц", "слов", "строк", "номеров", "пунктов",
    "шагов", "заходов", "пакетов", "комплектов",
    # частики и слова, которыми предложение не начинается
    "бы", "уж", "же", "ведь", "то", "таки", "уже", "ещё", "еще", "вот",
    "потом", "потому", "поэтому", "иначе", "зато", "хотя", "причём",
    "причем", "кроме", "плюс", "минус",
}

# глобальное состояние
_recording = threading.Event()
_session = 0                        # номер сессии записи (гонка старт/старт)
_producer_lock = threading.Lock()   # новая запись ждёт, пока старая допишет хвост
_QUEUE: "queue.Queue" = queue.Queue()        # куски аудио -> распознавание
_PASTE_QUEUE: "queue.Queue" = queue.Queue()  # готовый текст -> вставка
_META_QUEUE: "queue.Queue" = queue.Queue()   # метки кусков, парные тексту
_PENDING_DOT = None       # отложенный знак: ждём продолжения фразы или паузы
_JOIN_NEXT = False        # следующий кусок — продолжение: вставим «, » вместо пробела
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

# Эхо собственной вставки. SendInput(UNICODE) — это НАСТОЯЩИЕ события
# клавиатуры: pynput их видит и шлёт в on_press. Обычно они приходят
# мгновенно и их гасит пауз-защита (0.5 с после вставки), но под нагрузкой
# GigaAM поток слушателя задерживается на секунду-полторы — и «позднее эхо»
# уже неотличимо от рук пользователя: срабатывало «юзер нажал клавишу —
# пробел не нужен», пробел сбрасывался и следующий кусок клеился к
# предыдущему («кажется.Даже»). Решение: помечаем каждый вставленный символ
# и в слушателе узнаём его — какой бы поздним ни пришло событие.
_ECHO: "deque" = deque()   # пары (символ, время): вставили, но ещё не поймали
_ECHO_TTL = 10.0           # непойманное эхо через столько секунд считаем чужим
_ECHO_MAX = 2000           # страховка от роста, если события так и не пришли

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
    failed = 0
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
                failed += n - sent
                print(f"[dbg] SendInput: дошло {sent} из {n}", flush=True)
            n = 0
            if PASTE_PAUSE > 0:
                time.sleep(PASTE_PAUSE)
    if n:
        sent = ctypes.windll.user32.SendInput(n, buf, ctypes.sizeof(INPUT))
        if sent != n:
            failed += n - sent
            print(f"[dbg] SendInput: дошло {sent} из {n}", flush=True)
    if failed:
        print(f">> вставка не дошла в активное окно ({failed} симв.): "
              "окно может быть запущено от администратора — запустите диктант "
              "с теми же правами или используйте --paste ctrlv", flush=True)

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
    global _need_space, _pasting, _paste_done_at, _need_capital, _user_typed, \
        _JOIN_NEXT

    if not text:
        return

    if _JOIN_NEXT and not join:
        # предыдущая фраза ждала продолжения и оно пришло: склеиваем
        # запятой без пробела — «Потратил» + «Наверное, часов пять» ->
        # «Потратил, наверное, часов пять». Заглавную убираем сами: точка
        # между кусками не стояла, значит и буква не новая.
        _JOIN_NEXT = False
        _need_space = False
        text = ", " + text
        if not _need_capital:
            for i, ch in enumerate(text):
                if ch.isalpha():
                    if ch.isupper():
                        text = text[:i] + ch.lower() + text[i + 1:]
                    break
        print("[dbg] склеено запятой — фраза продолжается", flush=True)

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
            _echo_mark(text)   # до отправки: события прилетят в поток слушателя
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

# ---------- эхо вставки ----------
def _echo_mark(text: str) -> None:
    """Запоминает символы, которые сейчас уйдут через SendInput.

    Вызывается ДО отправки: события клавиатуры приходят в поток слушателя
    уже через миллисекунды, а запись в очередь должна успеть раньше.
    """
    now = time.monotonic()
    for ch in text:
        _ECHO.append((ch, now))
    while len(_ECHO) > _ECHO_MAX:
        _ECHO.popleft()

def _echo_take(key) -> bool:
    """Правда ли событие клавиатуры — эхо нашей собственной вставки.

    Ищем символ в очереди эхо (порядок может сбиваться, поэтому не только
    голову). Протухшие записи выбрасываем — они останутся, если SendInput
    не дошёл (например, вложение в окно администратора), и без очистки
    молча поглощали бы похожие нажатия пользователя.
    """
    ch = getattr(key, "char", None)
    if ch is None:
        return False
    now = time.monotonic()
    while _ECHO and now - _ECHO[0][1] > _ECHO_TTL:
        _ECHO.popleft()
    for i, (c, _) in enumerate(_ECHO):
        if c == ch:
            del _ECHO[i]
            return True
    return False

# ---------- Beep ----------
# Раньше здесь был winsound.Beep: системный прямоугольный сигнал, резкий и
# громкий. Теперь сами синтезируем короткий мягкий тон — синус с плавным
# появлением и затуханием, тихой громкостью. WAV собирается в памяти и
# отдаётся PlaySound через SND_MEMORY: без временных файлов и без повторного
# открытия, из-за которого под нагрузкой сигнал иногда тянулся.
_TONE_CACHE: dict = {}
_TONE_RATE = 44100

def _synth(freq: int, ms: int, amp: float) -> bytes:
    """Сырые 16-битные сэмплы мягкого тона (freq=0 — тишина)."""
    import math
    n = max(1, int(_TONE_RATE * ms / 1000))
    fade_in = int(_TONE_RATE * 0.012)
    fade_out = max(1, int(_TONE_RATE * min(0.09, ms / 1000 * 0.4)))
    out = bytearray()
    for i in range(n):
        if not freq:
            out += b"\x00\x00"
            continue
        env = 1.0
        if i < fade_in:
            env = i / fade_in
        elif i > n - fade_out:
            env = max(0.0, (n - i) / fade_out) ** 1.5
        val = int(amp * 32767 * env * math.sin(2 * math.pi * freq * i / _TONE_RATE))
        out += int(val).to_bytes(2, "little", signed=True)
    return bytes(out)

def _wav_bytes(parts) -> bytes:
    """parts: [(частота, мс, громкость), …] — один цельный WAV в памяти."""
    import io
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(_TONE_RATE)
        wf.writeframes(b"".join(_synth(f, ms, a) for f, ms, a in parts))
    return buf.getvalue()

def _tone(freq: int, ms: int, amp: float = 0.10) -> bytes:
    key = (freq, ms, amp)
    if key not in _TONE_CACHE:
        try:
            _TONE_CACHE[key] = _wav_bytes([(freq, ms, amp)])
        except Exception:
            _TONE_CACHE[key] = None
    return _TONE_CACHE[key]

def _play(data) -> None:
    try:
        if data:
            winsound.PlaySound(data, winsound.SND_MEMORY | winsound.SND_ASYNC)
        else:
            sys.stdout.write('\a'); sys.stdout.flush()
    except Exception:
        sys.stdout.write('\a'); sys.stdout.flush()

def beep(freq: int, ms: int) -> None:
    global SOUND_ENABLED
    if not SOUND_ENABLED:
        return
    _play(_tone(freq, ms))

def ready_chime() -> None:
    """«Модель готова»: два мягких тона одним звуком.

    Раньше это были два отдельных PlaySound подряд: под нагрузкой второй
    перебивал первый, и сигнал звучал растянуто. Теперь один WAV.
    """
    global SOUND_ENABLED
    if not SOUND_ENABLED:
        return
    data = _wav_bytes([(880, 90, 0.055), (0, 70, 0.0), (1320, 150, 0.05)])
    _play(data)

# ---------- Куда вставлять ----------
# Запоминаем окно, активное в момент старта записи: пока идёт распознавание,
# можно кликнуть в другое место, а текст должен появиться там, куда диктовали.
_target_hwnd = 0

def _foreground_hwnd() -> int:
    try:
        return int(ctypes.windll.user32.GetForegroundWindow())
    except Exception:
        return 0

def _window_class(hwnd) -> str:
    try:
        buf = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetClassNameW(hwnd, buf, 256)
        return buf.value
    except Exception:
        return ""

_NON_INPUT_CLASSES = {
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
    "Windows.UI.Core.CoreWindow", "ApplicationManager_DesktopShellWindow",
    "SysListView32",
}

class _GUI_THREAD_INFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]

def _has_insert_target(hwnd: int) -> bool:
    """Есть ли в целевом окне куда вставлять текст (фокус на элементе ввода).

    Надёжно отличить «поле ввода» от обычной кнопки Windows не умеет, но
    очевидные случаи ловим: рабочий стол, панель задач, пустой фокус.
    В сомнительных случаях пробуем вставить как раньше — а текст всё равно
    сохраняется в last_dictation.txt, так что не потеряется.
    """
    try:
        user32 = ctypes.windll.user32
        if not hwnd or not user32.IsWindow(hwnd):
            return False
        if _window_class(hwnd) in _NON_INPUT_CLASSES:
            return False
        pid = wintypes.DWORD(0)
        tid = user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not tid:
            return False
        info = _GUI_THREAD_INFO()
        info.cbSize = ctypes.sizeof(_GUI_THREAD_INFO)
        if not user32.GetGUIThreadInfo(tid, ctypes.byref(info)):
            return True
        if not info.hwndFocus:
            return False
        if _window_class(info.hwndFocus) in _NON_INPUT_CLASSES:
            return False
        return True
    except Exception:
        return True

def _refocus(hwnd: int) -> None:
    if not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        if user32.GetForegroundWindow() != hwnd:
            user32.SetForegroundWindow(hwnd)
            print(">> фокус возвращён в окно, где началась диктовка", flush=True)
            time.sleep(0.05)
    except Exception:
        pass

_unsent_flag = False      # в этом сеансе текст некуда было вставить
_unsent_text = ""         # текст, который ещё не вставлен (ждам поле ввода)
_session_text = ""        # весь распознанный текст текущего сеанса (для копии)
_warn_token = 0           # чтобы ожидание курсора отменялось новой записью
LAST_TEXT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "last_dictation.txt")
MODEL_SETTING_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "model_setting.txt")
UPDATE_NOTICE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "update_available.txt")
UPDATE_STAMP_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".update-check"
)

def _write_last_text(text: str) -> None:
    """Копия последней расшифровки на диске — на случай, если вставка не удалась."""
    try:
        with open(LAST_TEXT_PATH, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError as e:
        print(f">> не удалось сохранить last_dictation.txt: {e}", flush=True)

def _read_model_setting():
    try:
        with open(MODEL_SETTING_PATH, "r", encoding="utf-8") as f:
            name = f.read(80).strip()
        if re.fullmatch(r"[A-Za-z0-9_]+", name or ""):
            return name
    except OSError:
        pass
    return None

def _check_gigaam_update(current_model: str, force: bool = False) -> None:
    """Фоновая проверка выхода новой версии GigaAM (не чаще раза в сутки).

    Смотрит каталог моделей ai-sage на Hugging Face; при появлении GigaAM-v5+
    пишет предупреждение в лог и update_available.txt, ничего не меняя сама.
    """
    try:
        if not force and os.path.exists(UPDATE_STAMP_PATH):
            if time.time() - os.path.getmtime(UPDATE_STAMP_PATH) < 24 * 3600:
                return
        req = urllib.request.Request(
            "https://huggingface.co/api/models?author=ai-sage&search=GigaAM&limit=100",
            headers={"User-Agent": "voice-dict-update-check"},
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        latest = 0
        for item in data if isinstance(data, list) else []:
            mid = str(item.get("id", ""))
            match = re.fullmatch(r"ai-sage/GigaAM-v(\d+)", mid)
            if match:
                latest = max(latest, int(match.group(1)))
        try:
            with open(UPDATE_STAMP_PATH, "w", encoding="utf-8") as f:
                f.write(str(int(time.time())))
        except OSError:
            pass
        if not latest:
            return
        cur_match = re.search(r"v(\d+)", current_model or "")
        cur = int(cur_match.group(1)) if cur_match else 4
        if latest > cur:
            msg = (f"Доступна новая версия GigaAM v{latest} "
                   f"(установлена v{cur}). Обновить: python dictate.py "
                   f"--update-gigaam, затем python dictate.py --set-model "
                   f"v{latest}_rnnt")
            try:
                with open(UPDATE_NOTICE_PATH, "w", encoding="utf-8") as f:
                    f.write(msg)
            except OSError:
                pass
            print(">> " + msg, flush=True)
        else:
            try:
                os.remove(UPDATE_NOTICE_PATH)
            except OSError:
                pass
            if force:
                print(f">> Установлена последняя GigaAM v{cur}; новее нет",
                      flush=True)
    except Exception as e:
        if force:
            print(f">> Проверка обновлений не удалась: {e}", flush=True)

def _warn_no_target() -> int:
    """Показать на плашке подсказку «поставьте курсор в поле ввода»."""
    global _warn_token
    _warn_token += 1
    token = _warn_token
    _ensure_indicator_process()
    _write_indicator_state("warn")
    return token

# ---------- Индикатор записи ----------
# Плашка (rec_indicator.py) — один постоянный процесс на всё время работы
# диктанта: запускается скрытым при старте, а по нажатию правого Ctrl
# показывается уже готовым, без задержки на запуск Python/Tk. Состоянием
# управляем файлом: hidden / record / process.
_indicator_proc = None
_indicator_stop_file = None
_indicator_paste_file = None
_indicator_state_file = None
_indicator_session = None
_indicator_lock = threading.Lock()

def _write_indicator_state(value: str) -> None:
    """Сказать плашке, что сейчас: скрыта, идёт запись или распознавание."""
    with _indicator_lock:
        path = _indicator_state_file
    if not path:
        return
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(value)
        os.replace(tmp, path)
    except OSError:
        pass

def _ensure_indicator_process() -> None:
    """Запустить процесс плашки скрытым, если он ещё не работает."""
    global _indicator_proc, _indicator_stop_file, _indicator_paste_file, _indicator_state_file
    script = pathlib.Path(__file__).with_name("rec_indicator.py")
    if not script.exists():
        return
    with _indicator_lock:
        if _indicator_proc is not None and _indicator_proc.poll() is None:
            return
        try:
            if not _indicator_stop_file:
                _indicator_stop_file = os.path.join(
                    tempfile.gettempdir(), f"vd_indicator_stop_{os.getpid()}.flag"
                )
            if not _indicator_paste_file:
                _indicator_paste_file = os.path.join(
                    tempfile.gettempdir(), f"vd_indicator_paste_{os.getpid()}.flag"
                )
            if not _indicator_state_file:
                _indicator_state_file = os.path.join(
                    tempfile.gettempdir(), f"vd_indicator_state_{os.getpid()}.txt"
                )
            for path in (_indicator_stop_file, _indicator_paste_file,
                         _indicator_state_file):
                try:
                    os.remove(path)
                except OSError:
                    pass
            tmp = _indicator_state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("hidden")
            os.replace(tmp, _indicator_state_file)
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            _indicator_proc = subprocess.Popen(
                [sys.executable, str(script),
                 "--stop-file", _indicator_stop_file,
                 "--paste-file", _indicator_paste_file,
                 "--state-file", _indicator_state_file,
                 "--parent-pid", str(os.getpid())],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            print(">> индикатор записи: готов (скрыт)", flush=True)
        except Exception as e:
            _indicator_proc = None
            print(">> индикатор записи не запустился:", e, flush=True)

def _show_indicator(sid: int = 0) -> None:
    global _indicator_session, _indicator_stop_file, _indicator_paste_file
    _ensure_indicator_process()
    with _indicator_lock:
        _indicator_session = sid
        stop_file = _indicator_stop_file
        paste_file = _indicator_paste_file
    for path in (stop_file, paste_file):
        if path:
            try:
                os.remove(path)        # старые сигналы не относятся к новой записи
            except OSError:
                pass
    _write_indicator_state("record")
    print(">> индикатор записи: показан", flush=True)

def _hide_indicator() -> None:
    """Спрятать плашку; процесс остаётся готовым к следующей записи."""
    global _indicator_session
    _write_indicator_state("hidden")
    with _indicator_lock:
        _indicator_session = None

def _stop_indicator_process() -> None:
    """Остановить фоновый процесс плашки (при выходе или перезапуске)."""
    global _indicator_proc, _indicator_stop_file, _indicator_paste_file, _indicator_state_file, _indicator_session
    _write_indicator_state("hidden")
    with _indicator_lock:
        if _indicator_proc is not None:
            try:
                _indicator_proc.terminate()
            except Exception:
                pass
            _indicator_proc = None
        for path in (_indicator_stop_file, _indicator_paste_file,
                     _indicator_state_file):
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
        _indicator_stop_file = None
        _indicator_paste_file = None
        _indicator_state_file = None
        _indicator_session = None

# ---------- Запись ----------
def _trim_audio(audio: np.ndarray) -> np.ndarray | None:
    """Отрезает тишину по краям, не задевая тихие слова.

    Порог здесь гораздо ниже, чем у распознавания речи: последнее слово
    часто произносится тише и раньше отрезалось. Сзади оставляем запас
    побольше (0.45 с) — модели нужен хвост, чтобы дослышать окончание.
    """
    idx = np.where(np.abs(audio) > TRIM_THRESHOLD)[0]
    if len(idx) == 0:
        return None
    lo = max(0, idx[0] - int(SAMPLE_RATE * TRIM_PAD_HEAD_SEC))
    hi = min(len(audio), idx[-1] + int(SAMPLE_RATE * TRIM_PAD_TAIL_SEC))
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

def _continues(text: str) -> bool:
    """Правда ли, что кусок НАЧИНАЕТСЯ с продолжения предыдущей фразы.

    Работает только по первому слову: вводное («Наверное»), количество,
    мера («часов»), цифра, неопределённое местоимение («какой-то»).
    """
    s = text.lstrip(" «\"'([{—–-")
    if not s:
        return False
    w = s.split()[0].lower()
    while w and w[0] in ".,;:!?)»»”’":
        w = w[1:]
    while w and w[-1] in ".,;:!?«»“’":
        w = w[:-1]
    if not w:
        return False
    if w.isdigit():
        return True
    if any(w.endswith(sfx) for sfx in ("-то", "-нибудь", "-либо")):
        return True
    return w in _CONT_START

def _defer_dot(text: str, meta=None) -> bool:
    """Правда ли, что знак в конце куска надо решить ПОЗЖЕ.

    Откладываются два случая:
      * точки нет, фраза по словам закончена, а пауза ещё не ясна —
        как раньше, точка приезжает следом;
      * точка ЕСТЬ (модель поставила её по интонации на паузе) — но кусок
        может быть серединой фразы: «Потратил. Наверное, часов пять» должно
        стать «Потратил, наверное, часов пять». Решение принимается, когда
        придёт следующий кусок: его начало показывает, продолжение ли это.
    Вопрос/восклицание и конец записи — финальны, их не откладываем.
    """
    if not meta:
        return False
    t = text.rstrip()
    if not t:
        return False
    if t.endswith(("!", "?", "…")):
        return False
    if meta.get("final"):
        return False
    if t.endswith("."):
        return _looks_finished(t)       # «Я пошёл и.» — сразу к правке
    return _looks_finished(t) and meta.get("resumed") is None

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

def _add_dot(reason: str) -> None:
    """Вставляет отложенную точку."""
    try:
        paste_text(".", join=True)
        print(f"[dbg] точка дописана — {reason}", flush=True)
    except Exception:
        print(">> не дописалась точка:", flush=True)
        traceback.print_exc()

def _flush_dot(next_text: str | None = None) -> None:
    """Решает судьбу отложенного знака: точка, запятая или ничего.

    next_text — начало следующего куска, если он уже пришёл. По нему видно,
    продолжается ли фраза (вводное слово, количество, мера -> запятая),
    иначе точка модели восстанавливается. Без next_text (таймер) решаем
    только когда фразу продолжать нечем: запись кончилась либо истёк
    предохранитель. Живёт в потоке вставки; распознавание не ждёт.
    """
    global _PENDING_DOT, _JOIN_NEXT
    p = _PENDING_DOT
    if not p:
        return
    now = time.monotonic()
    if _user_typed:
        print("[dbg] точка не дописана — юзер сам печатал", flush=True)
        _PENDING_DOT = None
        return
    if not _looks_finished(p["text"]):
        print("[dbg] точка убрана — фраза не закончена", flush=True)
        _PENDING_DOT = None
        return
    meta = p["meta"]
    model_dot = p.get("model_dot")

    if next_text is not None:
        if _continues(next_text):
            _PENDING_DOT = None
            _JOIN_NEXT = True
            print("[dbg] точка -> запятая — фраза продолжается", flush=True)
            return
        _PENDING_DOT = None
        if model_dot:
            _add_dot("точка модели — новое предложение")
            return
        decision = _dot_decision(meta, now)
        if decision == "add":
            _add_dot("пауза концевая")
        elif decision == "skip":
            print("[dbg] точка не поставлена — пауза короткая", flush=True)
        # «wait» при уже пришедшем тексте не бывает — знак просто не ставим
        return

    # таймер: продолжения ещё не видели
    waited = now - meta["last_loud"]
    off = not _recording.is_set()
    if meta.get("resumed") is not None and not off:
        return                       # речь возобновилась — кусок уже в пути
    if off and (meta.get("resumed") is None or waited >= TEXT_TAIL_SEC):
        _PENDING_DOT = None
        _add_dot("пауза концевая / запись окончена" if meta.get("resumed") is None
                 else "запись окончена, кусок не пришёл")
        return
    if waited >= PENDING_MAX_SEC:
        _PENDING_DOT = None
        _add_dot("предохранитель: слишком долго ждали")
        return
    # пауза внутри живой записи — ждём следующий кусок: вдруг это
    # продолжение фразы, и точка превратится в запятую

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
        recent = deque(maxlen=max(1, int(3.0 / BLOCK_SEC)))  # последние ~3 с для VAD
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
            peak = 0
            noise_rms = 0.0     # оценка фонового шума, чтобы слышать шёпот
            while _recording.is_set() and _session == sid:
                data, overflowed = stream.read(block_n)
                if overflowed:
                    # значит, CPU был занят так, что не успели прочитать звук
                    print(">> переполнение буфера микрофона — потерялся кусок звука",
                          flush=True)
                data = data.copy()
                if INPUT_GAIN != 1.0:
                    # усиление до порога и до распознавания: тихая речь
                    # становится слышнее модели, пики аккуратно ограничиваем
                    data = np.clip(
                        data.astype(np.int32) * INPUT_GAIN, -32768, 32767
                    ).astype(np.int16)
                bpeak = int(np.abs(data).max())
                peak = max(peak, bpeak)
                recent.append(data)
                brms = float(np.sqrt(np.mean(
                    np.square(data.astype(np.float32)))))
                # Фон подстраивается сам: тихие блоки быстро опускают оценку,
                # громкие поднимают её очень медленно. Иначе в тишине порог
                # оказывался выше шёпота, и запись считалась тишиной.
                if noise_rms == 0.0:
                    noise_rms = brms
                elif brms > noise_rms * 1.5:
                    noise_rms = noise_rms * 0.995 + brms * 0.005
                else:
                    noise_rms = noise_rms * 0.9 + brms * 0.1
                speech_level = max(SPEECH_RMS_MIN, noise_rms * NOISE_RMS_FACTOR)
                is_speech = brms > speech_level or bpeak > SILENCE_THRESHOLD
                if on_segment is None:
                    blocks.append(data)
                else:
                    pending.append(data)
                    pending_sec += BLOCK_SEC
                if is_speech:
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
                    # Перед автостопом спрашиваем GigaAM VAD: вентилятор, музыка
                    # или фон не должны считаться речью, а тихий шёпот — не
                    # должен давать ложный автостоп. Без VAD — старый порог.
                    verdict = None
                    if recent:
                        verdict = _vad_has_speech(np.concatenate(recent).reshape(-1))
                    if verdict is True:
                        print(">> VAD: речь ещё слышна — продолжаю запись", flush=True)
                        last_loud = time.monotonic()
                    else:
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
        print(f">> запись: {time.monotonic() - t0:.1f} c, пик {peak} "
              f"(порог речи {SILENCE_THRESHOLD})", flush=True)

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
TARGET_PEAK = 10000        # к какому пику приводим звук перед распознаванием
MAX_AUTO_GAIN = 128.0      # предел автоматического усиления (шёпот слышнее)

def _normalize_audio(audio: np.ndarray) -> np.ndarray:
    """Выравнивает громкость перед распознаванием.

    Шёпот и тихая запись иначе приходят в модель слишком слабыми. Тянем пик
    к TARGET_PEAK, но не больше MAX_AUTO_GAIN раз: громкую речь не трогаем,
    шум не раздуваем до бесконечности.
    """
    a = audio.astype(np.float32)
    peak = float(np.abs(a).max()) if len(a) else 0.0
    if peak < 1.0:
        return audio
    gain = min(TARGET_PEAK / peak, MAX_AUTO_GAIN)
    if gain <= 1.05:
        return audio
    return np.clip(a * gain, -32768, 32767).astype(np.int16)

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
    samples = _normalize_audio(audio).astype(np.float32) / 32768.0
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

def _gigaam_text(decoded) -> str:
    """Текст из ответа GigaAM.

    v4 (две головы, raw и e2e): _decode/transcribe -> {"e2e": [...],
    "raw": [...]}. Берём e2e — там пунктуация и нормализация.
    """
    if isinstance(decoded, dict):
        items = decoded.get("e2e") or next(iter(decoded.values()))
        if hasattr(items, "text"):
            return str(items.text)
        return str(items[0][0]) if items else ""
    if hasattr(decoded, "text"):
        return str(decoded.text)
    if isinstance(decoded, (list, tuple)) and decoded:
        return str(decoded[0][0])
    return str(decoded)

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
            decoded = model._decode(encoded, encoded_len, length, False)
        return _gigaam_text(decoded).strip()
    except Exception as e:
        # запасной путь — как раньше, через файл
        print(f"[dbg] быстрый путь не сработал ({e}), пишу wav", flush=True)
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            save_wav(path, audio)
            return _gigaam_text(model.transcribe(path)).strip()
        finally:
            try: os.remove(path)
            except OSError: pass

_CAPS_AFTER_SEP = re.compile(r'([.,;:])(\s+)([А-ЯЁ][а-яё]+|[A-Z][a-z]+)')

def _fix_pause_caps(text: str) -> str:
    """Убирает заглавную букву, появившуюся из-за паузы.

    GigaAM иногда на паузе ставит точку (или запятую) и начинает следующее
    слово с заглавной, хотя фраза продолжается: «Потратил. Наверное, часов
    пять». Если слово после знака — типичное продолжение фразы («наверное»,
    «примерно», «часов», «потому» и т. п.), точку заменяем на запятую, а
    букву на строчную. Настоящие начала новых предложений и имена не трогаем:
    в списке продолжений только слова, с которых новое предложение не
    начинается.
    """
    if not text:
        return text

    def fix(match):
        sep, space, word = match.group(1), match.group(2), match.group(3)
        if sep == ':' or word.lower() not in _CONT_START:
            return match.group(0)
        if not word[1:].islower():
            return match.group(0)
        return ',' + space + word[0].lower() + word[1:]

    return _CAPS_AFTER_SEP.sub(fix, text)

def _load_vad_model() -> None:
    """Фоновая загрузка GigaAM VAD при старте (не задерживает запуск)."""
    global VAD_MODEL
    try:
        import gigaam
        model = gigaam.load_model("vad")
        VAD_MODEL = model
        print(">> VAD GigaAM: готов", flush=True)
    except Exception as e:
        VAD_MODEL = None
        print(f">> VAD GigaAM не загрузился ({e}) — работаем по порогу громкости",
              flush=True)

def _vad_has_speech(audio: np.ndarray) -> bool | None:
    """Есть ли речь по мнению GigaAM VAD. None — модель недоступна/ошибка."""
    vad = VAD_MODEL
    if vad is None or audio is None or len(audio) < SAMPLE_RATE // 25:
        return None if vad is None else False
    try:
        import torch
        # VAD, как и GigaAM, ждёт нормальный уровень звука: тихую запись
        # выравниваем перед проверкой, иначе шёпот кажется ей тишиной.
        audio = _normalize_audio(audio)
        wav = torch.from_numpy(
            np.ascontiguousarray(audio, dtype=np.float32) / 32768.0
        )
        with torch.inference_mode():
            probs = vad.speech_probs(wav, batch_size=8).numpy()
        if probs.size == 0:
            return False
        step = max(0.01, float(getattr(vad, "step_sec", 0.04) or 0.04))
        need = max(1, int(round(0.12 / step)))
        return int((probs >= 0.45).sum()) >= need
    except Exception as e:
        print(f">> VAD: ошибка проверки ({e}) — порог громкости", flush=True)
        return None

def _split_vad_span(start: float, end: float, probs: np.ndarray,
                    step: float, max_sec: float) -> list[tuple[float, float]]:
    """Длинный речевой интервал режем по кадрам с минимальной вероятностью речи."""
    parts: list[tuple[float, float]] = []
    a = start
    while end - a > max_sec:
        lo = a + max(0.5, max_sec * 0.5)
        hi = a + max_sec
        i0 = max(0, int(lo / step))
        i1 = min(len(probs), int(hi / step))
        if i1 > i0:
            idx = i0 + int(np.argmin(probs[i0:i1]))
            cut = float(idx) * step
        else:
            cut = a + max_sec
        if cut <= a + 0.2:
            cut = a + max_sec
        parts.append((a, cut))
        a = cut
    parts.append((a, end))
    return parts

def _vad_split(audio: np.ndarray, max_sec: float = 20.0,
               pad: float = 0.2, merge_gap: float = 0.7):
    """Режет аудио на речевые куски по GigaAM VAD.

    None — VAD недоступна/ошибка (тогда работает split_on_silence), [] — речи нет.
    """
    vad = VAD_MODEL
    if vad is None:
        return None
    if len(audio) < SAMPLE_RATE // 25:
        return []
    try:
        import torch
        if not hasattr(vad, "speech_probs"):
            return None
        from gigaam.vad_utils import speech_timestamps
        wav = torch.from_numpy(
            np.ascontiguousarray(audio, dtype=np.float32) / 32768.0
        )
        with torch.inference_mode():
            probs = vad.speech_probs(wav, batch_size=32).numpy()
        if probs.size == 0:
            return []
        step = max(0.01, float(getattr(vad, "step_sec", 0.04) or 0.04))
        duration = len(audio) / SAMPLE_RATE
        spans = speech_timestamps(
            probs, step, duration,
            threshold=0.4, neg_threshold=0.2,
            min_speech_duration=0.05, min_silence_duration=0.25,
        )
        if not spans:
            return []
        padded = [(max(0.0, s - pad), min(duration, e + pad)) for s, e in spans]
        merged: list[tuple[float, float]] = []
        for s, e in padded:
            if merged and s - merged[-1][1] <= merge_gap:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        chunks: list[np.ndarray] = []
        min_samples = int(MIN_DURATION_SEC * SAMPLE_RATE)
        for s, e in merged:
            for a, b in _split_vad_span(s, e, probs, step, max_sec):
                i0 = max(0, int(round(a * SAMPLE_RATE)))
                i1 = min(len(audio), int(round(b * SAMPLE_RATE)))
                if i1 - i0 >= min_samples:
                    chunks.append(audio[i0:i1])
        return chunks
    except Exception as e:
        print(f">> VAD: ошибка разбиения ({e}) — запасной порог", flush=True)
        return None

def transcribe_gigaam(model, audio: np.ndarray, lang: str | None) -> str:
    # Выравниваем громкость ДО разрезания на длинные куски: иначе шёпот
    # (тихий почти везде) считался тишиной, и разрез попадал посреди слова.
    audio = _normalize_audio(audio)
    if len(audio) <= int(20 * SAMPLE_RATE):
        # Короткую запись не режем по VAD: она уже обрезана по краям, а VAD
        # может отбросить тихие слова на краях фразы. Для длинных записей VAD
        # режет по реальным паузам; при сбое/тишине — прежний амплитудный порог.
        chunks = [audio]
    else:
        vad_chunks = _vad_split(audio)
        chunks = vad_chunks if vad_chunks else split_on_silence(audio)
    return " ".join(
        t for t in (
            _gigaam_one(model, _normalize_audio(c))
            for c in chunks
        ) if t
    )

# ---------- Хоткей ----------
def _maybe_drop_space(key, combo_key) -> None:
    """Пользователь сам что-то понажимал спустя 0.5 с после вставки —
    автоматический пробел и заглавная буква перед следующим куском ему уже
    не нужны.

    Клавиша самого хоткея сюда не попадает: нажал-стоп / нажал-старт —
    значит, продолжаем думать одной фразой и пишем через пробел и строчную.

    Эхо собственной вставки (SendInput виден pynput) отфильтровывается
    отдельно и БЕЗ условий: под нагрузкой GigaAM события приходят с
    опозданием в секунды и пауз-защита их уже не ловит.
    """
    global _need_space, _need_capital, _user_typed
    if _echo_take(key):
        return                       # это наш символ, а не рука человека
    if key == keyboard.Key.enter:
        # Enter — обычная клавиша в приложении: не отменяет пробел перед
        # следующим текстом, чтобы куски не склеивались.
        return
    if _pasting:
        return
    if time.monotonic() - _paste_done_at <= 0.5 or key == combo_key:
        return
    _need_capital = True      # человек сам вмешался — не гадаем про букву
    _user_typed = True        # и не дописываем ему точку в чужое место
    if _need_space:
        _need_space = False
        print(f"[dbg] юзер нажал {key} — пробел не нужен", flush=True)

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

            # Enter больше не останавливает запись: он уходит в приложение
            # как обычная клавиша. Стоп — только правый Ctrl, автостоп или
            # крестик на плашке.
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
        # сигналом сообщаем, что хоткей реально повешен. До этого сигнала
        # нажатия правого Ctrl никто не ловит.
        ready_chime()
        listener.join()

# ---------- Main ----------
def main() -> int:
    global PASTE_MODE, _session, LIVE_GAP_SEC, LIVE_MAX_SEC, SENTENCE_GAP_SEC, PASTE_PAUSE, SILENCE_TIMEOUT_SEC, INPUT_DEVICE, SILENCE_THRESHOLD, INPUT_GAIN
    setup_log()          # консоль могут закрыть — оставляем копию в файле

    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="small", help="Whisper-модель: tiny/base/small/medium; "
                    "для GigaAM: v4_rnnt (по умолчанию), v4_ctc")
    ap.add_argument("--engine", default="gigaam", choices=["whisper", "gigaam"],
                    help="движок распознавания (по умолчанию gigaam)")
    ap.add_argument("--lang", default="ru", help="язык: ru, en, auto (по умолчанию ru)")
    ap.add_argument("--hotkey", default=HOTKEY)
    ap.add_argument("--mode", default="toggle", choices=["toggle", "push"],
                    help="toggle: нажал-старт/нажал-стоп; push: зажал-говоришь")
    ap.add_argument("--paste", default="unicode", choices=["unicode", "ctrlv", "shiftins"],
                    help="способ вставки: unicode (посимвольно, без Ctrl), ctrlv, shiftins")
    ap.add_argument("--live", action="store_true",
                    help="стриминг: распознавать и вставлять куски прямо во "
                         "время речи (по умолчанию текст появляется только "
                         "после остановки записи)")
    ap.add_argument("--no-live", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--live-fast", action="store_true",
                    help="стриминг в режиме реального времени: режем чаще "
                         "(пауза 0.35 с, после 3 с ловим короткую паузу) — "
                         "текст появляется быстрее, куски короче; включает --live")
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
    ap.add_argument("--silence-threshold", type=int, default=SILENCE_THRESHOLD,
                    help="порог тишины: блок громче этого считается речью "
                         f"(по умолчанию {SILENCE_THRESHOLD}; ниже — чувствительнее, "
                         "если микрофон тихий)")
    ap.add_argument("--device", type=int, default=-1,
                    help="номер входного устройства из --list-devices "
                         "(по умолчанию -1 — системное по умолчанию)")
    ap.add_argument("--gain", type=float, default=INPUT_GAIN,
                    help="усиление микрофона, раз (по умолчанию "
                         f"{INPUT_GAIN:g}; больше — громче для модели, "
                         "заметнее и фоновый шум)")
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
    ap.add_argument("--mute", action="store_true",
                    help="выключить звуковые сигналы (beep) приложения")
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
    ap.add_argument("--check-updates", action="store_true",
                    help="проверить, появилась ли новая версия GigaAM, и выйти")
    ap.add_argument("--update-gigaam", action="store_true",
                    help="обновить пакет gigaam из GitHub (после этого можно "
                         "выбрать новую модель через --set-model)")
    ap.add_argument("--set-model", default=None,
                    help="скачать/проверить модель GigaAM (например v5_rnnt) "
                         "и сделать её моделью по умолчанию")
    args = ap.parse_args()
    global SOUND_ENABLED
    SOUND_ENABLED = not args.mute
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
    INPUT_DEVICE = None if args.device < 0 else args.device
    SILENCE_THRESHOLD = max(1, args.silence_threshold)
    INPUT_GAIN = max(0.25, args.gain)

    if args.update_gigaam:
        print(">> обновляю пакет GigaAM из GitHub...", flush=True)
        code = subprocess.run([
            sys.executable, "-m", "pip", "install", "--upgrade",
            "--disable-pip-version-check",
            "git+https://github.com/salute-developers/GigaAM.git",
        ]).returncode
        if code == 0:
            try:
                os.remove(UPDATE_NOTICE_PATH)
            except OSError:
                pass
            print(">> GigaAM обновлён. Теперь можно выбрать модель: "
                  "python dictate.py --set-model v5_rnnt (или другую версию)",
                  flush=True)
        else:
            print(f">> обновление не удалось, код {code}", flush=True)
        return code

    if args.check_updates:
        cur_name = args.model if (args.model or "").startswith("v") else (
            _read_model_setting() or "v4_rnnt"
        )
        _check_gigaam_update(cur_name, force=True)
        return 0

    if args.set_model:
        name = args.set_model.strip()
        if not re.fullmatch(r"[A-Za-z0-9_]+", name):
            print(f">> недопустимое имя модели: {name!r}", flush=True)
            return 2
        print(f">> загрузка/проверка модели GigaAM '{name}'...", flush=True)
        import gigaam
        gigaam.load_model(name)
        with open(MODEL_SETTING_PATH, "w", encoding="utf-8") as f:
            f.write(name)
        print(f">> модель '{name}' сохранена в model_setting.txt; "
              "она будет использоваться при следующем запуске", flush=True)
        return 0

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
        # Плашку запускаем заранее, скрытой: к первому нажатию правого Ctrl
        # она уже готова и появляется мгновенно, без запуска нового процесса.
        _ensure_indicator_process()
    # VAD грузим в фоне параллельно основной модели: на общий старт это
    # почти не влияет, а без неё всё работает по порогу громкости.
    if args.engine == "gigaam":
        threading.Thread(target=_load_vad_model, daemon=True).start()

    # загрузка движка
    threads = max(0, args.threads)
    if args.engine == "whisper":
        print(f">> загрузка Whisper '{args.model}'...", flush=True)
        from faster_whisper import WhisperModel
        kw = {"cpu_threads": threads} if threads else {}
        engine_model = WhisperModel(args.model, device="cpu", compute_type="int8", **kw)
        do_transcribe = lambda audio, lang: transcribe_whisper(engine_model, audio, lang)
    else:
        configured = _read_model_setting()
        name = args.model if args.model.startswith("v") else (configured or "v4_rnnt")
        print(f">> загрузка GigaAM '{name}'...", flush=True)
        # Раз в сутки в фоне проверяем, не вышла ли новая версия GigaAM
        # (например v5): она не устанавливается сама, только пишем подсказку.
        threading.Thread(target=_check_gigaam_update, args=(name,),
                         daemon=True).start()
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
            import subprocess, tempfile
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
    # По умолчанию текст появляется только после остановки записи: так
    # проще читать и меньше шансов, что распознавание вставит кусок не туда.
    # --live (или --live-fast) возвращает стриминг по ходу речи.
    live = args.live or args.live_fast
    print(f">> микрофон: {'системный по умолчанию' if INPUT_DEVICE is None else INPUT_DEVICE}"
          f", порог речи {SILENCE_THRESHOLD}, усиление x{INPUT_GAIN:g}", flush=True)
    print(f">> диктант запущен (режим: {args.mode}"
          f"{', стриминг' if live else ', текст после остановки'}). Выход: Ctrl+C", flush=True)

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
        global _PENDING_DOT, _unsent_flag, _session_text, _unsent_text
        while True:
            try:
                text = _PASTE_QUEUE.get(timeout=0.25)
            except queue.Empty:
                _flush_dot()
                continue
            if text is None:
                _flush_dot()
                continue
            if isinstance(text, tuple) and len(text) == 2 and text[0] == "__done__":
                # Распознавание и вставка всех кусков закончены.
                _flush_dot()
                with _indicator_lock:
                    current = _indicator_session
                if _unsent_flag:
                    # Вставлять было некуда: текст сохранён в last_dictation.txt,
                    # плашка показывает точки. Ждём, пока пользователь поставит
                    # курсор в поле ввода — тогда вставим текст автоматически.
                    if current == text[1]:
                        _write_indicator_state("unsent")
                        threading.Thread(target=_watch_unsent,
                                         args=(text[1],), daemon=True).start()
                    continue
                # Небольшая пауза: SendInput только поставил символы в очередь
                # ввода, приложение ещё дорисовывает текст — плашка должна
                # исчезнуть вместе с появлением текста, а не до него.
                time.sleep(0.3)
                if current == text[1]:
                    _hide_indicator()
                continue
            # метка идёт в очередь раньше текста — пара не разъезжается
            meta = _META_QUEUE.get() if not _META_QUEUE.empty() else None
            # знак прошлой фразы решаем по НАЧАЛУ этой: продолжение ->
            # запятая, иначе точка модели восстанавливается
            _flush_dot(text)
            # Копия расшифровки на диске: даже если курсора нет и вставка
            # провалилась, текст не потеряется.
            _session_text = (f"{_session_text} {text}".strip()
                             if _session_text else text)
            _write_last_text(_session_text)
            target = _target_hwnd
            if not _has_insert_target(target):
                # Пока шла запись, пользователь мог перевести курсор в поле
                # ввода — тогда вставляем в текущее активное окно.
                current = _foreground_hwnd()
                if _has_insert_target(current):
                    target = current
                else:
                    _unsent_flag = True
                    _unsent_text = (f"{_unsent_text} {text}".strip()
                                    if _unsent_text else text)
                    print(">> некуда вставлять (нет текстового курсора) — "
                          f"текст сохранён в {LAST_TEXT_PATH}; "
                          "поставьте курсор в поле ввода", flush=True)
                    continue
            _refocus(target)
            try:
                paste_text(text)
            except Exception:
                _unsent_flag = True
                print(">> ошибка вставки — текст сохранён в "
                      f"{LAST_TEXT_PATH}", flush=True)
                traceback.print_exc()
                continue
            if meta and meta.get("pending_dot"):
                _PENDING_DOT = {"meta": meta, "text": text,
                                "model_dot": bool(meta.get("model_dot"))}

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
            if seg is None and isinstance(meta, dict) and meta.get("done") is not None:
                # Конец сессии: после всех кусков дойдёт до вставки и скроет плашку.
                _PASTE_QUEUE.put(("__done__", meta["done"]))
                continue
            n += 1
            try:
                t0 = time.monotonic()
                text = do_transcribe(seg, args.lang)
                text = _fix_pause_caps(text)
                dt = time.monotonic() - t0
                # Знак в конце откладываем, когда по нему ещё можно ошибиться:
                # точка модели могла родиться на паузе ВНУТРИ фразы. Текст
                # уходит сразу (без точки), а знак решится, когда придёт
                # следующий кусок — по его началу (_flush_dot).
                defer = _defer_dot(text, meta)
                model_dot = defer and text.rstrip().endswith(".")
                if model_dot:
                    t = text.rstrip()
                    while t.endswith("."):
                        t = t[:-1].rstrip()
                    text = t
                if not defer:
                    text = _fix_terminal_punct(text, meta)
                mark = " +точка позже" if defer else ""
                print(f">> кусок #{n}: {len(seg) / SAMPLE_RATE:.1f} c речи -> {dt:.1f} c, "
                      f"{text[:90]!r}{mark}", flush=True)
                if text:
                    m = dict(meta) if meta else {}
                    m["pending_dot"] = defer
                    m["model_dot"] = model_dot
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

    def _begin_recording(target):
        global _session, _target_hwnd, _unsent_flag, _session_text, _warn_token, _unsent_text
        _warn_token += 1
        _target_hwnd = target
        _unsent_flag = False
        _unsent_text = ""
        _session_text = ""
        _session += 1
        _recording.set()
        _show_indicator(_session)
        threading.Thread(target=_watch_indicator, args=(_session, stop), daemon=True).start()
        threading.Thread(target=_worker, args=(_session,), daemon=True).start()

    def _insert_unsent(target=None):
        """Вставить последний невставленный текст в активное поле ввода."""
        global _unsent_flag, _unsent_text
        text = _unsent_text
        if not text:
            _unsent_flag = False
            return True
        if target is None:
            target = _foreground_hwnd()
        if not _has_insert_target(target):
            return False
        _refocus(target)
        try:
            paste_text(text)
        except Exception:
            traceback.print_exc()
            return False
        _unsent_flag = False
        _unsent_text = ""
        time.sleep(0.3)
        _hide_indicator()
        print(">> последний распознанный текст вставлен", flush=True)
        return True

    def _watch_unsent(sid):
        """Текст не вставлен: ждём крестика (закрыть плашку, текст в файле).

        Значок «вставить» и повторный правый Ctrl обрабатываются отдельно.
        """
        global _unsent_flag
        while _session == sid and _unsent_flag and not _recording.is_set():
            with _indicator_lock:
                stop_file = _indicator_stop_file
            if stop_file and os.path.exists(stop_file):
                try:
                    os.remove(stop_file)
                except OSError:
                    pass
                _unsent_flag = False
                _hide_indicator()
                return
            time.sleep(0.12)

    def _paste_last_text():
        """Вставить последний распознанный текст (значок слева на плашке)."""
        global _unsent_flag, _unsent_text
        if _unsent_flag and _unsent_text:
            if not _insert_unsent():
                print(">> поставьте курсор в поле ввода — текст сохранён в "
                      f"{LAST_TEXT_PATH}", flush=True)
                beep(540, 90)
            return
        try:
            with open(LAST_TEXT_PATH, "r", encoding="utf-8") as f:
                text = f.read().strip()
        except OSError:
            text = ""
        if not text:
            print(">> последнего распознанного текста ещё нет", flush=True)
            beep(540, 90)
            return
        target = _foreground_hwnd()
        if not _has_insert_target(target):
            print(">> поставьте курсор в поле ввода — затем нажмите значок "
                  "или правый Ctrl", flush=True)
            beep(540, 90)
            return
        _refocus(target)
        try:
            paste_text(text)
            time.sleep(0.3)
            print(">> вставлен последний распознанный текст", flush=True)
        except Exception:
            print(">> не удалось вставить последний текст:", flush=True)
            traceback.print_exc()

    def _watch_paste_button():
        while True:
            with _indicator_lock:
                paste_file = _indicator_paste_file
            if paste_file and os.path.exists(paste_file):
                try:
                    os.remove(paste_file)
                except OSError:
                    pass
                _paste_last_text()
            time.sleep(0.12)

    def start():
        if _recording.is_set():
            return
        # Плашка с точками (текст не вставлен): правый Ctrl = вставить
        # последний распознанный текст, а не начинать новую запись.
        if _unsent_flag and _unsent_text:
            if not _insert_unsent():
                print(">> поставьте курсор в поле ввода и нажмите правый Ctrl "
                      "(или значок на плашке)", flush=True)
                beep(540, 90)
                _write_indicator_state("unsent")
            return
        _begin_recording(_foreground_hwnd())

    def _watch_indicator(sid, stop_fn):
        """Если плашку закрыли крестиком — останавливаем и запись."""
        while _recording.is_set() and _session == sid:
            with _indicator_lock:
                stop_file = _indicator_stop_file
            if stop_file and os.path.exists(stop_file):
                try:
                    os.remove(stop_file)
                except OSError:
                    pass
                print(">> плашку закрыли крестиком — останавливаю запись", flush=True)
                stop_fn()
                return
            time.sleep(0.15)

    def stop():
        _recording.clear()
        # Плашка остаётся: меняем волну на «распознаю» и убираем её только
        # после того, как текст распознан и вставлен.
        _write_indicator_state("process")
        if not _QUEUE.empty() or not _PASTE_QUEUE.empty():
            print(">> запись окончена, дописываю остаток...", flush=True)

    def _worker(sid):
        global _target_hwnd
        print("[dbg] worker: start", flush=True)
        sent = [0]

        def on_segment(seg, meta):
            sent[0] += 1
            _QUEUE.put((seg, meta))

        try:
            audio = record(sid, on_segment=on_segment if live else None)
        finally:
            # Момент окончания записи: запоминаем окно, активное именно сейчас
            # (пользователь мог переключаться между окнами во время диктовки),
            # и переводим плашку в режим «распознаю».
            if _session == sid:
                _target_hwnd = _foreground_hwnd()
                _write_indicator_state("process")
        if audio is not None:
            _QUEUE.put((audio, None))   # без стриминга: кусок один, целиком
        elif live and sent[0] == 0:
            print(">> речь не распознана", flush=True)
        elif not live:
            print(">> тишина/коротко", flush=True)
        _QUEUE.put((None, {"done": sid}))

    # Кнопка «вставить последний текст» работает всегда, пока жив диктант.
    threading.Thread(target=_watch_paste_button, daemon=True).start()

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
                _hide_indicator()
                time.sleep(2)
                continue
            print(">> слушатель хоткея остановился — перезапускаю", flush=True)
            _recording.clear()
            _hide_indicator()
            time.sleep(1)
    except KeyboardInterrupt:
        _stop_indicator_process()
        print("\n>> выходим", flush=True)
    return 0

if __name__ == "__main__":
    sys.exit(main())
