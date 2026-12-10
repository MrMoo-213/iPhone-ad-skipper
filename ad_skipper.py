# MACRO CONTROLS
#     Command line:  python ad_skipper.py start | stop | toggle | status | quit
#     UDP message:   send the text start / stop / toggle / quit to 127.0.0.1:48765

#    4 = save scan_preview.png so you can see exactly what the bot sees 
"""
TEACHING CONTROLS
    2 = SMALL icon
    3 = WIDE button
    5 = Mark corners (top-left then bottom-right) 
    6 = FULL-SCREEN Captcha screenshot 

OTHER CONTROLS
    9 = start ad mode
    0 = stop ad mode
    8 = quit
    Emergency stop: mouse into screen corner
"""

import os
import sys
import time
import glob
import socket
import subprocess
import threading

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ---------------- SETTINGS (tweak these) ----------------
TEMPLATE_DIR = os.path.join(BASE_DIR, "ad_templates")
CAPTCHA_DIR = os.path.join(BASE_DIR, "captcha")
SMALL_SIZE = (48, 48)        # width, height of crop for key 2
WIDE_SIZE = (140, 48)        # width, height of crop for key 3
MATCH_THRESHOLD = 0.86       # higher = stricter (fewer false clicks), lower = more forgiving
DUPLICATE_THRESHOLD = 0.96   # don't save near-identical templates
SCAN_INTERVAL = 0.3          # seconds between scans while in ad mode
CLICK_COOLDOWN = 1.0         # pause after clicking an ad button
AD_TIMEOUT = 600             # safety: auto-stop ad mode after this many seconds (0 = never)
ALPHA_CUTOFF = 128           # pixels with alpha below this are treated as background
MIN_MASK_PIXELS = 30         # ignore transparent templates with too little left
EDGE_MARGIN = 8              # pixels trimmed inward from the scan area (key 5)
MIN_HALF_SIZE = 10           # smallest allowed half-width/height of a template near an edge
PRIORITY_PREFIX = "first_"   # templates starting with this beat the "highest button" rule

CAPTCHA_THRESHOLD = 0.80     # similarity (0-1) needed to call it a captcha screen
CAPTCHA_CHECK_INTERVAL = 1.0 # seconds between captcha checks while in ad mode
CAPTCHA_COMPARE_WIDTH = 160  # images are shrunk to this width before comparing (fast)
CAPTCHA_SCRIPT_TIMEOUT = 120 # max seconds captcha.py may run
CAPTCHA_WAIT_TIMEOUT = 300   # how long to wait for you if the puzzle is still showing (0 = forever)
CAPTCHA_DEBUG = False        # True = print the best captcha score every check (for tuning)

CONTROL_HOST = "127.0.0.1"
CONTROL_PORT = 48765

# Hotkeys (number row characters)
KEY_SAVE_SMALL = "2"
KEY_SAVE_WIDE = "3"
KEY_PREVIEW = "4"
KEY_SET_REGION = "5"
KEY_CAPTCHA_SHOT = "6"
KEY_QUIT = "8"
KEY_START = "9"
KEY_STOP = "0"
# --------------------------------------------------------

COMMANDS = {"start", "stop", "toggle", "status", "quit"}


