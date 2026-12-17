"""
CYD Anim Maker - turn videos into .cyda animations for the Cheap Yellow Display.

.cyda file format (all little-endian):
  offset 0  : 4 bytes  magic "CYDA"
  offset 4  : uint16   version (1)
  offset 6  : uint16   width
  offset 8  : uint16   height
  offset 10 : uint16   fps * 100
  offset 12 : uint32   frame count
  offset 16 : uint32   largest frame size in bytes
  offset 20 : uint16   audio sample rate (version 2, 0 = no sound)
  offset 22 : uint8    audio format (1 = 8-bit unsigned mono PCM)
  offset 23 : 9 bytes  reserved (zero)
  then for each frame:
    version 1: uint32 jpeg length, jpeg bytes
    version 2: uint32 jpeg length, uint32 audio length, jpeg bytes, audio bytes for this frame

Run without arguments for the GUI, or use the command line:
  python cyd_anim_maker.py input.mp4 -o out.cyda --fps 15 --quality 70
"""

import argparse
import http.client
import io
import json
import os
import socket
import struct
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import sys
import threading
import time

try:
    import cv2
    import numpy as np
    from PIL import Image, ImageOps
except ImportError:
    print("Missing libraries. Run:  pip install -r requirements.txt")
    sys.exit(1)

MAGIC = b"CYDA"
VERSION = 1
HEADER_SIZE = 32
AUDIO_RATES = [8000, 11025, 16000, 22050]

SIZES = {
    "320x240 Landscape": (320, 240),
    "240x320 Portrait": (240, 320),
    "160x120 Small": (160, 120),
}
FIT_MODES = ["fill (crop)", "fit (black bars)", "stretch"]
ROTATIONS = {"0°": 0, "90° CW": 90, "180°": 180, "90° CCW": 270}
IMAGE_TYPES = "*.jpg *.jpeg *.png *.bmp *.gif *.webp *.tif *.tiff *.heic"
DISCOVERY_PORT = 4210
HOSTNAME = "cyd-anim"
SETUP_IP = "192.168.4.1"   # the CYD's own setup WiFi "CYD-Anim"
CFG_PATH = os.path.join(os.path.expanduser("~"), ".cyd_anim_maker.json")


def load_cfg():
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_cfg(cfg):
    try:
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
    except OSError:
        pass


# ---------------------------------------------------------------- conversion
def rotate_frame(img, rotate):
    if rotate == 90:
        return img.transpose(Image.ROTATE_270)  # PIL rotates counter-clockwise
    if rotate == 180:
        return img.transpose(Image.ROTATE_180)
    if rotate == 270:
        return img.transpose(Image.ROTATE_90)
    return img


