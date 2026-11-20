"""Тест: слушает правый Ctrl в течение 10 секунд и пишет в консоль."""
from pynput import keyboard
import time

events = []

def on_press(k):
    try:
        if k == keyboard.Key.ctrl_r:
            events.append('ctrl_r press')
            print('press: ctrl_r')
    except Exception as e:
        events.append(f'err: {e}')

def on_release(k):
    try:
        if k == keyboard.Key.ctrl_r:
            events.append('ctrl_r release')
            print('release: ctrl_r')
    except Exception as e:
        events.append(f'err: {e}')

lis = keyboard.Listener(on_press=on_press, on_release=on_release)
lis.start()
print('Слушаю правый Ctrl в течение 10 сек...')
for i in range(10, 0, -1):
    print(f'  {i}...')
    time.sleep(1)
lis.stop()
print('События:', events)