# ---------- client mode: python ad_skipper.py start ----------
if len(sys.argv) > 1:
    cmd = sys.argv[1].lower()
    if cmd not in COMMANDS:
        print(f"Unknown command '{cmd}'. Use one of: {', '.join(sorted(COMMANDS))}")
        sys.exit(1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(1.0)
    s.sendto(cmd.encode(), (CONTROL_HOST, CONTROL_PORT))
    if cmd == "status":
        try:
            print(s.recvfrom(1024)[0].decode())
        except socket.timeout:
            print("no response (is ad_skipper.py running?)")
    sys.exit(0)


# ---------- server mode ----------
import cv2
import numpy as np
import mss
import pyautogui
from pynput import keyboard

pyautogui.PAUSE = 0
pyautogui.FAILSAFE = True

os.makedirs(TEMPLATE_DIR, exist_ok=True)
os.makedirs(CAPTCHA_DIR, exist_ok=True)

# works on both new and old versions of mss
MSS = getattr(mss, "MSS", None) or mss.mss

ad_mode = threading.Event()        # set = actively hunting for ads
quit_flag = threading.Event()
stop_requested = threading.Event() # set when a macro / hotkey asked us to stop
region = None                      # physical-pixel dict {left, top, width, height}
region_points = []
templates = []                     # list of (name, gray image, mask or None)
captcha_raw = []                   # list of (name, full-screen gray image)
captchas = []                      # list of (name, small prepared image) for the scan area
lock = threading.Lock()
ad_started_at = 0.0
clicks_this_ad = 0
total_clicks = 0


def get_scale():
    """Ratio of physical pixels to pyautogui coordinates (matters on HiDPI scaling)."""
    with MSS() as sct:
        return sct.monitors[1]["width"] / pyautogui.size().width


SCALE = get_scale()


def grab():
    """Grayscale screenshot of the scan area (or the whole primary monitor)."""
    with MSS() as sct:
        mon = region or sct.monitors[1]
        img = np.array(sct.grab(mon))
    return cv2.cvtColor(img, cv2.COLOR_BGRA2GRAY), mon


def grab_full():
    """Colour (BGRA) screenshot of the whole primary monitor."""
    with MSS() as sct:
        return np.array(sct.grab(sct.monitors[1]))


def beep():
    try:
        import winsound
        winsound.Beep(1000, 300)
    except Exception:
        print("\a", end="", flush=True)


# ---------------- ad button templates ----------------
def read_template(path):
    """Load a PNG. Returns (gray, mask) where mask is None if there is no transparency."""
    img = cv2.imread(path, cv2.IMREAD_UNCHANGED)
    if img is None:
        return None
    if img.ndim == 2:
        return img, None
    if img.shape[2] == 4:
        alpha = img[:, :, 3]
        gray = cv2.cvtColor(img[:, :, :3], cv2.COLOR_BGR2GRAY)
        if alpha.min() >= ALPHA_CUTOFF:
            return gray, None
        mask = (alpha >= ALPHA_CUTOFF).astype(np.uint8) * 255
        if cv2.countNonZero(mask) < MIN_MASK_PIXELS:
            print(f"[warn] {os.path.basename(path)}: too little left after background "
                  f"removal, skipped")
            return None
        return gray, mask
    return cv2.cvtColor(img[:, :, :3], cv2.COLOR_BGR2GRAY), None


def load_templates():
    global templates
    loaded = []
    for path in sorted(glob.glob(os.path.join(TEMPLATE_DIR, "*.png"))):
        result = read_template(path)
        if result is not None:
            loaded.append((os.path.basename(path), result[0], result[1]))
    with lock:
        templates = loaded
    masked = sum(1 for _, _, m in loaded if m is not None)
    print(f"[info] {len(loaded)} templates loaded ({masked} with transparent background)")


def match(gray, tpl, mask):
    """Return (best_score, top_left_location)."""
    if mask is None:
        res = cv2.matchTemplate(gray, tpl, cv2.TM_CCOEFF_NORMED)
    else:
        res = cv2.matchTemplate(gray, tpl, cv2.TM_CCOEFF_NORMED, mask=mask)
        res = np.nan_to_num(res, nan=0.0, posinf=0.0, neginf=0.0)
        res = np.clip(res, -1.0, 1.0)
    _, best, _, loc = cv2.minMaxLoc(res)
    return best, loc


def save_preview():
    gray, mon = grab()
    path = os.path.join(BASE_DIR, "scan_preview.png")
    cv2.imwrite(path, gray)
    print(f"[info] saved scan_preview.png ({gray.shape[1]}x{gray.shape[0]}) - "
          f" ")


def save_template(size):
    pos = pyautogui.position()
    gray, mon = grab()
    H, W = gray.shape
    cx = int(pos.x * SCALE) - mon["left"]
    cy = int(pos.y * SCALE) - mon["top"]
    if cx < 0 or cy < 0 or cx >= W or cy >= H:
        print("[warn] cursor is outside the scan area, try again")
        return

    # shrink the crop so it never reaches past the scan area (keeps window edges out)
    w, h = size
    hw = min(w // 2, cx, W - cx)
    hh = min(h // 2, cy, H - cy)
    if hw < MIN_HALF_SIZE or hh < MIN_HALF_SIZE:
        print("[warn] button is too close to the edge of the scan area, try again")
        return
    if hw < w // 2 or hh < h // 2:
        print(f"[info] near an edge, template shrunk to {hw * 2}x{hh * 2}")
    crop = gray[cy - hh:cy + hh, cx - hw:cx + hw]

    with lock:
        existing = list(templates)
    for name, t, m in existing:
        if t.shape == crop.shape and m is None:
            score = cv2.matchTemplate(crop, t, cv2.TM_CCOEFF_NORMED).max()
            if score >= DUPLICATE_THRESHOLD:
                print(f"[info] already known ({name}), skipped")
                return

    name = f"tpl_{int(time.time() * 1000)}.png"
    cv2.imwrite(os.path.join(TEMPLATE_DIR, name), crop)
    load_templates()


def find_and_click_ad():
    """Find every visible skip button and click the HIGHEST one on screen."""
    global clicks_this_ad, total_clicks
    with lock:
        current = list(templates)
    if not current:
        return False
    gray, mon = grab()
    hits = []
    for name, t, m in current:
        if t.shape[0] > gray.shape[0] or t.shape[1] > gray.shape[1]:
            continue
        best, loc = match(gray, t, m)
        if best >= MATCH_THRESHOLD:
            h, w = t.shape
            cx = loc[0] + w / 2
            cy = loc[1] + h / 2
            priority = 0 if name.lower().startswith(PRIORITY_PREFIX) else 1
            # sort: priority templates first, then smallest y (= highest on screen)
            hits.append((priority, cy, -best, name, cx, best))
    if not hits:
        return False

    hits.sort()
    _, cy, _, name, cx, best = hits[0]
    px = (mon["left"] + cx) / SCALE
    py = (mon["top"] + cy) / SCALE
    pyautogui.click(px, py)
    clicks_this_ad += 1
    total_clicks += 1
    extra = f" (chose highest of {len(hits)} matches)" if len(hits) > 1 else ""
    print(f"[click] {name} score {best:.2f} at {int(px)},{int(py)}{extra}")
    return True


# ---------------- captcha / puzzle ad detection ----------------
def prep_small(gray):
    """Shrink + blur so comparisons are fast and ignore tiny differences."""
    h, w = gray.shape
    scale = CAPTCHA_COMPARE_WIDTH / w
    small = cv2.resize(gray, (CAPTCHA_COMPARE_WIDTH, max(8, int(h * scale))),
                       interpolation=cv2.INTER_AREA)
    return cv2.GaussianBlur(small, (3, 3), 0)


def prepare_captchas():
    """Crop the full-screen screenshots to the current scan area and shrink them."""
    global captchas
    with lock:
        raw = list(captcha_raw)
    with MSS() as sct:
        m1 = sct.monitors[1]
    prepared = []
    for name, img in raw:
        if img.shape != (m1["height"], m1["width"]):
            img = cv2.resize(img, (m1["width"], m1["height"]), interpolation=cv2.INTER_AREA)
        if region:
            x1 = region["left"] - m1["left"]
            y1 = region["top"] - m1["top"]
            x2, y2 = x1 + region["width"], y1 + region["height"]
            if x1 < 0 or y1 < 0 or x2 > img.shape[1] or y2 > img.shape[0]:
                print(f"[warn] {name}: scan area is outside the primary monitor, skipped")
                continue
            img = img[y1:y2, x1:x2]
        prepared.append((name, prep_small(img)))
    with lock:
        captchas = prepared


def load_captchas():
    global captcha_raw
    paths = []
    for ext in ("png", "jpg", "jpeg", "bmp"):
        paths += glob.glob(os.path.join(CAPTCHA_DIR, f"*.{ext}"))
    raw = []
    for path in sorted(set(paths)):
        img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if img is not None:
            raw.append((os.path.basename(path), img))
    with lock:
        captcha_raw = raw
    prepare_captchas()
    print(f"[info] {len(raw)} captcha screenshots loaded")


def save_captcha_shot():
    img = cv2.cvtColor(grab_full(), cv2.COLOR_BGRA2BGR)
    name = f"cap_{int(time.time() * 1000)}.png"
    cv2.imwrite(os.path.join(CAPTCHA_DIR, name), img)
    print(f"[info] saved full-screen captcha screenshot {name}")
    load_captchas()


def best_captcha_match():
    """Return (name, score) of the closest captcha screenshot, or (None, 0)."""
    with lock:
        refs = list(captchas)
    if not refs:
        return None, 0.0
    gray, _ = grab()
    small = prep_small(gray)
    best_name, best = None, 0.0
    for name, ref in refs:
        if ref.shape != small.shape:
            continue
        res = cv2.matchTemplate(small, ref, cv2.TM_CCOEFF_NORMED)
        score = float(np.nan_to_num(res[0][0], nan=0.0))
        if score > best:
            best, best_name = score, name
    return best_name, best


def run_captcha_script():
    script = os.path.join(BASE_DIR, "captcha.py")
    if not os.path.exists(script):
        print("[CAPTCHA] captcha.py not found next to ad_skipper.py")
        return
    print("[CAPTCHA] running captcha.py ...")
    try:
        subprocess.run([sys.executable, script, "auto"], cwd=BASE_DIR,
                       timeout=CAPTCHA_SCRIPT_TIMEOUT)
    except subprocess.TimeoutExpired:
        print("[CAPTCHA] captcha.py timed out")
    except Exception as e:
        print(f"[error] could not run captcha.py: {e}")


def handle_captcha(name, score):
    stop_ad_mode("captcha detected")
    stop_requested.clear()
    print("=" * 56)
    print(f"[CAPTCHA] DETECTED ({name}, score {score:.2f}) - ad mode stopped")
    print("=" * 56)
    run_captcha_script()

    # wait until the puzzle is gone (replay may have solved it, or you do it by hand)
    waited_from = time.time()
    last_alert = 0.0
    clear_checks = 0
    while not quit_flag.is_set() and not stop_requested.is_set():
        _, s = best_captcha_match()
        if s < CAPTCHA_THRESHOLD:
            clear_checks += 1
            if clear_checks >= 2:         # gone on two checks in a row
                print("[CAPTCHA] cleared - resuming ad mode")
                start_ad_mode()
                return
        else:
            clear_checks = 0
            if time.time() - last_alert >= 5:
                print(f"[CAPTCHA] still on screen - please finish it by hand "
                      f"({KEY_STOP} to stop waiting)")
                beep()
                last_alert = time.time()
        if CAPTCHA_WAIT_TIMEOUT and time.time() - waited_from > CAPTCHA_WAIT_TIMEOUT:
            print("[CAPTCHA] gave up waiting - staying idle")
            return
        time.sleep(1.0)
    print("[CAPTCHA] stopped waiting - staying idle")


# ---------------- ad mode control ----------------
def start_ad_mode():
    global ad_started_at, clicks_this_ad
    stop_requested.clear()
    if not ad_mode.is_set():
        ad_started_at = time.time()
        clicks_this_ad = 0
        ad_mode.set()
        print("[ad mode] STARTED - hunting for skip buttons")


def stop_ad_mode(reason="signal"):
    if ad_mode.is_set():
        ad_mode.clear()
        print(f"[ad mode] STOPPED ({reason}) - {clicks_this_ad} clicks this ad")


def request_stop(reason="signal"):
    """A macro / hotkey asked us to stop (also cancels any captcha wait)."""
    stop_requested.set()
    stop_ad_mode(reason)


def handle_command(cmd):
    cmd = cmd.strip().lower()
    if cmd == "start":
        start_ad_mode()
    elif cmd == "stop":
        request_stop()
    elif cmd == "toggle":
        request_stop() if ad_mode.is_set() else start_ad_mode()
    elif cmd == "quit":
        quit_flag.set()
    return (f"{'AD MODE' if ad_mode.is_set() else 'IDLE'} | "
            f"templates={len(templates)} | captchas={len(captchas)} | "
            f"total clicks={total_clicks}")


def udp_listener():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind((CONTROL_HOST, CONTROL_PORT))
    except OSError:
        print(f"[error] port {CONTROL_PORT} busy - is another copy already running?")
        quit_flag.set()
        return
    s.settimeout(0.5)
    while not quit_flag.is_set():
        try:
            data, addr = s.recvfrom(1024)
        except socket.timeout:
            continue
        reply = handle_command(data.decode(errors="ignore"))
        try:
            s.sendto(reply.encode(), addr)
        except OSError:
            pass
    s.close()


def on_press(key):
    global region
    try:
        ch = getattr(key, "char", None)   # number-row keys arrive as characters
        if ch is None:
            return
        if ch == KEY_SAVE_SMALL:
            save_template(SMALL_SIZE)
        elif ch == KEY_SAVE_WIDE:
            save_template(WIDE_SIZE)
        elif ch == KEY_PREVIEW:
            save_preview()
        elif ch == KEY_SET_REGION:
            pos = pyautogui.position()
            region_points.append((int(pos.x * SCALE), int(pos.y * SCALE)))
            if len(region_points) == 2:
                (x1, y1), (x2, y2) = region_points
                left, right = min(x1, x2) + EDGE_MARGIN, max(x1, x2) - EDGE_MARGIN
                top, bottom = min(y1, y2) + EDGE_MARGIN, max(y1, y2) - EDGE_MARGIN
                region_points.clear()
                if right - left < 60 or bottom - top < 60:
                    print("[warn] area too small after trimming edges, try again")
                else:
                    region = {"left": left, "top": top,
                              "width": right - left, "height": bottom - top}
                    print(f"[info] scan region set (trimmed {EDGE_MARGIN}px): {region}")
                    print(f"[info] press {KEY_PREVIEW} to check scan_preview.png "
                          f"has no window edges")
                    prepare_captchas()
            else:
                print(f"[info] top-left set, now hover bottom-right and press {KEY_SET_REGION}")
        elif ch == KEY_CAPTCHA_SHOT:
            save_captcha_shot()
        elif ch == KEY_START:
            start_ad_mode()
        elif ch == KEY_STOP:
            request_stop("hotkey")
        elif ch == KEY_QUIT:
            quit_flag.set()
            return False
    except Exception as e:
        print(f"[error] {e}")


def main():
    load_templates()
    load_captchas()
    print(__doc__)
    threading.Thread(target=udp_listener, daemon=True).start()
    listener = keyboard.Listener(on_press=on_press)
    listener.start()
    print("[ready] idle - waiting for a start signal")

    last_captcha_check = 0.0
    try:
        while not quit_flag.is_set():
            if not ad_mode.is_set():
                time.sleep(0.1)          # idle: no screenshots, near-zero CPU
                continue

            if AD_TIMEOUT and time.time() - ad_started_at > AD_TIMEOUT:
                stop_ad_mode("timeout")
                continue

            if captchas and time.time() - last_captcha_check >= CAPTCHA_CHECK_INTERVAL:
                last_captcha_check = time.time()
                name, score = best_captcha_match()
                if CAPTCHA_DEBUG:
                    print(f"[captcha?] best score {score:.2f} ({name})")
                if score >= CAPTCHA_THRESHOLD:
                    handle_captcha(name, score)
                    continue

            if find_and_click_ad():
                time.sleep(CLICK_COOLDOWN)   # ads often chain: keep going, don't stop
            else:
                time.sleep(SCAN_INTERVAL)
    except pyautogui.FailSafeException:
        print("[stop] failsafe triggered (mouse in corner)")
    finally:
        listener.stop()
        quit_flag.set()
        print("[bye]")


if __name__ == "__main__":
    main()