def resize_frame(img, w, h, mode):
    """img: PIL RGB image -> PIL RGB image of exactly w x h."""
    sw, sh = img.size
    if mode.startswith("stretch"):
        return img.resize((w, h), Image.LANCZOS)
    if mode.startswith("fill"):
        scale = max(w / sw, h / sh)
        nw, nh = max(w, round(sw * scale)), max(h, round(sh * scale))
        img = img.resize((nw, nh), Image.LANCZOS)
        left, top = (nw - w) // 2, (nh - h) // 2
        return img.crop((left, top, left + w, top + h))
    scale = min(w / sw, h / sh)
    nw, nh = max(1, round(sw * scale)), max(1, round(sh * scale))
    img = img.resize((nw, nh), Image.LANCZOS)
    canvas = Image.new("RGB", (w, h), (0, 0, 0))
    canvas.paste(img, ((w - nw) // 2, (h - nh) // 2))
    return canvas


def prepare_frame(img, w, h, mode, rotate):
    return resize_frame(rotate_frame(img, rotate), w, h, mode)


def prepare_frame_np(bgr, w, h, mode, rotate):
    """Fast version of prepare_frame for video frames (OpenCV BGR array in, PIL RGB image out).
    Resizes first and rotates the small result, so the big frame is touched only once."""
    tw, th = (h, w) if rotate in (90, 270) else (w, h)
    sh, sw = bgr.shape[:2]

    def rs(img, nw, nh):
        shrink = nw < img.shape[1] or nh < img.shape[0]
        return cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA if shrink else cv2.INTER_CUBIC)

    if mode.startswith("stretch"):
        out = rs(bgr, tw, th)
    elif mode.startswith("fill"):
        sc = max(tw / sw, th / sh)
        nw, nh = max(tw, round(sw * sc)), max(th, round(sh * sc))
        big = rs(bgr, nw, nh)
        x, y = (nw - tw) // 2, (nh - th) // 2
        out = big[y:y + th, x:x + tw]
    else:
        sc = min(tw / sw, th / sh)
        nw, nh = max(1, round(sw * sc)), max(1, round(sh * sc))
        out = np.zeros((th, tw, 3), np.uint8)
        x, y = (tw - nw) // 2, (th - nh) // 2
        out[y:y + nh, x:x + nw] = rs(bgr, nw, nh)
    if rotate == 90:
        out = cv2.rotate(out, cv2.ROTATE_90_CLOCKWISE)
    elif rotate == 180:
        out = cv2.rotate(out, cv2.ROTATE_180)
    elif rotate == 270:
        out = cv2.rotate(out, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return Image.fromarray(cv2.cvtColor(out, cv2.COLOR_BGR2RGB))


def encode_jpeg(img, quality):
    buf = io.BytesIO()
    # baseline (non-progressive), 4:2:0 - what the ESP32 JPEG decoder likes best
    img.save(buf, "JPEG", quality=quality, optimize=True, progressive=False, subsampling=2)
    return buf.getvalue()


def extract_audio(src, start=0.0, duration=0.0, rate=16000):
    """The video's sound as 8-bit unsigned mono PCM bytes, or None if it has no sound."""
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return None
    cmd = [exe, "-v", "error", "-ss", f"{start:.3f}"] + (["-t", f"{duration:.3f}"] if duration > 0 else []) + \
          ["-i", src, "-vn", "-ac", "1", "-ar", str(rate), "-f", "u8", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=900,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    if not r.stdout:
        return None
    # boost quiet sound for the CYD's small speaker (max 4x, never clipping)
    pcm = np.frombuffer(r.stdout, np.uint8).astype(np.int16) - 128
    peak = int(np.abs(pcm).max()) or 1
    gain = min(4.0, 120.0 / peak)
    if gain > 1.05:
        pcm = np.clip(np.round(pcm * gain), -128, 127).astype(np.int16)
    return (pcm + 128).astype(np.uint8).tobytes()


def convert(src, dst, width=320, height=240, fps=15.0, quality=70, mode="fill (crop)",
            start=0.0, duration=0.0, progress=None, cancel=None, rotate=0, sound=True, audio_rate=16000):
    """Convert one video. progress(done_frames, total_frames, preview_img, frame_bytes)."""
    audio = extract_audio(src, start, duration, audio_rate) if sound else None
    cap = cv2.VideoCapture(src)
    if not cap.isOpened():
        raise RuntimeError(f"Could not open video: {src}")

    src_fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    if src_fps <= 0 or src_fps > 240:
        src_fps = 30.0
    src_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    src_len = src_frames / src_fps if src_frames > 0 else 0

    end = start + duration if duration > 0 else (src_len if src_len > 0 else float("inf"))
    if src_len > 0:
        end = min(end, src_len)
    total_est = int((end - start) * fps) if end != float("inf") else 0

    if start > 0:
        cap.set(cv2.CAP_PROP_POS_MSEC, start * 1000.0)

    tmp = dst + ".part"
    count = 0
    biggest = 0
    total_bytes = 0
    next_t = start
    step = 1.0 / fps
    src_index = 0
    first_ts = None

    # Decoding happens here; resizing + JPEG encoding run on all CPU cores at once
    # (OpenCV and Pillow release Python's lock while they work). Results are written in order.
    from collections import deque
    from concurrent.futures import ThreadPoolExecutor
    workers = max(2, (os.cpu_count() or 4) - 1)
    queue = deque()

    def work(frame):
        img = prepare_frame_np(frame, width, height, mode, rotate)
        return img, encode_jpeg(img, quality)

    with open(tmp, "wb") as f, ThreadPoolExecutor(workers) as pool:
        f.write(b"\0" * HEADER_SIZE)  # placeholder, rewritten at the end

        def write_out(img, data, reps):
            nonlocal count, total_bytes, biggest
            for _ in range(reps):  # several times if target fps > source fps
                if audio:
                    a0, a1 = round(count * audio_rate / fps), round((count + 1) * audio_rate / fps)
                    chunk = audio[a0:a1].ljust(a1 - a0, b"\x80")  # pad with silence
                    f.write(struct.pack("<II", len(data), len(chunk)))
                    f.write(data)
                    f.write(chunk)
                    total_bytes += len(chunk) + 4
                else:
                    f.write(struct.pack("<I", len(data)))
                    f.write(data)
                count += 1
                total_bytes += len(data) + 4
                biggest = max(biggest, len(data))
                if progress:
                    progress(count, total_est, img, len(data))

        while True:
            if cancel is not None and cancel.is_set():
                break
            if not cap.grab():  # decode only; colours are converted later, and only if kept
                break
            pos_ms = cap.get(cv2.CAP_PROP_POS_MSEC)
            ts = pos_ms / 1000.0 if pos_ms and pos_ms > 0 else start + src_index / src_fps
            if first_ts is None:
                first_ts = ts
                if ts > next_t:
                    next_t = ts
            src_index += 1
            if ts >= end:
                break
            reps = 0
            while next_t <= ts + 1e-6:
                reps += 1
                next_t += step
            if not reps:
                continue  # drop this source frame
            ok, frame = cap.retrieve()
            if not ok:
                break
            queue.append((pool.submit(work, frame), reps))
            while len(queue) > workers * 3 or (queue and queue[0][0].done()):
                fut, r = queue.popleft()
                write_out(*fut.result(), r)
        while queue:
            fut, r = queue.popleft()
            if cancel is None or not cancel.is_set():
                write_out(*fut.result(), r)

        f.seek(0)
        f.write(struct.pack("<4sHHHHII", MAGIC, 2 if audio else VERSION, width, height,
                            int(round(fps * 100)), count, biggest))
        f.write(struct.pack("<HB", audio_rate if audio else 0, 1 if audio else 0))
        f.write(b"\0" * (HEADER_SIZE - 23))

    cap.release()
    if count == 0 or (cancel is not None and cancel.is_set()):
        os.remove(tmp)
        if count == 0 and not (cancel is not None and cancel.is_set()):
            raise RuntimeError("No frames were written (check start time / video file).")
        return None
    if os.path.exists(dst):
        os.remove(dst)
    os.rename(tmp, dst)
    return {"frames": count, "bytes": total_bytes + HEADER_SIZE, "biggest": biggest,
            "seconds": count / fps, "sound": bool(audio)}


def load_photo(path):
    img = Image.open(path)
    img = ImageOps.exif_transpose(img)  # respect the phone's rotation flag
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")  # transparent parts become black, like on the CYD
        bg = Image.new("RGB", rgba.size, (0, 0, 0))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    return img.convert("RGB")


def write_cyda(dst, width, height, fps, jpegs):
    biggest = max(len(j) for j in jpegs)
    with open(dst + ".part", "wb") as f:
        f.write(struct.pack("<4sHHHHII", MAGIC, VERSION, width, height, max(1, int(round(fps * 100))),
                            len(jpegs), biggest))
        f.write(b"\0" * (HEADER_SIZE - 20))
        for j in jpegs:
            f.write(struct.pack("<I", len(j)))
            f.write(j)
    if os.path.exists(dst):
        os.remove(dst)
    os.rename(dst + ".part", dst)


def convert_photos(paths, dst, width=320, height=240, hold=5.0, quality=80, mode="fit (black bars)", rotate=0,
                   progress=None, cancel=None):
    """Make a slideshow .cyda: one frame per photo, each shown for `hold` seconds."""
    hold = max(1.0, min(100.0, float(hold)))
    jpegs = []
    for n, path in enumerate(paths, 1):
        if cancel is not None and cancel.is_set():
            return None
        img = prepare_frame(load_photo(path), width, height, mode, rotate)
        data = encode_jpeg(img, quality)
        jpegs.append(data)
        if progress:
            progress(n, len(paths), img, len(data))
    if not jpegs:
        raise RuntimeError("No photos.")
    write_cyda(dst, width, height, 1.0 / hold, jpegs)
    total = sum(len(j) + 4 for j in jpegs) + HEADER_SIZE
    return {"frames": len(jpegs), "bytes": total, "biggest": max(map(len, jpegs)), "seconds": len(jpegs) * hold}


def photo_to_jpeg(path, quality=85):
    """Any image -> small baseline JPEG the CYD can show directly (fits 320x240 or 240x320)."""
    img = load_photo(path)
    box = (320, 240) if img.width >= img.height else (240, 320)
    img.thumbnail(box, Image.LANCZOS)
    return encode_jpeg(img, quality)


# ---------------------------------------------------------------- CYD over WiFi
def discover(timeout=1.5, extra_targets=()):
    """Find CYDs on the local network. Returns {ip: name}."""
    targets = {"255.255.255.255", *extra_targets}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                targets.add(ip.rsplit(".", 1)[0] + ".255")
    except OSError:
        pass
    found = {}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind(("", 0))
        s.settimeout(0.25)
        for t in targets:
            try:
                s.sendto(b"CYDA_DISCOVER", (t, DISCOVERY_PORT))
            except OSError:
                pass
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, addr = s.recvfrom(256)
            except (socket.timeout, OSError):
                continue
            parts = data.decode(errors="ignore").split()
            if parts and parts[0] == "CYDA":
                found[addr[0]] = parts[1] if len(parts) > 1 else "cyd"
    finally:
        s.close()
    return found


def device_get(host, path, timeout=5):
    with urllib.request.urlopen(f"http://{host}{path}", timeout=timeout) as r:
        return r.read().decode(errors="ignore")


def device_info(host):
    return json.loads(device_get(host, "/info"))


def device_cmd(host, cmd, folder, name):
    return device_get(host, f"/{cmd}?dir={folder}&name={urllib.parse.quote(name)}")


def device_set_wifi(host, ssid, password):
    """Tell the CYD which WiFi to join. It restarts afterwards."""
    data = urllib.parse.urlencode({"ssid": ssid, "pass": password}).encode()
    with urllib.request.urlopen(urllib.request.Request(f"http://{host}/wifi", data=data), timeout=8) as r:
        return r.read().decode(errors="ignore")


def pc_hotspot():
    """(name, is_on) of this PC's Windows Mobile Hotspot, or ("", False)."""
    ps = ("$p=[Windows.Networking.Connectivity.NetworkInformation,Windows.Networking.Connectivity,"
          "ContentType=WindowsRuntime]::GetInternetConnectionProfile();"
          "$m=[Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager,"
          "Windows.Networking.NetworkOperators,ContentType=WindowsRuntime]::CreateFromConnectionProfile($p);"
          "$m.TetheringOperationalState; $m.GetCurrentAccessPointConfiguration().Ssid")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                             timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        lines = [x.strip() for x in out.splitlines() if x.strip()]
        return (lines[1], lines[0] == "On") if len(lines) >= 2 else ("", False)
    except (OSError, subprocess.SubprocessError):
        return "", False


def friendly_error(host, err, in_setup=False):
    text = str(getattr(err, "reason", err))
    if isinstance(err, (urllib.error.URLError, OSError, TimeoutError)):
        if host == SETUP_IP:
            return (f"Can't reach the CYD at {SETUP_IP}. That address only works while this PC is connected "
                    "to the WiFi \"CYD-Anim\" (Windows may have switched back to your normal WiFi)."
                    + ("" if in_setup else "\n\nEasier: click \"Set up CYD WiFi\" and put the CYD on your "
                                           "PC's hotspot."))
        return (f"Can't reach the CYD at {host} ({text}).\n\nThe PC and the CYD must be on the same WiFi. "
                "School/work WiFi like eduroam does not work: use your PC's Mobile Hotspot "
                "(\"Set up CYD WiFi\" button).")
    return text


def upload_bytes(host, name, data, folder="", progress=None, cancel=None):
    """Send one file to the CYD. folder: 'vid', 'photo' or '' (CYD decides by file type)."""
    boundary = "----cyda" + os.urandom(8).hex()
    head = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n").encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    conn = http.client.HTTPConnection(host, 80, timeout=60)
    try:
        conn.putrequest("POST", "/upload" + (f"?dir={folder}" if folder else ""))
        conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        conn.putheader("Content-Length", str(len(head) + len(data) + len(tail)))
        conn.endheaders()
        conn.send(head)
        step = 16384
        for off in range(0, len(data), step):
            if cancel is not None and cancel.is_set():
                return False
            conn.send(data[off:off + step])
            if progress:
                progress(min(len(data), off + step), len(data))
        conn.send(tail)
        resp = conn.getresponse()
        body = resp.read().decode(errors="ignore")
        if resp.status != 200:
            raise RuntimeError(body or f"HTTP {resp.status}")
        return True
    finally:
        conn.close()


def file_for_cyd(path):
    """Returns (name, bytes) ready to send: .cyda/.mjpeg as is, images as small baseline JPEGs."""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".cyda", ".mjpeg", ".mjpg"):
        with open(path, "rb") as f:
            return safe_name(path)[:-5] + ext, f.read()
    return safe_name(path)[:-5] + ".jpg", photo_to_jpeg(path)


def read_cyda(path):
    """Return (header dict, list of JPEG frames). header["audio"] holds the sound (8-bit PCM) or b""."""
    with open(path, "rb") as f:
        hdr = f.read(HEADER_SIZE)
        magic, ver, w, h, fps100, n, big = struct.unpack("<4sHHHHII", hdr[:20])
        if magic != MAGIC:
            raise RuntimeError("Not a .cyda file")
        rate = struct.unpack("<H", hdr[20:22])[0] if ver >= 2 else 0
        frames, audio = [], []
        for _ in range(n):
            if ver >= 2:
                ln, aln = struct.unpack("<II", f.read(8))
                frames.append(f.read(ln))
                audio.append(f.read(aln))
            else:
                ln = struct.unpack("<I", f.read(4))[0]
                frames.append(f.read(ln))
    return {"width": w, "height": h, "fps": fps100 / 100.0, "frames": n, "biggest": big, "version": ver,
            "audio_rate": rate, "audio": b"".join(audio)}, frames


def write_wav(path, pcm_u8, rate):
    import wave
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(1)  # 8-bit wav is unsigned, same as ours
        w.setframerate(rate)
        w.writeframes(pcm_u8)


def safe_name(path):
    """SD-card friendly file name (short, no spaces/odd chars)."""
    base = os.path.splitext(os.path.basename(path))[0]
    keep = "".join(c if c.isalnum() or c in "-_" else "_" for c in base)
    return (keep[:24] or "anim") + ".cyda"


def fmt_time(t):
    t = max(0.0, t)
    return f"{int(t // 60):02d}:{t % 60:05.2f}"


# ---------------------------------------------------------------------- GUI
BG = "#161616"        # window background / gaps
CARD = "#262626"      # panels
CARD2 = "#2e2e2e"     # inner boxes
FIELD = "#3a3a3a"     # inputs
BORDER = "#3c3c3c"
FG = "#dcdcdc"
DIM = "#8f8f8f"
ACCENT = "#35a7d6"
GREEN = "#55c86a"
RED = "#e0566b"
FONT = ("Segoe UI", 9)
BOLD = ("Segoe UI", 9, "bold")
SMALL = ("Segoe UI", 8)
TITLE = ("Segoe UI", 12, "bold")


def run_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    from PIL import ImageTk, ImageDraw

    root = tk.Tk()
    root.title("CYD Anim Maker")
    root.geometry("1240x760")
    root.minsize(1000, 620)
    root.configure(bg=BG)

    # ---------------------------------------------------------- theme
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", background=CARD, foreground=FG, fieldbackground=FIELD, bordercolor=BORDER,
                    lightcolor=CARD, darkcolor=CARD, troughcolor=CARD2, font=FONT, insertcolor=FG,
                    selectbackground=ACCENT, selectforeground="white", arrowcolor=FG)
    style.configure("TButton", background="#383838", bordercolor="#4a4a4a", lightcolor="#383838",
                    darkcolor="#383838", padding=(10, 3))
    style.map("TButton", background=[("disabled", "#2c2c2c"), ("pressed", "#505050"), ("active", "#454545")],
              foreground=[("disabled", "#666666")])
    style.configure("Accent.TButton", background="#2b6d8f", lightcolor="#2b6d8f", darkcolor="#2b6d8f",
                    bordercolor="#3a8ab3")
    style.map("Accent.TButton", background=[("disabled", "#2c2c2c"), ("active", "#337fa6")])
    style.configure("Small.TButton", padding=(6, 1))
    style.configure("TCheckbutton", background=CARD, indicatorbackground=FIELD, indicatorforeground="white",
                    indicatorrelief="flat", padding=2)
    style.map("TCheckbutton", background=[("active", CARD)], indicatorbackground=[("selected", ACCENT)])
    style.configure("TCombobox", background="#383838", fieldbackground=FIELD, padding=2)
    style.map("TCombobox", fieldbackground=[("readonly", FIELD)], foreground=[("readonly", FG)],
              selectbackground=[("readonly", FIELD)], selectforeground=[("readonly", FG)])
    style.configure("TSpinbox", background="#383838", fieldbackground=FIELD, padding=2)
    style.configure("TEntry", fieldbackground=FIELD, padding=2)
    style.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=FIELD, bordercolor=BORDER,
                    lightcolor=ACCENT, darkcolor=ACCENT)
    root.option_add("*TCombobox*Listbox.background", FIELD)
    root.option_add("*TCombobox*Listbox.foreground", FG)
    root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
    root.option_add("*TCombobox*Listbox.font", FONT)

    def dark_titlebar():
        try:
            import ctypes
            root.update()
            hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
            val = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(val), 4)
        except Exception:  # noqa: BLE001 - not Windows / old Windows
            pass

    def lbl(parent, text="", fg=FG, font=FONT, **kw):
        return tk.Label(parent, text=text, bg=parent["bg"], fg=fg, font=font, anchor="w", justify="left", **kw)

    def card(parent, **kw):
        return tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=BORDER, **kw)

    class Collapsible(tk.Frame):
        def __init__(self, parent, title, opened=True, indent=12):
            super().__init__(parent, bg=parent["bg"])
            self.title, self.opened, self.indent = title, opened, indent
            self.head = lbl(self, font=BOLD, cursor="hand2")
            self.head.pack(fill="x")
            self.body = tk.Frame(self, bg=parent["bg"])
            self.head.bind("<Button-1>", lambda e: self.toggle())
            self.refresh()

        def toggle(self):
            self.opened = not self.opened
            self.refresh()

        def refresh(self):
            self.head.configure(text=("▾  " if self.opened else "▸  ") + self.title)
            if self.opened:
                self.body.pack(fill="x", padx=(self.indent, 0), pady=(2, 6))
            else:
                self.body.pack_forget()

    # ---------------------------------------------------------- preview pane
    checker_cache = {}

    def checker(w, h):
        key = (w, h)
        if key not in checker_cache:
            yy, xx = np.indices((h, w))
            m = ((xx // 10 + yy // 10) % 2).astype(bool)
            arr = np.where(m[..., None], np.array([44, 44, 44], np.uint8), np.array([34, 34, 34], np.uint8))
            checker_cache.clear()
            checker_cache[key] = ImageTk.PhotoImage(Image.fromarray(arr.astype(np.uint8)))
        return checker_cache[key]

    class Pane:
        def __init__(self, parent, title, empty_text):
            self.c = tk.Canvas(parent, bg="#222222", highlightthickness=1, highlightbackground=BORDER)
            self.title, self.empty_text = title, empty_text
            self.img, self.overlay, self.photo, self.bg = None, "", None, None
            self.c.bind("<Configure>", lambda e: self.redraw())

        def set(self, img, overlay=""):
            self.img, self.overlay = img, overlay
            self.redraw()

        def redraw(self):
            c = self.c
            w, h = c.winfo_width(), c.winfo_height()
            if w < 8 or h < 8:
                return
            c.delete("all")
            self.bg = checker(w, h)
            c.create_image(0, 0, anchor="nw", image=self.bg)
            if self.img is not None:
                iw, ih = self.img.size
                zoom = zoom_var.get()
                if zoom == "Fit":
                    s = min((w - 16) / iw, (h - 30) / ih)
                else:
                    s = float(zoom.rstrip("x"))
                nw, nh = max(1, int(iw * s)), max(1, int(ih * s))
                resample = Image.BILINEAR if bilinear_var.get() else Image.NEAREST
                shown = self.img if (nw, nh) == (iw, ih) else self.img.resize((nw, nh), resample)
                self.photo = ImageTk.PhotoImage(shown)
                cx, cy = w // 2, h // 2 + 8
                c.create_image(cx, cy, image=self.photo)
                c.create_rectangle(cx - nw // 2 - 1, cy - nh // 2 - 1, cx + (nw + 1) // 2, cy + (nh + 1) // 2,
                                   outline="#555555")
            else:
                c.create_text(w // 2, h // 2, text=self.empty_text, fill=DIM, font=FONT)
            c.create_text(8, 6, anchor="nw", text=self.title, fill=DIM, font=SMALL)
            if self.overlay:
                c.create_text(w - 8, 6, anchor="ne", text=self.overlay, fill=FG, font=SMALL)

    # ---------------------------------------------------------- timeline
    class Timeline:
        TOP = 16

        def __init__(self, parent):
            self.c = tk.Canvas(parent, height=96, bg="#1d1d1d", highlightthickness=1, highlightbackground=BORDER,
                               cursor="hand2")
            self.sizes, self.total, self.fps, self.duration = [], 0, 15.0, 0.0
            self.seg, self.pos_frac, self.head = None, 0.0, None
            self.c.bind("<Configure>", lambda e: self.redraw())
            self.c.bind("<Button-1>", self.click)
            self.c.bind("<B1-Motion>", self.click)

        def click(self, e):
            w = max(1, self.c.winfo_width())
            app_seek(min(1.0, max(0.0, e.x / w)))

        def set_pos(self, frac):
            self.pos_frac = frac
            w, h = self.c.winfo_width(), self.c.winfo_height()
            x = int(frac * (w - 1))
            if self.head is not None:
                self.c.coords(self.head, x, self.TOP - 3, x, h)

        def redraw(self):
            c = self.c
            w, h = c.winfo_width(), c.winfo_height()
            if w < 10:
                return
            c.delete("all")
            top, base = self.TOP, h - 3
            n = max(self.total, len(self.sizes))
            dur = n / self.fps if n else self.duration
            c.create_rectangle(0, top, w, h, fill="#202428", outline="")
            if self.seg:
                x0, x1 = int(self.seg[0] * w), int(self.seg[1] * w)
                c.create_rectangle(x0, top, max(x0 + 2, x1), h, fill="#24343f", outline="")
                c.create_line(x0, top, x0, h, fill="#3f7fa0")
                c.create_line(x1, top, x1, h, fill="#3f7fa0")
            if dur > 0:
                step = next((s for s in (0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 1800) if dur / s <= 10), 3600)
                t = 0.0
                while t <= dur + 1e-6:
                    x = int(t / dur * (w - 1))
                    c.create_line(x, top - 4, x, top, fill="#777777")
                    label = f"{int(t // 60):02d}:{int(t % 60):02d}" + (f".{int(round(t * 10)) % 10}" if step < 1 else "")
                    c.create_text(x + 3, 1, anchor="nw", text=label,
                                  fill=DIM, font=("Segoe UI", 7))
                    t += step
            if self.sizes:
                mx = max(self.sizes) or 1
                avg = sum(self.sizes) / len(self.sizes)
                hh = base - top - 6
                ya = base - avg / mx * hh
                cols = w
                for col in range(cols):
                    i0 = int(col * n / cols)
                    i1 = max(i0 + 1, int((col + 1) * n / cols))
                    chunk = self.sizes[i0:i1]
                    if not chunk:
                        continue
                    v = max(chunk)
                    y = base - v / mx * hh
                    c.create_line(col, base, col, max(y, ya), fill=ACCENT)
                    if y < ya:
                        c.create_line(col, ya, col, y, fill=GREEN)
                    if v > 1.8 * avg:
                        c.create_line(col, top + 1, col, top + 5, fill=RED, width=2)
                c.create_line(0, ya, w, ya, fill="#5a6a72", dash=(2, 3))
            x = int(self.pos_frac * (w - 1))
            self.head = c.create_line(x, top - 3, x, h, fill="white", width=2)

    # ---------------------------------------------------------- state
    S = {
        "src": None, "cap": None, "src_fps": 30.0, "src_frames": 0, "src_dur": 0.0, "src_w": 0, "src_h": 0,
        "src_t": 0.0, "src_img": None,
        "cyda": None, "hdr": None, "frames": [], "cur": 0, "enc_start": 0.0,
        "playing": False, "play_job": None, "play_t0": 0.0, "play_i0": 0,
        "busy": False, "src_job": None, "est_job": None, "last_draw": 0.0,
        "photos": [], "kind": "vid",
    }
    cfg = load_cfg()
    cancel = threading.Event()

    zoom_var = tk.StringVar(value="Fit")
    bilinear_var = tk.BooleanVar(value=True)
    show_src_var = tk.BooleanVar(value=True)
    overlay_var = tk.BooleanVar(value=True)
    loop_var = tk.BooleanVar(value=True)
    size_var = tk.StringVar(value=list(SIZES)[0])
    fit_var = tk.StringVar(value=FIT_MODES[0])
    rot_var = tk.StringVar(value="0°")
    fps_var = tk.StringVar(value="15")
    q_var = tk.StringVar(value="70")
    start_var = tk.StringVar(value="0")
    len_var = tk.StringVar(value="0")
    downloads = os.path.join(os.path.expanduser("~"), "Downloads")
    saved_out = cfg.get("outdir", "")
    out_var = tk.StringVar(value=saved_out if saved_out and os.path.isdir(saved_out) else downloads)
    name_var = tk.StringVar(value="anim.cyda")
    hold_var = tk.StringVar(value="5")
    sound_var = tk.BooleanVar(value=True)
    arate_var = tk.StringVar(value="16000")
    host_var = tk.StringVar(value=cfg.get("host", ""))
    auto_up_var = tk.BooleanVar(value=cfg.get("auto_upload", False))
    updir_var = tk.StringVar(value="auto")

    # ---------------------------------------------------------- layout
    main = tk.Frame(root, bg=BG)
    main.pack(fill="both", expand=True, padx=8, pady=(8, 0))
    main.columnconfigure(0, weight=1)
    main.rowconfigure(0, weight=1)

    left = tk.Frame(main, bg=BG)
    left.grid(row=0, column=0, sticky="nsew")
    right = card(main, width=300)
    right.grid(row=0, column=1, sticky="ns", padx=(8, 0))
    right.grid_propagate(False)
    right.pack_propagate(False)

    # top card: mode + overview
    top = card(left)
    top.pack(fill="x")
    bar = tk.Frame(top, bg=CARD)
    bar.pack(fill="x", padx=10, pady=(8, 4))
    load_btn = ttk.Button(bar, text="Load Video")
    load_btn.pack(side="left")
    photos_btn = ttk.Button(bar, text="Load Photos")
    photos_btn.pack(side="left", padx=(6, 0))
    open_btn = ttk.Button(bar, text="Open CYDA")
    open_btn.pack(side="left", padx=6)

    ov = Collapsible(top, "Overview")
    ov.pack(fill="x", padx=10, pady=(2, 0))
    lbl(ov.body, "Source / Segment Summary", fg=DIM, font=BOLD).pack(fill="x")
    ov_line1 = lbl(ov.body, "No video loaded. Click Load Video to start.", font=BOLD)
    ov_line1.pack(fill="x")
    tk.Frame(ov.body, bg=BORDER, height=1).pack(fill="x", pady=4)
    ov_line2 = lbl(ov.body, "", fg=DIM)
    ov_line2.pack(fill="x")
    ov_line3 = lbl(ov.body, "", fg=DIM)
    ov_line3.pack(fill="x")
    fd = Collapsible(top, "Frame Details", opened=False)
    fd.pack(fill="x", padx=10, pady=(0, 6))
    fd_line = lbl(fd.body, "-", fg=DIM)
    fd_line.pack(fill="x")

    # playback card
    pb = card(left)
    pb.pack(fill="both", expand=True, pady=(8, 8))
    pbh = tk.Frame(pb, bg=CARD)
    pbh.pack(fill="x", padx=10, pady=(8, 4))
    lbl(pbh, "Encoded playback").pack(side="left")
    time_lbl = lbl(pbh, "00:00.00 / 00:00.00", fg=FG)
    time_lbl.pack(side="left", padx=12)
    open_folder_btn = ttk.Button(pbh, text="Open folder")
    open_folder_btn.pack(side="right")

    tl = Timeline(pb)
    tl.c.pack(fill="x", padx=10)

    tr = tk.Frame(pb, bg=CARD)
    tr.pack(fill="x", padx=10, pady=8)
    prev_btn = ttk.Button(tr, text="<", width=3, style="Small.TButton")
    prev_btn.pack(side="left")
    next_btn = ttk.Button(tr, text=">", width=3, style="Small.TButton")
    next_btn.pack(side="left", padx=4)
    play_btn = ttk.Button(tr, text="Play", style="Small.TButton")
    play_btn.pack(side="left", padx=(4, 0))
    stop_btn = ttk.Button(tr, text="Stop", style="Small.TButton")
    stop_btn.pack(side="left", padx=4)
    ttk.Checkbutton(tr, text="Loop", variable=loop_var).pack(side="left", padx=6)
    legend = lbl(tr, "bars = bytes per frame   ", fg=DIM, font=SMALL)
    legend.pack(side="right")
    for color, text in ((RED, "very big frame"), (GREEN, "above average")):
        lbl(tr, text + "    ", fg=DIM, font=SMALL).pack(side="right")
        tk.Label(tr, text="■", fg=color, bg=CARD, font=SMALL).pack(side="right")

    tk.Frame(pb, bg=BORDER, height=1).pack(fill="x", padx=10)

    tb = tk.Frame(pb, bg=CARD)
    tb.pack(fill="x", padx=10, pady=6)
    reset_btn = ttk.Button(tb, text="Reset View", style="Small.TButton")
    reset_btn.pack(side="left")
    lbl(tb, "  Preview").pack(side="left")
    zoom_cb = ttk.Combobox(tb, textvariable=zoom_var, values=["Fit", "1x", "2x", "3x"], width=5, state="readonly")
    zoom_cb.pack(side="left", padx=6)
    ttk.Checkbutton(tb, text="Show source", variable=show_src_var).pack(side="left", padx=6)
    ttk.Checkbutton(tb, text="Frame overlay", variable=overlay_var).pack(side="left", padx=6)
    ttk.Checkbutton(tb, text="Bilinear", variable=bilinear_var).pack(side="left", padx=6)

    panes = tk.Frame(pb, bg=CARD)
    panes.pack(fill="both", expand=True, padx=10, pady=(0, 10))
    panes.rowconfigure(0, weight=1)
    src_pane = Pane(panes, "Source", "Load a video to see the source")
    enc_pane = Pane(panes, "CYDA (what the CYD shows)", "Encode or open a .cyda file")

    def layout_panes(*_):
        src_pane.c.grid_forget()
        enc_pane.c.grid_forget()
        if show_src_var.get():
            panes.columnconfigure(0, weight=1, uniform="p")
            panes.columnconfigure(1, weight=1, uniform="p")
            src_pane.c.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
            enc_pane.c.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        else:
            panes.columnconfigure(0, weight=1, uniform="")
            panes.columnconfigure(1, weight=0, uniform="")
            enc_pane.c.grid(row=0, column=0, sticky="nsew")

    layout_panes()

    # status bar
    status = tk.Label(root, text="Ready.", bg=BG, fg=FG, font=FONT, anchor="w")
    status.pack(fill="x", padx=10, pady=4)

    # ---------------------------------------------------------- right panel
    rp = tk.Frame(right, bg=CARD)
    rp.pack(fill="both", expand=True, padx=10, pady=8)
    lbl(rp, "Render Settings", font=TITLE).pack(fill="x")
    lbl(rp, "Encode settings for the CYD player.", fg=DIM, font=SMALL).pack(fill="x", pady=(0, 8))

    tabs = tk.Frame(rp, bg=CARD2, padx=2, pady=2)
    tabs.pack(fill="x")
    tab_pages = {}
    tab_btns = {}

    def show_tab(name):
        for n, page in tab_pages.items():
            page.pack_forget()
            tab_btns[n].configure(bg="#4a4a4a" if n == name else CARD2, fg="white" if n == name else DIM)
        tab_pages[name].pack(fill="both", expand=True, pady=(8, 0))

    for n in ("Video", "File", "CYD"):
        b = tk.Label(tabs, text=n, bg=CARD2, fg=DIM, font=FONT, pady=4, cursor="hand2")
        b.pack(side="left", fill="x", expand=True)
        b.bind("<Button-1>", lambda e, n=n: show_tab(n))
        tab_btns[n] = b
        tab_pages[n] = tk.Frame(rp, bg=CARD)

    def form(section):
        f = tk.Frame(section.body, bg=CARD)
        f.pack(fill="x")
        f.columnconfigure(1, weight=1)
        return f

    def frow(f, r, label, widget=None, text=None):
        lbl(f, label, fg=DIM).grid(row=r, column=0, sticky="w", pady=3)
        if widget is None:
            widget = lbl(f, text or "")
        widget.grid(row=r, column=1, sticky="ew", pady=3, padx=(8, 0))
        return widget

    vt = tab_pages["Video"]
    s1 = Collapsible(vt, "Segment", indent=6)
    s1.pack(fill="x")
    f1 = form(s1)
    cur_lbl = frow(f1, 0, "Current frame", text="-")
    start_sp = frow(f1, 1, "Start (s)", ttk.Spinbox(f1, from_=0, to=99999, increment=1, textvariable=start_var))
    len_sp = frow(f1, 2, "Length (s)", ttk.Spinbox(f1, from_=0, to=99999, increment=1, textvariable=len_var))
    rate_box = tk.Frame(f1, bg=CARD)
    src_rate_lbl = lbl(rate_box, "src --  →", fg=FG)
    src_rate_lbl.pack(side="left")
    ttk.Spinbox(rate_box, from_=1, to=30, increment=1, textvariable=fps_var, width=5).pack(side="left", padx=(6, 0))
    lbl(rate_box, " fps", fg=DIM).pack(side="left")
    frow(f1, 3, "Frame rate", rate_box)
    frow(f1, 4, "Photo time (s)", ttk.Spinbox(f1, from_=1, to=100, increment=1, textvariable=hold_var))
    lbl(f1, "Length 0 = to the end. Photo time = per photo.", fg=DIM, font=SMALL).grid(row=5, column=0,
                                                                                      columnspan=2, sticky="w")

    s2 = Collapsible(vt, "Quality / Budget", indent=6)
    s2.pack(fill="x", pady=(6, 0))
    f2 = form(s2)
    frow(f2, 0, "JPEG quality", ttk.Spinbox(f2, from_=10, to=95, increment=5, textvariable=q_var))
    est_lbl = frow(f2, 1, "Estimate", text="-")
    est_lbl.configure(fg=FG, wraplength=170)
    lbl(f2, "12-20 fps and quality 60-75 play smoothly.", fg=DIM, font=SMALL).grid(row=2, column=0,
                                                                                   columnspan=2, sticky="w")
    ttk.Checkbutton(f2, text="Sound", variable=sound_var).grid(row=3, column=0, sticky="w", pady=(4, 0))
    arate_box = tk.Frame(f2, bg=CARD)
    ttk.Combobox(arate_box, textvariable=arate_var, values=[str(r) for r in AUDIO_RATES], state="readonly",
                 width=7).pack(side="left")
    lbl(arate_box, " Hz", fg=DIM).pack(side="left")
    arate_box.grid(row=3, column=1, sticky="w", padx=(8, 0), pady=(4, 0))

    s3 = Collapsible(vt, "Geometry", indent=6)
    s3.pack(fill="x", pady=(6, 0))
    f3 = form(s3)
    frow(f3, 0, "Target", ttk.Combobox(f3, textvariable=size_var, values=list(SIZES), state="readonly", width=16))
    frow(f3, 1, "Fit", ttk.Combobox(f3, textvariable=fit_var, values=FIT_MODES, state="readonly", width=16))
    frow(f3, 2, "Rotate", ttk.Combobox(f3, textvariable=rot_var, values=list(ROTATIONS), state="readonly",
                                       width=16))
    res_lbl = frow(f3, 3, "Encode res", text="-")

    ft = tab_pages["File"]
    s4 = Collapsible(ft, "Output", indent=6)
    s4.pack(fill="x")
    f4 = form(s4)
    outbox = tk.Frame(f4, bg=CARD)
    ttk.Entry(outbox, textvariable=out_var, width=14).pack(side="left", fill="x", expand=True)
    browse_btn = ttk.Button(outbox, text="...", width=3, style="Small.TButton")
    browse_btn.pack(side="left", padx=(4, 0))
    frow(f4, 0, "Folder", outbox)
    frow(f4, 1, "File name", ttk.Entry(f4, textvariable=name_var, width=14))
    lbl(f4, "Tip: pick your SD card as the folder.\nFiles go in the root of the card.", fg=DIM,
        font=SMALL).grid(row=2, column=0, columnspan=2, sticky="w", pady=(2, 0))
    s5 = Collapsible(ft, "Batch", indent=6)
    s5.pack(fill="x", pady=(6, 0))
    batch_btn = ttk.Button(s5.body, text="Batch convert videos...")
    batch_btn.pack(fill="x")
    lbl(s5.body, "Converts many videos with the Video\ntab settings into the output folder.", fg=DIM,
        font=SMALL).pack(fill="x", pady=(4, 0))
    dt = tab_pages["CYD"]
    s6 = Collapsible(dt, "Connection", indent=6)
    s6.pack(fill="x")
    f6 = form(s6)
    hostbox = tk.Frame(f6, bg=CARD)
    host_cb = ttk.Combobox(hostbox, textvariable=host_var, width=14)
    host_cb.pack(side="left", fill="x", expand=True)
    find_btn = ttk.Button(hostbox, text="Find", style="Small.TButton")
    find_btn.pack(side="left", padx=(4, 0))
    frow(f6, 0, "Device", hostbox)
    dev_lbl = frow(f6, 1, "Status", text="not connected")
    dev_lbl.configure(wraplength=170)
    wifi_btn = ttk.Button(f6, text="Set up CYD WiFi...")
    wifi_btn.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 0))

    s7 = Collapsible(dt, "Send", indent=6)
    s7.pack(fill="x", pady=(6, 0))
    f7 = form(s7)
    frow(f7, 0, "SD folder", ttk.Combobox(f7, textvariable=updir_var, values=["auto", "vid", "photo"],
                                          state="readonly", width=10))
    send_enc_btn = ttk.Button(f7, text="Send encoded file")
    send_enc_btn.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))
    send_files_btn = ttk.Button(f7, text="Send files / photos...")
    send_files_btn.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 0))
    ttk.Checkbutton(f7, text="Send automatically after encoding", variable=auto_up_var).grid(
        row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))

    s8 = Collapsible(dt, "On the CYD  (SD: anim/vid, anim/photo)", indent=6)
    s8.pack(fill="both", expand=True, pady=(6, 0))
    dev_list = tk.Listbox(s8.body, height=7, bg=CARD2, fg=FG, selectbackground=ACCENT, highlightthickness=1,
                          highlightbackground=BORDER, borderwidth=0, font=FONT, activestyle="none")
    dev_list.pack(fill="x")
    dl_btns = tk.Frame(s8.body, bg=CARD)
    dl_btns.pack(fill="x", pady=(4, 0))
    refresh_btn = ttk.Button(dl_btns, text="Refresh", style="Small.TButton")
    refresh_btn.pack(side="left")
    play_dev_btn = ttk.Button(dl_btns, text="Play", style="Small.TButton")
    play_dev_btn.pack(side="left", padx=4)
    del_dev_btn = ttk.Button(dl_btns, text="Delete", style="Small.TButton")
    del_dev_btn.pack(side="left")
    lbl(s8.body, "PC and CYD must be on the same WiFi.\nOn eduroam / school WiFi: use your PC's\n"
                 "Mobile Hotspot (Set up CYD WiFi).", fg=DIM, font=SMALL).pack(fill="x", pady=(6, 0))
    dev_files = []
    show_tab("Video")

    bottom = tk.Frame(right, bg=CARD)
    bottom.pack(side="bottom", fill="x", padx=10, pady=10)
    prog = ttk.Progressbar(bottom, mode="determinate")
    prog.pack(fill="x", pady=(0, 6))
    btn_row = tk.Frame(bottom, bg=CARD)
    btn_row.pack(fill="x")
    btn_row.columnconfigure(0, weight=1, uniform="b")
    btn_row.columnconfigure(1, weight=1, uniform="b")
    encode_btn = ttk.Button(btn_row, text="Encode Video", style="Accent.TButton")
    encode_btn.grid(row=0, column=0, sticky="ew", padx=(0, 3))
    clear_btn = ttk.Button(btn_row, text="Clear Encoded Video")
    clear_btn.grid(row=0, column=1, sticky="ew", padx=(3, 0))
    cancel_btn = ttk.Button(bottom, text="Cancel", state="disabled", command=cancel.set)
    cancel_btn.pack(fill="x", pady=(6, 0))
    # the bottom block must be packed before rp fills the rest
    rp.pack_forget()
    rp.pack(fill="both", expand=True, padx=10, pady=8)

    # ---------------------------------------------------------- logic
    def ui(fn, *a):
        root.after(0, lambda: fn(*a))

    def set_status(text):
        status.configure(text=text)

    def settings(quiet=False):
        try:
            w, h = SIZES[size_var.get()]
            return dict(w=w, h=h, fps=max(1.0, min(30.0, float(fps_var.get()))),
                        q=max(10, min(95, int(float(q_var.get())))), mode=fit_var.get(),
                        start=max(0.0, float(start_var.get() or 0)), dur=max(0.0, float(len_var.get() or 0)),
                        rotate=ROTATIONS.get(rot_var.get(), 0),
                        hold=max(1.0, min(100.0, float(hold_var.get() or 5))),
                        sound=sound_var.get(), arate=int(arate_var.get()))
        except ValueError:
            if not quiet:
                messagebox.showerror("CYD Anim Maker", "Please check the numbers in Render Settings.")
            return None

    def seg_range(st):
        end = st["start"] + st["dur"] if st["dur"] > 0 else S["src_dur"]
        return st["start"], min(end, S["src_dur"]) if S["src_dur"] else end

    def update_overview():
        st = settings(quiet=True)
        if S["src"]:
            ov_line1.configure(text=f"{os.path.basename(S['src'])}   {S['src_w']}x{S['src_h']}   "
                                    f"{S['src_fps']:.2f} fps   {S['src_frames']} frames   {fmt_time(S['src_dur'])}")
            if st:
                a, b = seg_range(st)
                n = max(0, int((b - a) * st["fps"]))
                ov_line2.configure(text=f"segment {fmt_time(a)} - {fmt_time(b)}  |  out {st['fps']:g} fps, "
                                        f"~{n} frames  |  {st['w']}x{st['h']} {st['mode']}  |  "
                                        f"rotate {rot_var.get()}")
                tl.seg = (a / S["src_dur"], b / S["src_dur"]) if S["src_dur"] and not S["frames"] else None
                tl.duration = S["src_dur"]
        elif S["photos"]:
            n = len(S["photos"])
            ov_line1.configure(text=f"{n} photo{'s' if n != 1 else ''}   first: {os.path.basename(S['photos'][0])}")
            if st:
                ov_line2.configure(text=f"slideshow: {n} x {st['hold']:g}s = {fmt_time(n * st['hold'])}  |  "
                                        f"{st['w']}x{st['h']} {st['mode']}  |  rotate {rot_var.get()}")
            tl.seg, tl.duration = None, n * (st["hold"] if st else 5)
        else:
            ov_line2.configure(text="")
        if S["frames"]:
            hdr = S["hdr"]
            total = sum(len(f) for f in S["frames"])
            ov_line3.configure(text=f"encoded {os.path.basename(S['cyda'])}: {hdr['width']}x{hdr['height']}, "
                                    f"{hdr['frames']} frames @ {hdr['fps']:g} fps, {total / 1024 / 1024:.2f} MB, "
                                    f"biggest frame {hdr['biggest'] / 1024:.1f} KB, "
                                    + (f"sound {hdr['audio_rate'] / 1000:g} kHz" if hdr["audio"] else "no sound"))
        else:
            ov_line3.configure(text="not encoded yet")
        if st:
            res_lbl.configure(text=f"{st['w']}x{st['h']}  |  {st['mode'].split()[0]}")
        src_rate_lbl.configure(text=f"src {S['src_fps']:.2f}  →" if S["src"] else "src --  →")

    def schedule_estimate(*_):
        update_overview()
        if not S["frames"]:
            tl.redraw()
        if S["est_job"]:
            root.after_cancel(S["est_job"])
        S["est_job"] = root.after(350, estimate)

    def estimate():
        S["est_job"] = None
        st = settings(quiet=True)
        if not st or S["src_img"] is None:
            est_lbl.configure(text="load a video first" if not S["src"] else "-")
            return
        img = prepare_frame(S["src_img"], st["w"], st["h"], st["mode"], st["rotate"])
        kb = len(encode_jpeg(img, st["q"])) / 1024
        if S["photos"]:
            n = len(S["photos"])
        else:
            a, b = seg_range(st)
            n = max(1, int((b - a) * st["fps"]))
        if st["sound"] and S["src"]:
            kb += st["arate"] / st["fps"] / 1024
        est_lbl.configure(text=f"~{kb:.1f} KB/frame" + (" + sound" if st["sound"] and S["src"] else "")
                               + f"\n~{kb * n / 1024:.1f} MB for {n} frames")
        if not S["frames"]:
            enc_pane.set(img, "preview of current frame" if overlay_var.get() else "")

    def grab_source(t):
        cap = S["cap"]
        if cap is None:
            return None
        cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, t) * 1000.0)
        ok, frame = cap.read()
        if not ok:
            return None
        return Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))

    def show_source(t):
        img = grab_source(t)
        if img is not None:
            S["src_img"], S["src_t"] = img, t
            src_pane.set(img, f"{fmt_time(t)}  {img.width}x{img.height}" if overlay_var.get() else "")

    def schedule_source(t, delay=120):
        if S["src_job"]:
            root.after_cancel(S["src_job"])
        S["src_job"] = root.after(delay, lambda: (S.__setitem__("src_job", None), show_source(t),
                                                  None if S["frames"] else estimate()))

    def show_frame(i, from_play=False):
        frames = S["frames"]
        if not frames:
            return
        i = max(0, min(len(frames) - 1, i))
        S["cur"] = i
        hdr = S["hdr"]
        data = frames[i]
        img = Image.open(io.BytesIO(data)).convert("RGB")
        t = i / hdr["fps"]
        enc_pane.set(img, f"#{i + 1}  {len(data) / 1024:.1f} KB" if overlay_var.get() else "")
        tl.set_pos(i / max(1, len(frames) - 1))
        time_lbl.configure(text=f"{fmt_time(t)} / {fmt_time(len(frames) / hdr['fps'])}")
        cur_lbl.configure(text=f"Frame {i + 1}/{len(frames)}")
        fd_line.configure(text=f"frame {i + 1} of {len(frames)}  |  {len(data)} bytes  |  t {fmt_time(t)}"
                               + (f"  |  source {fmt_time(S['enc_start'] + t)}" if S["src"] else ""))
        if S["src"] and show_src_var.get() and not from_play:
            schedule_source(S["enc_start"] + t)
        elif S["photos"] and S["kind"] == "photo" and i < len(S["photos"]):
            show_photo_src(i)

    def show_photo_src(i):
        try:
            img = load_photo(S["photos"][i])
        except Exception as e:  # noqa: BLE001
            set_status(f"Can't open {os.path.basename(S['photos'][i])}: {e}")
            return
        S["src_img"] = img
        src_pane.set(img, f"{os.path.basename(S['photos'][i])}  {img.width}x{img.height}"
                     if overlay_var.get() else "")

    def app_seek(frac):
        if S["frames"]:
            show_frame(round(frac * (len(S["frames"]) - 1)))
        elif S["photos"]:
            n = len(S["photos"])
            i = min(n - 1, int(frac * n))
            tl.set_pos(frac)
            cur_lbl.configure(text=f"Photo {i + 1}/{n}")
            fd_line.configure(text=f"photo {i + 1} of {n}: {S['photos'][i]}")
            show_photo_src(i)
            estimate()
        elif S["src"]:
            t = frac * S["src_dur"]
            tl.set_pos(frac)
            time_lbl.configure(text=f"{fmt_time(t)} / {fmt_time(S['src_dur'])}")
            cur_lbl.configure(text=f"Source {fmt_time(t)}")
            fd_line.configure(text=f"source time {fmt_time(t)}  (frame {int(t * S['src_fps']) + 1})")
            schedule_source(t, 60)

    def load_video(path=None):
        path = path or filedialog.askopenfilename(
            title="Choose a video",
            filetypes=[("Videos / GIFs", "*.mp4 *.mov *.avi *.mkv *.webm *.gif *.m4v *.wmv"), ("All files", "*.*")])
        if not path:
            return
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            messagebox.showerror("CYD Anim Maker", "Could not open that video.")
            return
        if S["cap"] is not None:
            S["cap"].release()
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        fps = 30.0 if fps <= 0 or fps > 240 else fps
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        S.update(photos=[], src=path, cap=cap, src_fps=fps, src_frames=n, src_dur=n / fps if n else 0.0,
                 src_w=int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), src_h=int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
        name_var.set(safe_name(path))
        if S["src_w"] < S["src_h"]:
            size_var.set("240x320 Portrait")
        stop()
        clear_encoded(quiet=True)
        show_source(0.0)
        app_seek(0.0)
        schedule_estimate()
        set_status(f"Loaded {os.path.basename(path)}: {S['src_w']}x{S['src_h']}, {S['src_frames']} frames, "
                   f"{fmt_time(S['src_dur'])}.")

    def load_photos():
        paths = filedialog.askopenfilenames(title="Choose photos",
                                            filetypes=[("Photos", IMAGE_TYPES), ("All files", "*.*")])
        if not paths:
            return
        if S["cap"] is not None:
            S["cap"].release()
        S.update(src=None, cap=None, src_dur=0.0, src_fps=0.0, src_frames=0, photos=list(paths))
        name_var.set("photos_" + safe_name(paths[0]))
        fit_var.set(FIT_MODES[1])
        stop()
        clear_encoded(quiet=True)
        show_photo_src(0)
        app_seek(0.0)
        schedule_estimate()
        set_status(f"Loaded {len(paths)} photo(s). Encode makes a slideshow; or send them as photos in the CYD tab.")

    def load_cyda(path, enc_start=0.0):
        try:
            hdr, frames = read_cyda(path)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("CYD Anim Maker", str(e))
            return
        stop()
        S.update(cyda=path, hdr=hdr, frames=frames, cur=0, enc_start=enc_start,
                 kind="photo" if hdr["fps"] < 1 else "vid")
        tl.sizes, tl.total, tl.fps, tl.seg = [len(f) for f in frames], len(frames), hdr["fps"], None
        tl.redraw()
        update_overview()
        show_frame(0)
        total = sum(len(f) for f in frames)
        set_status(f"Opened {os.path.basename(path)}: {len(frames)} frames, {total / 1024:.1f} KiB total stream.")

    def open_cyda():
        path = filedialog.askopenfilename(title="Open .cyda", filetypes=[("CYD animation", "*.cyda")])
        if path:
            load_cyda(path)

    def clear_encoded(quiet=False):
        stop()
        S.update(cyda=None, hdr=None, frames=[], cur=0)
        tl.sizes, tl.total = [], 0
        tl.fps = S["src_fps"]
        enc_pane.set(None)
        update_overview()
        tl.redraw()
        if not quiet:
            set_status("Cleared the encoded video.")
            estimate()

    # playback
    def play():
        if not S["frames"]:
            set_status("Encode a video or open a .cyda file first.")
            return
        if S["playing"]:
            return
        if S["cur"] >= len(S["frames"]) - 1:
            S["cur"] = 0
        S.update(playing=True, play_t0=time.perf_counter(), play_i0=S["cur"])
        play_btn.configure(text="Pause")
        start_sound(S["cur"])
        tick()

    def start_sound(i):
        hdr = S["hdr"]
        if not hdr or not hdr.get("audio"):
            return
        try:
            import tempfile
            import winsound
            rate = hdr["audio_rate"]
            path = os.path.join(tempfile.gettempdir(), "cyd_anim_preview.wav")
            winsound.PlaySound(None, 0)
            write_wav(path, hdr["audio"][round(i * rate / hdr["fps"]):], rate)
            winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        except Exception:  # noqa: BLE001 - preview sound is a nice-to-have
            pass

    def stop_sound():
        try:
            import winsound
            winsound.PlaySound(None, 0)
        except Exception:  # noqa: BLE001
            pass

    def tick():
        if not S["playing"]:
            return
        fps = S["hdr"]["fps"]
        i = S["play_i0"] + int((time.perf_counter() - S["play_t0"]) * fps)
        n = len(S["frames"])
        if i >= n:
            if loop_var.get():
                S.update(play_t0=time.perf_counter(), play_i0=0)
                i = 0
                start_sound(0)
            else:
                show_frame(n - 1)
                stop()
                return
        if i != S["cur"] or i == S["play_i0"]:
            show_frame(i, from_play=True)
        S["play_job"] = root.after(max(1, int(1000 / fps / 2)), tick)

    def stop():
        if S["play_job"]:
            root.after_cancel(S["play_job"])
        S.update(playing=False, play_job=None)
        play_btn.configure(text="Play")
        stop_sound()
        if S["frames"] and S["src"]:
            schedule_source(S["enc_start"] + S["cur"] / S["hdr"]["fps"])

    def toggle_play(*_):
        stop() if S["playing"] else play()

    def step(d):
        stop()
        if S["frames"]:
            show_frame(S["cur"] + d)
        elif S["src"]:
            app_seek(min(1.0, max(0.0, (S["src_t"] + d / S["src_fps"]) / max(0.001, S["src_dur"]))))
        elif S["photos"]:
            n = len(S["photos"])
            i = min(n - 1, int(tl.pos_frac * n))
            app_seek((max(0, min(n - 1, i + d)) + 0.5) / n)

    # encoding
    def set_busy(b):
        S["busy"] = b
        for w in (encode_btn, clear_btn, load_btn, open_btn, batch_btn, photos_btn, send_enc_btn, send_files_btn,
                  play_dev_btn, del_dev_btn):
            w.configure(state="disabled" if b else "normal")
        cancel_btn.configure(state="normal" if b else "disabled")

    def out_folder():
        folder = out_var.get().strip()
        if not os.path.isdir(folder):
            messagebox.showerror("CYD Anim Maker", "The output folder does not exist (File tab).")
            return None
        return folder

    def encode():
        if S["busy"]:
            return
        if not S["src"] and not S["photos"]:
            messagebox.showinfo("CYD Anim Maker", "Load a video or photos first.")
            return
        st, folder = settings(), out_folder()
        if not st or not folder:
            return
        name = name_var.get().strip() or "anim.cyda"
        if not name.lower().endswith(".cyda"):
            name += ".cyda"
        dst = os.path.join(folder, name)
        clear_encoded(quiet=True)
        if S["photos"]:
            photos = list(S["photos"])
            tl.total, tl.fps, tl.seg = len(photos), 1.0 / st["hold"], None
            label, kind = f"{len(photos)} photos", "photo"

            def job(progress):
                return convert_photos(photos, dst, st["w"], st["h"], st["hold"], st["q"], st["mode"], st["rotate"],
                                      progress, cancel)
        else:
            a, b = seg_range(st)
            tl.total, tl.fps, tl.seg = max(1, int((b - a) * st["fps"])), st["fps"], None
            src = S["src"]
            label, kind = os.path.basename(src), "vid"

            def job(progress):
                return convert(src, dst, st["w"], st["h"], st["fps"], st["q"], st["mode"], st["start"], st["dur"],
                               progress, cancel, st["rotate"], st["sound"], st["arate"])
        tl.redraw()
        cancel.clear()
        set_busy(True)
        S["last_draw"] = 0.0
        threading.Thread(target=encode_worker, args=(label, dst, st, job, kind), daemon=True).start()

    def encode_worker(src, dst, st, job, kind):
        def on_progress(n, total, img, size):
            tl.sizes.append(size)  # list append is thread safe; drawing happens on the UI thread
            now = time.time()
            if now - S["last_draw"] < 0.1:
                return
            S["last_draw"] = now
            preview = img.copy()

            def draw():
                prog.configure(value=min(100, n * 100 / total) if total else 0)
                tl.total = max(total, n)
                tl.redraw()
                tl.set_pos(n / max(1, tl.total))
                enc_pane.set(preview, f"encoding #{n}  {size / 1024:.1f} KB")
                set_status(f"Encoding {src}: frame {n}" + (f" of ~{total}" if total else ""))
            ui(draw)

        try:
            result = job(on_progress)
            err = None
        except Exception as e:  # noqa: BLE001
            result, err = None, str(e)

        def finish():
            set_busy(False)
            if err:
                prog.configure(value=0)
                clear_encoded(quiet=True)
                messagebox.showerror("Encoding failed", err)
                set_status("Encoding failed.")
            elif result is None:
                prog.configure(value=0)
                clear_encoded(quiet=True)
                set_status("Cancelled.")
            else:
                prog.configure(value=100)
                load_cyda(dst, enc_start=st["start"])
                S["kind"] = kind
                set_status(f"Saved {os.path.basename(dst)} in {os.path.basename(os.path.dirname(dst)) or dst}: "
                           f"{result['frames']} frames, {result['seconds']:.1f}s, {result['bytes'] / 1024 / 1024:.2f} MB.")
                if auto_up_var.get() and host_var.get().strip():
                    send_paths([dst], folder=kind)
        ui(finish)

    def batch():
        if S["busy"]:
            return
        paths = filedialog.askopenfilenames(
            title="Choose videos to convert",
            filetypes=[("Videos / GIFs", "*.mp4 *.mov *.avi *.mkv *.webm *.gif *.m4v *.wmv"), ("All files", "*.*")])
        if not paths:
            return
        st, folder = settings(), out_folder()
        if not st or not folder:
            return
        cancel.clear()
        set_busy(True)

        def worker():
            done, failed = 0, []
            for k, src in enumerate(paths, 1):
                if cancel.is_set():
                    break
                last = [0.0]

                def on_progress(n, total, img, size, k=k, src=src):
                    if time.time() - last[0] < 0.15:
                        return
                    last[0] = time.time()
                    pct = ((k - 1) + (n / total if total else 0)) * 100 / len(paths)
                    ui(lambda pct=pct: prog.configure(value=pct))
                    ui(set_status, f"Batch {k}/{len(paths)}: {os.path.basename(src)} frame {n}")
                try:
                    if convert(src, os.path.join(folder, safe_name(src)), st["w"], st["h"], st["fps"], st["q"],
                               st["mode"], st["start"], st["dur"], on_progress, cancel, st["rotate"], st["sound"],
                               st["arate"]):
                        done += 1
                except Exception as e:  # noqa: BLE001
                    failed.append(f"{os.path.basename(src)}: {e}")

            def finish():
                set_busy(False)
                prog.configure(value=100 if done else 0)
                set_status(f"Batch finished: {done} of {len(paths)} saved in {os.path.basename(folder) or folder}."
                           + ("  (cancelled)" if cancel.is_set() else ""))
                if failed:
                    messagebox.showerror("Some videos failed", "\n".join(failed))
            ui(finish)
        threading.Thread(target=worker, daemon=True).start()

    def open_folder():
        folder = os.path.dirname(S["cyda"]) if S["cyda"] else out_var.get()
        if os.path.isdir(folder):
            os.startfile(folder)

    def browse():
        d = filedialog.askdirectory(title="Save to (pick your SD card!)")
        if d:
            out_var.set(d)

    def reset_view():
        zoom_var.set("Fit")
        bilinear_var.set(True)
        show_src_var.set(True)
        layout_panes()
        src_pane.redraw()
        enc_pane.redraw()

    # ---------------------------------------------------------- CYD over WiFi
    def remember():
        cfg.update(host=host_var.get().strip(), auto_upload=auto_up_var.get())
        save_cfg(cfg)

    def net_job(fn, done=None, busy=False):
        host = host_var.get().strip()
        if not host:
            show_tab("CYD")
            set_status("Click Find in the CYD tab, or type the address shown on the CYD's screen.")
            return
        remember()
        if busy:
            set_busy(True)

        def run():
            try:
                result, err = fn(host), None
            except Exception as e:  # noqa: BLE001
                result, err = None, e

            def fin():
                if busy:
                    set_busy(False)
                if err:
                    dev_lbl.configure(text=f"can't reach {host}")
                    msg = friendly_error(host, err)
                    set_status(msg.split("\n")[0])
                    if busy:
                        prog.configure(value=0)
                        messagebox.showerror("CYD Anim Maker", msg)
                elif done:
                    done(result)
            ui(fin)
        threading.Thread(target=run, daemon=True).start()

    def show_info(info):
        dev_files.clear()
        dev_list.delete(0, "end")
        for f in info.get("files", []):
            rel = f"{f['dir']}/{f['name']}"
            dev_files.append((f["dir"], f["name"]))
            mark = "▶ " if info.get("playing") == rel else "   "
            dev_list.insert("end", f"{mark}{rel}   ({f['size'] / 1024:.0f} KB)")
        mode = "setup WiFi" if info.get("ap") else "your WiFi"
        dev_lbl.configure(text=f"connected ({mode})\n{len(dev_files)} file(s) on the SD card")

    def refresh_device():
        net_job(device_info, show_info)

    def find_cyd():
        find_btn.configure(state="disabled")
        set_status("Looking for a CYD on your network...")

        def run():
            found = discover(extra_targets=[SETUP_IP])
            if not found:  # broadcast blocked? try the CYD's network name
                try:
                    info = device_info(f"{HOSTNAME}.local")
                    found = {f"{HOSTNAME}.local": info.get("name", HOSTNAME)}
                except Exception:  # noqa: BLE001
                    pass

            def fin():
                find_btn.configure(state="normal")
                host_cb.configure(values=list(found))
                if found:
                    host_var.set(next(iter(found)))
                    set_status(f"Found {len(found)} CYD(s): " + ", ".join(f"{n} ({ip})" for ip, n in found.items()))
                    refresh_device()
                else:
                    set_status("No CYD found. Is it on the same WiFi? You can type the address from its screen.")
            ui(fin)
        threading.Thread(target=run, daemon=True).start()

    def send_paths(paths, folder=""):
        def fn(host):
            sent = 0
            for k, path in enumerate(paths, 1):
                if cancel.is_set():
                    break
                name, data = file_for_cyd(path)

                def on_prog(done, total, k=k, name=name):
                    pct = ((k - 1) + done / max(1, total)) * 100 / len(paths)
                    ui(lambda pct=pct: prog.configure(value=pct))
                    ui(set_status, f"Sending {name} to the CYD ({k}/{len(paths)}): {done // 1024} of "
                                   f"{total // 1024} KB")
                if upload_bytes(host, name, data, folder, on_prog, cancel):
                    sent += 1
            return sent

        def done(sent):
            prog.configure(value=100 if sent else 0)
            set_status(f"Sent {sent} file(s) to the CYD." + ("  (cancelled)" if cancel.is_set() else ""))
            root.after(1500, refresh_device)
        cancel.clear()
        net_job(fn, done, busy=True)

    def send_encoded():
        if not S["cyda"]:
            messagebox.showinfo("CYD Anim Maker", "Encode a video/photos or open a .cyda file first.")
            return
        d = updir_var.get()
        send_paths([S["cyda"]], folder=S["kind"] if d == "auto" else d)

    def send_files():
        paths = filedialog.askopenfilenames(title="Files to send to the CYD", filetypes=[
            ("Animations and photos", "*.cyda *.mjpeg *.mjpg " + IMAGE_TYPES), ("All files", "*.*")])
        if paths:
            d = updir_var.get()
            send_paths(list(paths), folder="" if d == "auto" else d)

    def selected_dev_file():
        sel = dev_list.curselection()
        if not sel:
            set_status("Pick a file in the list first.")
            return None
        return dev_files[sel[0]]

    def play_on_device():
        f = selected_dev_file()
        if f:
            net_job(lambda h: device_cmd(h, "play", *f), lambda _: root.after(800, refresh_device))

    def delete_on_device():
        f = selected_dev_file()
        if f and messagebox.askyesno("CYD Anim Maker", f"Delete {f[0]}/{f[1]} from the CYD's SD card?"):
            net_job(lambda h: device_cmd(h, "delete", *f), lambda _: root.after(800, refresh_device))

    def wifi_setup():
        win = tk.Toplevel(root)
        win.title("Set up CYD WiFi")
        win.configure(bg=CARD)
        win.transient(root)
        win.resizable(False, False)
        body = tk.Frame(win, bg=CARD, padx=16, pady=14)
        body.pack(fill="both", expand=True)
        lbl(body, "Put the CYD on a WiFi this PC can reach", font=TITLE).pack(fill="x")
        steps = lbl(body, "Looking for your PC's Mobile Hotspot...", fg=DIM)
        steps.pack(fill="x", pady=(6, 10))
        form_f = tk.Frame(body, bg=CARD)
        form_f.pack(fill="x")
        ssid_v, pass_v = tk.StringVar(), tk.StringVar()
        lbl(form_f, "WiFi name", fg=DIM).grid(row=0, column=0, sticky="w", pady=3)
        ttk.Entry(form_f, textvariable=ssid_v, width=30).grid(row=0, column=1, sticky="ew", padx=(8, 0))
        lbl(form_f, "Password", fg=DIM).grid(row=1, column=0, sticky="w", pady=3)
        pw = ttk.Entry(form_f, textvariable=pass_v, width=30, show="•")
        pw.grid(row=1, column=1, sticky="ew", padx=(8, 0))
        show_v = tk.BooleanVar(value=False)
        ttk.Checkbutton(form_f, text="Show password", variable=show_v,
                        command=lambda: pw.configure(show="" if show_v.get() else "•")).grid(
            row=2, column=1, sticky="w", padx=(8, 0))
        res = lbl(body, "", fg=FG)
        res.configure(wraplength=420)
        res.pack(fill="x", pady=(8, 0))
        btns = tk.Frame(body, bg=CARD)
        btns.pack(fill="x", pady=(10, 0))
        send_b = ttk.Button(btns, text="Send to CYD", style="Accent.TButton")
        send_b.pack(side="right")
        ttk.Button(btns, text="Close", command=win.destroy).pack(side="right", padx=6)

        base = ("1. Connect this PC (or your phone) to the WiFi \"CYD-Anim\", password cydanim123.\n"
                "    (The CYD makes it when it can't find a WiFi. Ignore \"no internet\".)\n"
                "2. Fill in the WiFi the CYD should join, then click Send to CYD.\n"
                "3. Reconnect this PC to its normal WiFi and click Find in the CYD tab.\n\n"
                "Don't use eduroam or other school/work WiFi: the CYD can't log in there.")

        def got_hotspot(name, on):
            if not win.winfo_exists():
                return
            if name:
                ssid_v.set(name)
                state = "is ON" if on else "is OFF - turn it on in Windows Settings > Network > Mobile hotspot"
                steps.configure(text=f"Your PC's Mobile Hotspot \"{name}\" {state}.\nIts password is shown in "
                                     f"that same Settings page.\n\n" + base)
            else:
                steps.configure(text=base)
        threading.Thread(target=lambda: (lambda r: ui(got_hotspot, *r))(pc_hotspot()), daemon=True).start()

        def send():
            if not ssid_v.get().strip():
                res.configure(text="Fill in the WiFi name.")
                return
            send_b.configure(state="disabled")
            res.configure(text=f"Sending to the CYD at {SETUP_IP}...")
            ssid, pwd = ssid_v.get().strip(), pass_v.get()

            def run():
                try:
                    device_set_wifi(SETUP_IP, ssid, pwd)
                    msg = (f"Done! The CYD restarts and joins \"{ssid}\".\nNow reconnect this PC to its normal "
                           "WiFi and click Find in the CYD tab.")
                except Exception as e:  # noqa: BLE001
                    msg = friendly_error(SETUP_IP, e, in_setup=True)

                def fin():
                    if win.winfo_exists():
                        res.configure(text=msg)
                        send_b.configure(state="normal")
                    if msg.startswith("Done"):
                        host_var.set("")
                        remember()
                ui(fin)
            threading.Thread(target=run, daemon=True).start()
        send_b.configure(command=send)

    wifi_btn.configure(command=wifi_setup)
    find_btn.configure(command=find_cyd)
    refresh_btn.configure(command=refresh_device)
    send_enc_btn.configure(command=send_encoded)
    send_files_btn.configure(command=send_files)
    play_dev_btn.configure(command=play_on_device)
    del_dev_btn.configure(command=delete_on_device)
    auto_up_var.trace_add("write", lambda *_: remember())

    def remember_outdir(*_):
        if os.path.isdir(out_var.get().strip()):
            cfg["outdir"] = out_var.get().strip()
            save_cfg(cfg)
    out_var.trace_add("write", remember_outdir)

    # wire up
    load_btn.configure(command=load_video)
    photos_btn.configure(command=load_photos)
    open_btn.configure(command=open_cyda)
    encode_btn.configure(command=encode)
    clear_btn.configure(command=clear_encoded)
    batch_btn.configure(command=batch)
    browse_btn.configure(command=browse)
    open_folder_btn.configure(command=open_folder)
    play_btn.configure(command=toggle_play)
    stop_btn.configure(command=lambda: (stop(), show_frame(0) if S["frames"] else None))
    prev_btn.configure(command=lambda: step(-1))
    next_btn.configure(command=lambda: step(1))
    reset_btn.configure(command=reset_view)
    show_src_var.trace_add("write", layout_panes)
    for v in (zoom_var, bilinear_var):
        v.trace_add("write", lambda *_: (src_pane.redraw(), enc_pane.redraw()))
    overlay_var.trace_add("write", lambda *_: show_frame(S["cur"]) if S["frames"] else app_seek(tl.pos_frac))
    for v in (size_var, fit_var, rot_var, fps_var, q_var, start_var, len_var, hold_var):
        v.trace_add("write", schedule_estimate)

    def key(e):
        if isinstance(root.focus_get(), (ttk.Entry, ttk.Spinbox, ttk.Combobox)):
            return
        if e.keysym == "space":
            toggle_play()
        elif e.keysym == "Left":
            step(-1)
        elif e.keysym == "Right":
            step(1)
    root.bind("<Key>", key)

    update_overview()
    dark_titlebar()
    if len(sys.argv) == 2 and os.path.isfile(sys.argv[1]):  # file dropped onto the exe
        p = sys.argv[1]
        root.after(200, lambda: load_cyda(p) if p.lower().endswith(".cyda") else load_video(p))
    root.mainloop()


