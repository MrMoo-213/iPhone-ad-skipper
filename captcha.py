"""
captcha.py - record and replay your own mouse actions for puzzle ads.

  python captcha.py record   7 = start recording, do the puzzle, 7 = stop and save
                             (Esc = cancel). Saved to captcha_task.json
  python captcha.py play     replay the saved task once
  python captcha.py auto     what ad_skipper.py runs when it detects a captcha

While replaying: press Esc, or slam the mouse into a screen corner, to abort.

IMPORTANT: positions are absolute screen coordinates. The game window must be in the
same place and the same size as when you recorded. A replay only solves puzzles that
are identical each time (same layout and same answer).

NOTE: 7 is the number-row key (not the numpad). It is a global hotkey and is not
blocked from other programs, so only press it when you mean to.
"""

import os
import sys
import json
import time
import threading

import pyautogui
from pynput import keyboard, mouse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TASK_FILE = os.path.join(BASE_DIR, "captcha_task.json")

# ---------------- SETTINGS ----------------
MOVE_MIN_INTERVAL = 0.01   # seconds between recorded drag positions (smaller = smoother, bigger file)
START_DELAY = 1.0          # seconds to wait before replay begins
MAX_GAP = 3.0              # long pauses in your recording are shortened to this
SPEED = 1.0                # 2.0 = replay twice as fast, 0.5 = half speed
KEY_RECORD = "7"           # start / stop recording
# ------------------------------------------

pyautogui.PAUSE = 0
pyautogui.FAILSAFE = True


def record():
    events = []
    st = {"recording": False, "last_move": 0.0, "held": 0}
    finished = threading.Event()
    cancelled = threading.Event()
    t0 = [0.0]

    def stamp():
        return time.time() - t0[0]

    def on_move(x, y):
        # only log movement while a button is held (drags), keeps the file tiny
        if st["recording"] and st["held"] > 0:
            now = time.time()
            if now - st["last_move"] >= MOVE_MIN_INTERVAL:
                p = pyautogui.position()
                events.append({"t": stamp(), "type": "move", "x": p.x, "y": p.y})
                st["last_move"] = now

    def on_click(x, y, button, pressed):
        if not st["recording"]:
            return
        name = getattr(button, "name", "")
        if name not in ("left", "right", "middle"):
            return
        if not pressed and st["held"] == 0:
            return
        p = pyautogui.position()
        events.append({"t": stamp(), "type": "down" if pressed else "up",
                       "x": p.x, "y": p.y, "button": name})
        st["held"] = max(0, st["held"] + (1 if pressed else -1))

    def on_press(key):
        if getattr(key, "char", None) == KEY_RECORD:
            if not st["recording"]:
                events.clear()
                st["held"] = 0
                t0[0] = time.time()
                st["recording"] = True
                print(f"[record] RECORDING - do the puzzle now, press {KEY_RECORD} when finished")
            else:
                st["recording"] = False
                finished.set()
        elif key == keyboard.Key.esc:
            cancelled.set()
            finished.set()

    kl = keyboard.Listener(on_press=on_press)
    ml = mouse.Listener(on_move=on_move, on_click=on_click)
    kl.start()
    ml.start()
    print(f"[record] get the puzzle on screen, then press {KEY_RECORD} to start (Esc cancels)")
    finished.wait()
    kl.stop()
    ml.stop()

    if cancelled.is_set() or not events:
        print("[record] nothing saved")
        return

    base = events[0]["t"]
    for e in events:
        e["t"] = round(e["t"] - base, 3)
    data = {"screen": list(pyautogui.size()), "events": events}
    with open(TASK_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f)
    print(f"[record] saved {len(events)} actions ({events[-1]['t']:.1f}s) to {TASK_FILE}")


def sleep_checked(seconds, abort):
    end = time.time() + seconds
    while time.time() < end:
        if abort.is_set():
            return
        time.sleep(min(0.02, max(0.0, end - time.time())))


def play():
    if not os.path.exists(TASK_FILE):
        print("[captcha] no recorded task found - run: python captcha.py record")
        return False
    with open(TASK_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    events = data.get("events", [])
    if not events:
        print("[captcha] recorded task is empty")
        return False

    saved = tuple(data.get("screen", ()))
    now_size = tuple(pyautogui.size())
    if saved and saved != now_size:
        print(f"[warn] screen size changed since recording ({saved} -> {now_size}), "
              f"clicks may land in the wrong place")

    abort = threading.Event()

    def on_press(key):
        if key == keyboard.Key.esc:
            abort.set()

    listener = keyboard.Listener(on_press=on_press)
    listener.start()
    print(f"[captcha] replaying {len(events)} actions in {START_DELAY:.0f}s "
          f"(Esc or mouse-to-corner aborts)")

    held = []
    try:
        sleep_checked(START_DELAY, abort)
        prev_t = 0.0
        for ev in events:
            if abort.is_set():
                print("[captcha] aborted")
                return False
            gap = min(max(ev["t"] - prev_t, 0.0), MAX_GAP) / SPEED
            prev_t = ev["t"]
            sleep_checked(gap, abort)

            x, y, kind = ev["x"], ev["y"], ev["type"]
            if kind == "move":
                pyautogui.moveTo(x, y)
            elif kind == "down":
                pyautogui.moveTo(x, y)
                time.sleep(0.03)
                pyautogui.mouseDown(button=ev["button"])
                held.append(ev["button"])
            elif kind == "up":
                pyautogui.moveTo(x, y)
                pyautogui.mouseUp(button=ev["button"])
                if ev["button"] in held:
                    held.remove(ev["button"])
    except pyautogui.FailSafeException:
        print("[captcha] failsafe triggered, stopped")
        return False
    finally:
        for b in held:                      # never leave a mouse button stuck down
            try:
                pyautogui.mouseUp(button=b)
            except Exception:
                pass
        listener.stop()

    print("[captcha] replay finished")
    return True


def main():
    mode = sys.argv[1].lower() if len(sys.argv) > 1 else "auto"
    if mode == "record":
        record()
    elif mode in ("play", "auto"):
        sys.exit(0 if play() else 1)
    else:
        print("Usage: python captcha.py record | play | auto")


if __name__ == "__main__":
    main()