# ---------------------------------------------------------------------- CLI
def main():
    if len(sys.argv) == 1 or (len(sys.argv) == 2 and os.path.isfile(sys.argv[1])):
        run_gui()
        return
    ap = argparse.ArgumentParser(description="Convert videos to .cyda animations for the CYD.")
    ap.add_argument("inputs", nargs="+", help="video files")
    ap.add_argument("-o", "--out", default=".", help="output file (one input) or folder")
    ap.add_argument("--size", default="320x240", help="WxH, e.g. 320x240 or 240x320")
    ap.add_argument("--fps", type=float, default=15)
    ap.add_argument("--quality", type=int, default=70)
    ap.add_argument("--mode", choices=["fill", "fit", "stretch"], default="fill")
    ap.add_argument("--rotate", type=int, choices=[0, 90, 180, 270], default=0, help="degrees clockwise")
    ap.add_argument("--start", type=float, default=0)
    ap.add_argument("--duration", type=float, default=0)
    ap.add_argument("--no-sound", action="store_true", help="leave the sound out")
    ap.add_argument("--audio-rate", type=int, choices=AUDIO_RATES, default=16000)
    a = ap.parse_args()
    w, h = (int(v) for v in a.size.lower().split("x"))
    mode = {"fill": FIT_MODES[0], "fit": FIT_MODES[1], "stretch": FIT_MODES[2]}[a.mode]
    for src in a.inputs:
        dst = a.out if (a.out.lower().endswith(".cyda") and len(a.inputs) == 1) \
            else os.path.join(a.out, safe_name(src))
        print(f"{src} -> {dst}")
        st = convert(src, dst, w, h, a.fps, a.quality, mode, a.start, a.duration,
                     progress=lambda n, t, _i, _s: print(f"\r  frame {n}" + (f"/{t}" if t else ""), end=""),
                     rotate=a.rotate, sound=not a.no_sound, audio_rate=a.audio_rate)
        print(f"\n  {st['frames']} frames, {st['seconds']:.1f}s, {st['bytes'] / 1024 / 1024:.2f} MB, "
              f"biggest frame {st['biggest'] // 1024} KB, {'with' if st['sound'] else 'no'} sound")


if __name__ == "__main__":
    main()
