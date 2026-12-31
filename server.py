"""Server lokal sederhana untuk Asisten Suara Alexa.

Menjalankan antarmuka web di http://127.0.0.1:8000 menggunakan pustaka bawaan Python
(tanpa perlu pip install). Mendukung dua mode balasan:
1. Mode Lokal (bawaan, langsung jalan tanpa API key)
"""

from __future__ import annotations

import ast
import base64
import datetime
import glob
import gzip
import json
import math
import operator
import os
import random
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zlib
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import db_manager
import file_search
import remote_tunnel

HOST = os.environ.get("ALEXA_HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))
BASE_DIR = Path(__file__).resolve().parent
INDEX_FILE = BASE_DIR / "index.html"
MANIFEST_FILE = BASE_DIR / "manifest.json"
SW_FILE = BASE_DIR / "sw.js"
DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Alexa"
DEFAULT_GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
MAX_BODY_BYTES = 2 * 1024 * 1024

db_manager.init_database()

ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
    '<rect width="512" height="512" rx="96" fill="#02050a"/>'
    '<circle cx="256" cy="256" r="186" fill="none" stroke="#25b7f3" stroke-width="14" stroke-dasharray="36 18"/>'
    '<circle cx="256" cy="256" r="142" fill="none" stroke="#f59e0b" stroke-width="8" stroke-dasharray="56 32"/>'
    '<circle cx="256" cy="256" r="98" fill="#07223a" stroke="#7dd3fc" stroke-width="12"/>'
    '<circle cx="256" cy="256" r="46" fill="#38bdf8"/>'
    '<circle cx="256" cy="256" r="24" fill="#e0f2fe"/>'
    '</svg>'
).encode("utf-8")

_PNG_ICON_CACHE: dict[int, bytes] = {}


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def build_arc_icon_png(size: int) -> bytes:
    """Membuat ikon PNG arc-reactor tajam tanpa pustaka eksternal."""
    if size in _PNG_ICON_CACHE:
        return _PNG_ICON_CACHE[size]

    cx = cy = (size - 1) / 2.0
    scale = size / 512.0
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        dy = y - cy
        for x in range(size):
            dx = x - cx
            r = math.hypot(dx, dy) / scale
            ang = math.atan2(dy, dx)

            cr, cg, cb = 2, 5, 10
            if 176 <= r <= 194 and math.sin(ang * 12) > -0.35:
                cr, cg, cb = 37, 183, 243
            elif 136 <= r <= 148 and math.cos(ang * 6) > 0.15:
                cr, cg, cb = 245, 158, 11
            elif 90 <= r <= 106:
                cr, cg, cb = 125, 211, 252
            elif 50 <= r < 90:
                cr, cg, cb = 7, 34, 58
            elif 26 <= r < 50:
                cr, cg, cb = 56, 189, 248
            elif r < 26:
                cr, cg, cb = 224, 242, 254
            elif r < 215:
                glow = max(0.0, 1.0 - (r - 100) / 115.0)
                cr = min(255, int(cr + 12 * glow))
                cg = min(255, int(cg + 58 * glow))
                cb = min(255, int(cb + 95 * glow))

            rows.extend((cr, cg, cb))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=6)
    png = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")
    _PNG_ICON_CACHE[size] = png
    return png

SYSTEM_PROMPT = (
    "Kamu adalah Alexa, asisten suara pribadi yang ramah, cerdas, dan ringkas. "
    "Selalu jawab dalam bahasa Indonesia yang natural dan mudah diucapkan dengan suara. "
    "Hindari markdown berlebihan, simbol aneh, atau daftar yang terlalu panjang."
)

_PENDING_LEARN_LOCK = threading.Lock()
_PENDING_LEARNING: dict | None = None

_NET_LOCK = threading.RLock()
_INTERNET_LOCKED = False
_NET_ACTIVE_COUNT = 0
_NET_CURRENT_TOPIC = ""
_NET_ACTIVITY = "OFFLINE"
_SESSION_LEARNED_COUNT = 0
_LAST_LEARNED_TITLE = ""
_SESSION_LEARNED_ITEMS: list[dict] = []
_NET_SPEED_MBPS = 0.0
_NET_LATENCY_MS = 0
_NET_SPEED_LABEL = ""
_NET_SPEED_CHECKED_AT = ""
_LEARN_CANCEL = threading.Event()
_LEARN_THREAD: threading.Thread | None = None

ABSOLUTE_DISCONNECT_REGEX = re.compile(
    r"\b(putus(?:kan)?\s+(?:koneksi|internet|jaringan)|berhenti\s+belajar|stop\s+belajar|hentikan\s+belajar|"
    r"matikan\s+(?:internet|koneksi|jaringan)|tutup\s+(?:koneksi|internet)|offline\s+(?:sekarang|saja)|"
    r"blokir\s+internet|cabut\s+internet|nonaktifkan\s+internet|perintah\s+mutlak|"
    r"tolak\s+(?:akses\s+)?internet|tidak\s+izinkan\s+(?:akses\s+)?internet|"
    r"jangan\s+(?:akses|buka|pakai|hubungkan(?:\s+ke)?)\s+internet|larang\s+(?:akses\s+)?internet|"
    r"berhenti\s+dan\s+putus|stop\s+semua|putus\s+sekarang)\b",
    flags=re.IGNORECASE,
)
RECONNECT_INTERNET_REGEX = re.compile(
    r"\b(aktifkan\s+internet|nyalakan\s+internet|buka\s+(?:kunci\s+)?(?:koneksi\s+)?internet|"
    r"sambung(?:kan)?\s+(?:kembali\s+)?(?:koneksi\s+)?internet|izinkan\s+internet\s+lagi)\b",
    flags=re.IGNORECASE,
)
SPEED_CHECK_REGEX = re.compile(
    r"\b(cek\s+(?:kecepatan\s+)?(?:jaringan|internet|koneksi|wifi|sinyal)|"
    r"tes\s+(?:kecepatan\s+)?(?:jaringan|internet)|kecepatan\s+(?:jaringan|internet)|speed\s*test)\b",
    flags=re.IGNORECASE,
)
CHECK_ALL_STATUS_REGEX = re.compile(
    r"\b(cek\s+(?:semua\s+)?(?:status|sistem|fitur|kesehatan)|"
    r"periksa\s+(?:semua\s+)?(?:status|fitur|sistem)|"
    r"status\s+(?:semua\s+)?(?:fitur|sistem|aplikasi|alexa)|"
    r"laporan\s+status|diagnosa\s+(?:sistem|fitur))\b|^status[.!?]*$",
    flags=re.IGNORECASE,
)
MAPS_COMMAND_REGEX = re.compile(
    r"^(?:tolong\s+)?(?:"
    r"(?:buka(?:kan)?|tampilkan|lihat)\s+(?:denah\s+(?:lokasi\s+)?|(?:google\s+)?(?:maps|peta)\s*)(?:(?:ke|di|lokasi|alamat|tempat|untuk)\s+)?(.*)|"
    r"(?:cari(?:kan)?|temukan|tunjukkan|arahkan|cek|lihat|dimana|di\s+mana|letak|alamat|rute(?:\s+ke)?|jalan(?:\s+ke)?)\s+(?:denah\s+(?:lokasi\s+)?|lokasi\s+|alamat\s+|letak\s+|tempat\s+)?(?:(?:di|lewat|pakai)\s+(?:google\s+)?(?:maps|peta)\s*)?[:,-]?\s*(.+)|"
    r"(?:cari(?:kan)?|tunjukkan|rute\s+ke|jalan\s+ke|lokasi|alamat|denah|arah\s+ke)\s+(.+?)\s+(?:di|ke|lewat)\s+(?:google\s+)?(?:maps|peta)"
    r")(?:\s+(?:dong|ya|sekarang))?[.!?]*$",
    flags=re.IGNORECASE,
)
WATCH_COMMAND_REGEX = re.compile(
    r"^(?:tolong\s+)?(?:(?:hubungkan|sambungkan|konek(?:sikan)?|pairing|putus(?:kan)?|cek|bunyikan|cari|notifikasi)\s+(?:ke\s+)?(?:smartwatch|jam\s*tangan|jam|skmei|dm\s*56)(?:\s+skmei)?(?:\s+dm\s*56)?|(?:hubungkan|sambungkan|cek)\s+skmei(?:\s+dm\s*56)?)[.!?]*$",
    flags=re.IGNORECASE,
)
REMOTE_ACCESS_REGEX = re.compile(
    r"^(?:tolong\s+)?(?:(?:aktifkan|nyalakan|buka|hidupkan|mulai|matikan|hentikan|tutup|cek|lihat|hosting(?:\s+di)?)\s+)?"
    r"(?:(?:hosting\s+)?ngrok|akses\s+jarak\s+jauh|link\s+jarak\s+jauh|status\s+jarak\s+jauh|tailscale(?:\s+(?:serve|funnel|https))?|cloudflare\s+tunnel)"
    r"(?:\s+(?:alexa|jarak\s+jauh|hostingan|sekarang))?[.!?]*$",
    flags=re.IGNORECASE,
)
ANALYZE_LEARNED_REGEX = re.compile(
    r"^(?:tolong\s+)?(?:(?:berikan|buat(?:kan)?|lihat|tampilkan|ceritakan)\s+)?"
    r"(?:analis[ai](?:s)?|rangkum(?:an)?|evaluasi|kesimpulan|ringkasan|wawasan)\s*"
    r"(?:(?:dari|atas|mengenai|soal|tentang)?\s*(?:apa\s+yang\s+(?:sudah\s+|telah\s+)?(?:di)?pelajari|"
    r"yang\s+(?:sudah\s+|telah\s+)?(?:di)?pelajari|materi(?:\s+belajar)?|pembelajaran|memori(?:\s+belajar)?|"
    r"hasil\s+belajar|pengetahuan(?:\s+alexa)?|semua\s+(?:materi|yang\s+dipelajari))(?:\s+(?:tentang|soal|mengenai)\s+(.+))?|"
    r"(?:tentang|mengenai|soal)\s+(.+)|(.+))?[.!?]*$",
    flags=re.IGNORECASE,
)
BROAD_LEARN_REGEX = re.compile(
    r"^(?:tolong\s+)?(?:mulai\s+)?(?:belajar|pelajari)(?:\s+sendiri)?(?:\s+dari\s+internet)?(?:\s+(?:semua(?:\s+hal)?|apa\s+saja|segalanya|hal\s+baru|pengetahuan\s+umum|sekarang|dong|alexa))*[.!?]*$",
    flags=re.IGNORECASE,
)

APPROVE_LEARN_REGEX = re.compile(
    r"^(?:ya|iya|boleh|izinkan|izin|diizinkan|setuju|silakan|silahkan|lanjut(?:kan)?|ok|oke|gas|ambil|cari(?:kan)?)(?:\s+(?:aja|saja|dong|ya|alexa|silakan|silahkan|boleh|izinkan|pemilik|dari\s+internet|sekarang))*[.!?]*$",
    flags=re.IGNORECASE,
)
DENY_LEARN_REGEX = re.compile(
    r"^(?:(?:saya|pembuat|pemilik)\s+)?(?:tidak|nggak|enggak|gak|ga|jangan|tolak|menolak|batal(?:kan)?|stop|berhenti|tidak\s+boleh|gak\s+boleh|tidak\s+usah|tidak\s+izinkan|jangan\s+dulu)(?:\s+(?:aja|saja|dong|ya|alexa|dulu|sekarang|akses\s+internet|internet|cari|buka))*[.!?]*$",
    flags=re.IGNORECASE,
)
WEB_OPEN_SEARCH_REGEX = re.compile(
    r"^(?:tolong\s+)?(?:"
    r"(?:buka(?:kan)?\s+(?:di\s+internet|internet|browser|google|youtube|website|situs)|"
    r"cari(?:kan)?\s+(?:data\s+)?(?:di\s+internet|di\s+google|di\s+browser)|"
    r"buka\s+(?:google|youtube)\s+(?:dan\s+)?cari)\s*[:,-]?\s*(.+)|"
    r"(?:buka(?:kan)?|cari(?:kan)?(?:\s+data)?)\s+(.+?)\s+(?:di\s+internet|di\s+google|di\s+browser)(?:\s+(?:dong|ya))?"
    r")[.!?]*$",
    flags=re.IGNORECASE,
)
YOUTUBE_COMMAND_REGEX = re.compile(
    r"^(?:tolong\s+)?(?:"
    r"buka(?:kan)?\s+(?:aplikasi\s+|situs\s+|web\s+)?youtube(?:\s+(?:dan|lalu|untuk)\s+(?:putar(?:kan)?|mainkan|setel|cari(?:kan)?|tonton)\s+(.+))?|"
    r"(?:putar(?:kan)?|mainkan|setel|tonton|cari(?:kan)?)\s+(?:musik|lagu|video|channel|film|podcast)?\s*(.+?)\s+(?:di|lewat|melalui|pakai)\s+youtube|"
    r"(?:putar(?:kan)?|setel|mainkan)\s+(?:musik|lagu|video)\s+(.+)"
    r")(?:\s+(?:dong|ya|sekarang))?[.!?]*$",
    flags=re.IGNORECASE,
)
EXPLICIT_LEARN_REGEX = re.compile(
    r"\b(pelajari|belajar\s+sendiri|belajar\s+tentang|belajar\s+semua|belajar\s+dari\s+internet|mulai\s+belajar|cari\s+di\s+internet|cari\s+tahu|riset|searching|googling)\b",
    flags=re.IGNORECASE,
)
STOP_SEARCH_REGEX = re.compile(
    r"\b(berhenti\s+(?:mencari|cari)|stop\s+(?:mencari|cari|pencarian)|hentikan\s+(?:pencarian|mencari|cari)|batal(?:kan)?\s+(?:pencarian|mencari|cari))\b",
    flags=re.IGNORECASE,
)
CHROME_SEARCH_REGEX = re.compile(
    r"^(?:tolong\s+)?(?:(?:cari|search|akses|buka)(?:\s+data)?\s+(?:di|lewat|melalui|pakai)\s+(?:aplikasi\s+)?(?:google\s+)?chrome|buka\s+(?:aplikasi\s+)?(?:google\s+)?chrome(?:\s+(?:dan\s+)?(?:cari|akses|buka))?)\s*[:,-]?\s*(.*)$",
    flags=re.IGNORECASE,
)
IMAGE_OR_APP_SEARCH_REGEX = re.compile(
    r"^(?:tolong\s+)?(?:cari(?:kan)?|temukan|download|unduh|buka)\s+(gambar|foto|image|aplikasi|app|apk|software)\s+(.+)$",
    flags=re.IGNORECASE,
)
FILE_SEARCH_REGEX = re.compile(
    r"^(?:tolong\s+)?(?:cari(?:kan)?|temukan)\s+(file|berkas|folder|direktori)\s+(?:yang\s+bernama\s+|bernama\s+|nama\s+)?(.+)$",
    flags=re.IGNORECASE,
)
OPEN_PATH_REGEX = re.compile(
    r"^(?:tolong\s+)?buka(?:kan)?\s+(folder|direktori|file|berkas)\s+(.+)$",
    flags=re.IGNORECASE,
)
OPEN_APP_REGEX = re.compile(
    r"^(?:tolong\s+)?buka(?:kan)?\s+(?:aplikasi|program|software)?\s*(kalkulator|calculator|calc|notepad|paint|cmd|command\s+prompt|terminal|powershell|explorer|file\s+explorer|file\s+manager|task\s+manager|pengaturan|settings|word|excel|powerpoint|vscode|vs\s+code|spotify)\s*$",
    flags=re.IGNORECASE,
)


def get_network_status() -> dict:
    with _NET_LOCK:
        learning = bool(_LEARN_THREAD is not None and _LEARN_THREAD.is_alive() and not _LEARN_CANCEL.is_set())
        allowed = not _INTERNET_LOCKED
        active_net = allowed and (_NET_ACTIVE_COUNT > 0 or learning)
        return {
            "online": allowed,
            "allowed": allowed,
            "connected": active_net,
            "locked": _INTERNET_LOCKED,
            "learning": learning,
            "activity": "DISCONNECTED" if _INTERNET_LOCKED else (_NET_ACTIVITY if active_net else "ONLINE"),
            "topic": "" if _INTERNET_LOCKED else _NET_CURRENT_TOPIC,
            "learned_count": _SESSION_LEARNED_COUNT,
            "last_title": _LAST_LEARNED_TITLE,
            "learned_items": list(_SESSION_LEARNED_ITEMS),
            "speed_mbps": 0.0 if _INTERNET_LOCKED else _NET_SPEED_MBPS,
            "latency_ms": 0 if _INTERNET_LOCKED else _NET_LATENCY_MS,
            "speed_label": "Terputus" if _INTERNET_LOCKED else _NET_SPEED_LABEL,
            "speed_checked_at": "" if _INTERNET_LOCKED else _NET_SPEED_CHECKED_AT,
        }


def measure_internet_speed() -> dict:
    """Mengukur latensi dan kecepatan unduh internet yang sedang terhubung."""
    global _NET_SPEED_MBPS, _NET_LATENCY_MS, _NET_SPEED_LABEL, _NET_SPEED_CHECKED_AT
    with _NET_LOCK:
        if _INTERNET_LOCKED:
            return {
                "ok": False,
                "locked": True,
                "speed_mbps": 0.0,
                "latency_ms": 0,
                "speed_label": "Terputus",
                "reply": "Koneksi internet sedang diputus atas perintah mutlak pembuat.",
                "network_status": get_network_status(),
            }

    headers = {"User-Agent": "Alexa-Assistant/1.0"}
    latency_ms = 0
    for ping_url in ("https://www.google.com/generate_204", "https://1.1.1.1/cdn-cgi/trace"):
        try:
            req = urllib.request.Request(ping_url, headers=headers, method="GET")
            t0 = time.perf_counter()
            with urllib.request.urlopen(req, timeout=4) as resp:
                resp.read(256)
            latency_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
            break
        except Exception:
            continue

    mbps = 0.0
    measured = False
    for dl_url in (
        "https://speed.cloudflare.com/__down?bytes=262144",
        "https://en.wikipedia.org/api/rest_v1/page/summary/Internet",
    ):
        try:
            req = urllib.request.Request(dl_url, headers=headers, method="GET")
            t0 = time.perf_counter()
            with urllib.request.urlopen(req, timeout=6) as resp:
                payload = resp.read()
            elapsed = max(0.001, time.perf_counter() - t0)
            if payload:
                mbps = round((len(payload) * 8) / (elapsed * 1_000_000), 2)
                measured = True
                break
        except Exception:
            continue

    if not measured and latency_ms == 0:
        with _NET_LOCK:
            _NET_SPEED_MBPS = 0.0
            _NET_LATENCY_MS = 0
            _NET_SPEED_LABEL = "Offline"
            _NET_SPEED_CHECKED_AT = datetime.datetime.now().strftime("%H:%M:%S")
        return {
            "ok": False,
            "speed_mbps": 0.0,
            "latency_ms": 0,
            "speed_label": "Offline",
            "error": "Tidak dapat terhubung ke internet untuk mengecek kecepatan.",
            "network_status": get_network_status(),
        }

    speed_str = f"{mbps:.1f} Mbps" if mbps >= 1.0 else f"{mbps:.2f} Mbps"
    label = f"{speed_str} • {latency_ms} ms" if latency_ms else speed_str
    checked_at = datetime.datetime.now().strftime("%H:%M:%S")
    with _NET_LOCK:
        _NET_SPEED_MBPS = mbps
        _NET_LATENCY_MS = latency_ms
        _NET_SPEED_LABEL = label
        _NET_SPEED_CHECKED_AT = checked_at

    reply = (
        f"Jaringan terhubung dengan kecepatan sekitar {speed_str}"
        + (f" dan latensi {latency_ms} milidetik." if latency_ms else ".")
    )
    return {
        "ok": True,
        "speed_mbps": mbps,
        "latency_ms": latency_ms,
        "speed_label": label,
        "speed_checked_at": checked_at,
        "reply": reply,
        "network_status": get_network_status(),
    }


def _net_enter(activity: str, topic: str = "") -> None:
    global _NET_ACTIVE_COUNT, _NET_ACTIVITY, _NET_CURRENT_TOPIC
    with _NET_LOCK:
        if _INTERNET_LOCKED:
            raise RuntimeError("Koneksi internet diputus atas perintah mutlak pembuat.")
        _NET_ACTIVE_COUNT += 1
        _NET_ACTIVITY = activity
        if topic:
            _NET_CURRENT_TOPIC = topic


def _net_exit() -> None:
    global _NET_ACTIVE_COUNT, _NET_ACTIVITY, _NET_CURRENT_TOPIC
    with _NET_LOCK:
        _NET_ACTIVE_COUNT = max(0, _NET_ACTIVE_COUNT - 1)
        if _NET_ACTIVE_COUNT == 0 and (_LEARN_THREAD is None or not _LEARN_THREAD.is_alive()):
            _NET_ACTIVITY = "OFFLINE"
            _NET_CURRENT_TOPIC = ""


def trigger_absolute_disconnect() -> dict:
    """Perintah mutlak: hentikan semua proses belajar dan putus koneksi internet."""
    global _INTERNET_LOCKED, _NET_ACTIVITY, _NET_CURRENT_TOPIC, _NET_ACTIVE_COUNT
    _LEARN_CANCEL.set()
    clear_pending_learning()
    with _NET_LOCK:
        _INTERNET_LOCKED = True
        _NET_ACTIVITY = "DISCONNECTED"
        _NET_CURRENT_TOPIC = ""
        _NET_ACTIVE_COUNT = 0
    return get_network_status()


def unlock_internet() -> dict:
    """Membuka kembali kunci internet atas perintah pembuat."""
    global _INTERNET_LOCKED, _NET_ACTIVITY
    with _NET_LOCK:
        _INTERNET_LOCKED = False
        _NET_ACTIVITY = "OFFLINE"
    return get_network_status()


def get_pending_learning() -> dict | None:
    with _PENDING_LEARN_LOCK:
        return dict(_PENDING_LEARNING) if _PENDING_LEARNING else None


def set_pending_learning(
    topic: str,
    question: str,
    action_type: str = "learn",
    extra: dict | None = None,
) -> dict:
    global _PENDING_LEARNING
    item = {
        "topic": topic.strip(),
        "question": question.strip(),
        "action_type": action_type,
        "extra": dict(extra or {}),
        "requested_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    with _PENDING_LEARN_LOCK:
        _PENDING_LEARNING = item
        return dict(item)


def clear_pending_learning() -> dict | None:
    global _PENDING_LEARNING
    with _PENDING_LEARN_LOCK:
        prev = _PENDING_LEARNING
        _PENDING_LEARNING = None
        return dict(prev) if prev else None


def extract_learn_topic(message: str) -> str:
    """Mengambil inti topik yang ingin dipelajari dari internet."""
    t = message.strip().rstrip("?!.,;:")
    patterns = [
        r"^(?:tolong\s+)?(?:pelajari|belajar\s+sendiri|belajar|cari\s+tahu|cari|riset|jelaskan|terangkan)\s+(?:di\s+internet\s+|dari\s+internet\s+)?(?:tentang|mengenai|soal|arti(?:\s+dari)?|pengertian|definisi)?\s*",
        r"^(?:apa|siapa)\s+(?:itu|yang\s+dimaksud\s+dengan|arti(?:\s+dari)?)\s+",
        r"^(?:apa|siapa|kapan|dimana|di\s+mana|bagaimana|gimana|mengapa|kenapa)\s+",
        r"^(?:searching|googling)\s+",
    ]
    for pat in patterns:
        nt = re.sub(pat, "", t, flags=re.IGNORECASE).strip()
        if nt and nt != t:
            t = nt
    t = re.sub(r"\s+(?:ya|dong|sih|yaa|di\s+internet|dari\s+internet)$", "", t, flags=re.IGNORECASE).strip()
    return t or message.strip().rstrip("?!.,;:")


def _trim_sentences(text: str, max_len: int = 280) -> str:
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if not clean:
        return ""
    parts = re.split(r"(?<=[.!?])\s+", clean)
    out = parts[0]
    if len(parts) > 1 and len(out) + 1 + len(parts[1]) <= max_len:
        out = f"{out} {parts[1]}"
    if len(out) > max_len:
        out = out[:max_len].rsplit(" ", 1)[0].rstrip(",;:") + "."
    return out


def _http_get_json(url: str, timeout: int = 12) -> dict:
    with _NET_LOCK:
        if _INTERNET_LOCKED:
            raise RuntimeError("Koneksi internet diputus atas perintah mutlak pembuat.")
    if _LEARN_CANCEL.is_set():
        raise RuntimeError("Proses belajar dihentikan atas perintah mutlak pembuat.")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AlexaVoiceAssistant/1.0 (local personal assistant)"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _wiki_search_and_summary(lang: str, topic: str) -> tuple[str, str] | None:
    q = urllib.parse.quote(topic)
    search_url = (
        f"https://{lang}.wikipedia.org/w/api.php"
        f"?action=query&list=search&srsearch={q}&format=json&utf8=1&srlimit=1"
    )
    data = _http_get_json(search_url)
    results = ((data.get("query") or {}).get("search") or [])
    if not results:
        return None
    title = str(results[0].get("title", "")).strip()
    if not title:
        return None
    summary_url = f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(title.replace(' ', '_'))}"
    sdata = _http_get_json(summary_url)
    extract = _trim_sentences(str(sdata.get("extract", "")))
    if not extract:
        snippet = re.sub(r"<[^>]+>", "", str(results[0].get("snippet", "")))
        extract = _trim_sentences(snippet)
    if not extract:
        return None
    return title, extract


def _wiki_search_many(lang: str, topic: str, limit: int = 5) -> list[tuple[str, str]]:
    """Mencari beberapa artikel terkait agar bisa mempelajari topik secara luas."""
    q = urllib.parse.quote(topic)
    search_url = (
        f"https://{lang}.wikipedia.org/w/api.php"
        f"?action=query&list=search&srsearch={q}&format=json&utf8=1&srlimit={limit}"
    )
    data = _http_get_json(search_url)
    results = ((data.get("query") or {}).get("search") or [])
    out: list[tuple[str, str]] = []
    for item in results:
        if _LEARN_CANCEL.is_set() or _INTERNET_LOCKED:
            break
        title = str(item.get("title", "")).strip()
        if not title:
            continue
        summary_url = f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(title.replace(' ', '_'))}"
        try:
            sdata = _http_get_json(summary_url)
            extract = _trim_sentences(str(sdata.get("extract", "")))
        except RuntimeError:
            break
        except Exception:
            extract = ""
        if extract and len(extract) >= 30:
            out.append((title, extract))
    return out


def _fetch_random_wiki_summary(lang: str = "id") -> tuple[str, str] | None:
    url = f"https://{lang}.wikipedia.org/api/rest_v1/page/random/summary"
    sdata = _http_get_json(url)
    if sdata.get("type") == "disambiguation":
        return None
    title = str(sdata.get("title", "")).strip()
    extract = _trim_sentences(str(sdata.get("extract", "")))
    if not title or len(extract) < 40:
        return None
    return title, extract


_ANALYSIS_STOPWORDS = {
    "yang", "dan", "di", "ke", "dari", "untuk", "adalah", "yaitu", "dengan", "pada",
    "dalam", "atau", "ini", "itu", "sebuah", "merupakan", "oleh", "sebagai", "dapat",
    "bisa", "juga", "lebih", "sangat", "karena", "antara", "tentang", "saya", "kamu",
    "alexa", "apa", "saja", "yang", "akan", "telah", "sudah", "tidak", "bukan",
    "memiliki", "sehingga", "ketika", "saat", "bahwa", "agar", "secara", "hanya",
    "semua", "setiap", "lain", "bagian", "satu", "dua", "tiga", "hal", "ada", "serta",
    "the", "and", "of", "in", "is", "to", "a", "an", "for", "with", "that", "as", "by",
}

_TOPIC_CATEGORIES = {
    "Antariksa & Alam": {
        "planet", "bintang", "galaksi", "matahari", "bulan", "mars", "bumi", "lubang",
        "hitam", "gravitasi", "antariksa", "orbit", "alam", "semesta", "iklim", "hujan",
        "gunung", "laut", "gempa", "fotosintesis", "ekosistem", "tumbuhan", "hewan", "klorofil",
    },
    "Sains & Fisika": {
        "energi", "fisika", "kuantum", "atom", "cahaya", "gelombang", "listrik", "magnet",
        "kimia", "reaksi", "elektron", "neutron", "proton", "massa", "gaya", "hukum", "teori", "suhu",
    },
    "Teknologi & Komputer": {
        "ai", "kecerdasan", "buatan", "komputer", "internet", "program", "kode", "python",
        "javascript", "server", "database", "jaringan", "aplikasi", "robot", "perangkat",
        "lunak", "hardware", "linux", "windows", "bluetooth", "smartwatch", "data",
    },
    "Kesehatan & Biologi": {
        "sel", "tubuh", "jantung", "otak", "darah", "penyakit", "vitamin", "kesehatan",
        "bakteri", "virus", "gen", "dna", "oksigen", "pernapasan", "obat", "medis",
    },
    "Sejarah & Sosial": {
        "sejarah", "kerajaan", "kemerdekaan", "perang", "presiden", "negara", "budaya",
        "ekonomi", "hukum", "politik", "indonesia", "dunia", "tahun", "abad",
    },
    "Geografi & Lokasi": {
        "kota", "provinsi", "jalan", "peta", "benua", "pulau", "monumen", "kecamatan",
        "kelurahan", "desa", "sungai", "koordinat", "wilayah", "lokasi",
    },
}


def _extract_keywords(text: str, limit: int = 5) -> list[str]:
    tokens = re.findall(r"[a-zA-Z0-9\u00C0-\u024F]{3,}", text.lower())
    filtered = [t for t in tokens if t not in _ANALYSIS_STOPWORDS]
    counts = Counter(filtered)
    return [w for w, _ in counts.most_common(limit)]


def _classify_topic_category(text: str, is_qa: bool = False) -> str:
    tokens = set(re.findall(r"[a-zA-Z0-9\u00C0-\u024F]{2,}", text.lower()))
    best_cat = ""
    best_hits = 0
    for cat, vocab in _TOPIC_CATEGORIES.items():
        hits = len(tokens & vocab)
        if hits > best_hits:
            best_hits = hits
            best_cat = cat
    if best_cat:
        return best_cat
    return "Aturan & Preferensi Pemilik" if is_qa else "Pengetahuan Umum"


def _analyze_single_learned_item(
    key: str,
    title: str,
    summary: str,
    memory: dict | None = None,
) -> dict:
    combined = f"{title} {summary}".strip()
    keywords = _extract_keywords(combined, limit=5)
    category = _classify_topic_category(combined, is_qa=False)
    word_count = len(summary.split())
    depth = "Mendalam" if word_count >= 35 else ("Sedang" if word_count >= 16 else "Ringkas")

    related: list[str] = []
    if memory:
        kw_set = set(keywords)
        seen_vals = {summary.strip()}
        for k, v in (memory.get("facts") or {}).items():
            if k == title.lower() or k == key.lower() or v.strip() in seen_vals:
                continue
            other_kw = set(_extract_keywords(f"{k} {v}", limit=6))
            if kw_set & other_kw:
                seen_vals.add(v.strip())
                related.append(k)
                if len(related) >= 3:
                    break

    kw_txt = ", ".join(keywords[:3]) if keywords else title
    if related:
        rel_txt = ", ".join(related)
        insight = f"[{category} • {depth}] Inti: {kw_txt}. Terkait dengan: {rel_txt}."
    else:
        insight = f"[{category} • {depth}] Inti: {kw_txt}. Topik mandiri — siap diperdalam."

    return {
        "category": category,
        "keywords": keywords,
        "depth": depth,
        "related_topics": related,
        "insight": insight,
    }


def _dedupe_memory_entries(memory: dict) -> list[dict]:
    entries: list[dict] = []
    by_summary: dict[str, dict] = {}
    for k, v in (memory.get("facts") or {}).items():
        val = str(v).strip()
        key_clean = str(k).strip()
        if not val or not key_clean:
            continue
        if val in by_summary:
            if len(key_clean) > len(by_summary[val]["title"]):
                by_summary[val]["title"] = key_clean
            continue
        an = _analyze_single_learned_item(key_clean, key_clean, val, memory)
        entry = {
            "kind": "facts",
            "title": key_clean,
            "summary": val,
            "word_count": len(val.split()),
            **an,
        }
        by_summary[val] = entry
        entries.append(entry)

    for k, v in (memory.get("qa") or {}).items():
        key_clean = str(k).strip()
        val = str(v).strip()
        if not val or not key_clean:
            continue
        combined = f"{key_clean} {val}"
        kw = _extract_keywords(combined, limit=4)
        cat = _classify_topic_category(combined, is_qa=True)
        entries.append({
            "kind": "qa",
            "title": key_clean,
            "summary": val,
            "word_count": len(val.split()),
            "category": cat,
            "keywords": kw,
            "depth": "Aturan Q&A",
            "related_topics": [],
            "insight": f"[{cat}] Aturan tanya '{key_clean}' -> '{val}'.",
        })
    return entries


def analyze_learned_knowledge(focus_topic: str = "") -> dict:
    """Menganalisa seluruh materi atau topik spesifik yang telah dipelajari Alexa."""
    memory = load_memory()
    entries = _dedupe_memory_entries(memory)
    with _NET_LOCK:
        session_items = list(_SESSION_LEARNED_ITEMS)

    clean_focus = re.sub(
        r"^(?:apa\s+yang\s+(?:sudah\s+|telah\s+)?(?:di)?pelajari|yang\s+(?:sudah\s+|telah\s+)?(?:di)?pelajari|"
        r"materi(?:\s+belajar)?|pembelajaran|memori(?:\s+belajar)?|hasil\s+belajar|pengetahuan|"
        r"semua\s+(?:materi|yang\s+dipelajari)|tentang|mengenai|soal)\s*",
        "",
        focus_topic.strip(),
        flags=re.IGNORECASE,
    ).strip(" .!?")

    if not entries:
        msg = "Belum ada materi yang tersimpan untuk dianalisa. Ajari saya fakta baru atau minta pelajari sesuatu dari internet terlebih dulu."
        return {
            "ok": True,
            "total_facts": 0,
            "total_qa": 0,
            "session_count": len(session_items),
            "categories": {},
            "top_keywords": [],
            "connections": [],
            "recommendations": ["Mulai ajari Alexa atau katakan: Alexa, pelajari tentang tata surya."],
            "items": [],
            "reply": msg,
        }

    # Analisa topik spesifik bila diminta pemilik
    if clean_focus:
        f_low = clean_focus.lower()
        f_kw = set(_extract_keywords(f_low, limit=5))
        matched = []
        for e in entries:
            blob = f"{e['title']} {e['summary']}".lower()
            if f_low in blob or (f_kw and (f_kw & set(e["keywords"]))):
                matched.append(e)

        if not matched:
            msg = f"Saya belum menemukan materi tentang {clean_focus} di memori untuk dianalisa. Jika ingin mempelajarinya dari internet, katakan pelajari {clean_focus}."
            return {
                "ok": True,
                "focus_topic": clean_focus,
                "total_facts": len([e for e in entries if e["kind"] == "facts"]),
                "total_qa": len([e for e in entries if e["kind"] == "qa"]),
                "session_count": len(session_items),
                "categories": {},
                "top_keywords": [],
                "connections": [],
                "recommendations": [f"Pelajari topik '{clean_focus}' agar bisa dianalisa."],
                "items": [],
                "reply": msg,
            }

        primary = matched[0]
        cat_counts = dict(Counter(m["category"] for m in matched))
        kw_counts = Counter(kw for m in matched for kw in m["keywords"])
        top_kw = [w for w, _ in kw_counts.most_common(6)]
        related_all = list(dict.fromkeys(r for m in matched for r in m["related_topics"] if r.lower() != f_low))
        recs = []
        if primary["word_count"] < 20:
            recs.append(f"Materi '{primary['title']}' masih ringkas ({primary['word_count']} kata), bisa diperdalam dari internet.")
        if related_all:
            recs.append(f"Hubungkan pemahaman dengan topik terkait: {', '.join(related_all[:3])}.")
        elif top_kw:
            recs.append(f"Dalami konsep kunci berikutnya: {', '.join(top_kw[:3])}.")

        rel_phrase = f" Materi ini terhubung dengan {', '.join(related_all[:3])}." if related_all else ""
        reply = (
            f"Hasil analisa tentang {clean_focus}: ditemukan {len(matched)} catatan terkait di kategori {primary['category']} "
            f"dengan kedalaman {primary['depth']}. Konsep utamanya meliputi {', '.join(top_kw[:4]) if top_kw else primary['title']}. "
            f"Intisarinya: {primary['summary']}.{rel_phrase}"
            + (f" Saran: {recs[0]}" if recs else "")
        )
        return {
            "ok": True,
            "focus_topic": clean_focus,
            "total_facts": len([e for e in entries if e["kind"] == "facts"]),
            "total_qa": len([e for e in entries if e["kind"] == "qa"]),
            "session_count": len(session_items),
            "categories": cat_counts,
            "top_keywords": top_kw,
            "connections": [{"topic": m["title"], "related": m["related_topics"]} for m in matched if m["related_topics"]],
            "recommendations": recs,
            "items": matched[:8],
            "reply": reply,
        }

    # Analisa menyeluruh seluruh pengetahuan yang dipelajari
    facts_entries = [e for e in entries if e["kind"] == "facts"]
    qa_entries = [e for e in entries if e["kind"] == "qa"]
    cat_counter = Counter(e["category"] for e in entries)
    kw_counter = Counter(kw for e in entries for kw in e["keywords"])
    top_kw = [w for w, _ in kw_counter.most_common(6)]
    connections = [
        {"topic": e["title"], "related": e["related_topics"]}
        for e in facts_entries
        if e["related_topics"]
    ][:5]
    shallow = [e["title"] for e in facts_entries if e["word_count"] < 14][:3]
    deep_topics = sorted(facts_entries, key=lambda x: x["word_count"], reverse=True)[:3]

    dom_cat, dom_count = cat_counter.most_common(1)[0]
    recs: list[str] = []
    if shallow:
        recs.append(f"Perdalam materi yang masih singkat: {', '.join(shallow)}.")
    if len(cat_counter) == 1:
        recs.append(f"Semua materi masih terfokus di {dom_cat}; coba pelajari bidang lain agar wawasan lebih seimbang.")
    elif connections:
        recs.append(f"Topik saling terhubung ditemukan antara '{connections[0]['topic']}' dan '{connections[0]['related'][0]}'.")
    if not recs:
        recs.append("Pengetahuan tersusun baik; lanjutkan mempelajari topik lanjutan dari kata kunci utama.")

    cat_summary = ", ".join(f"{c} ({n})" for c, n in cat_counter.most_common(4))
    kw_phrase = ", ".join(top_kw[:5]) if top_kw else "belum menonjol"
    deep_phrase = ", ".join(d["title"] for d in deep_topics) if deep_topics else "-"
    conn_phrase = (
        f" Terdeteksi {len(connections)} keterkaitan antar topik, misalnya {connections[0]['topic']} dengan {', '.join(connections[0]['related'][:2])}."
        if connections
        else ""
    )
    reply = (
        f"Analisa pembelajaran Alexa: saat ini tersimpan {len(facts_entries)} fakta unik dan {len(qa_entries)} aturan tanya jawab"
        + (f" ({len(session_items)} dipelajari pada sesi ini)" if session_items else "")
        + f". Bidang paling dominan adalah {dom_cat} ({dom_count} materi), dengan sebaran: {cat_summary}. "
        f"Kata kunci utama yang sering muncul: {kw_phrase}. Materi paling lengkap: {deep_phrase}.{conn_phrase} "
        f"Kesimpulan & saran: {recs[0]}"
    )
    return {
        "ok": True,
        "total_facts": len(facts_entries),
        "total_qa": len(qa_entries),
        "session_count": len(session_items),
        "dominant_category": dom_cat,
        "categories": dict(cat_counter),
        "top_keywords": top_kw,
        "connections": connections,
        "shallow_topics": shallow,
        "recommendations": recs,
        "items": entries[:10],
        "reply": reply,
    }


def _save_learned_fact(key: str, title: str, summary: str) -> dict:
    global _SESSION_LEARNED_COUNT, _LAST_LEARNED_TITLE
    memory = load_memory()
    if key:
        memory["facts"][key.lower()] = summary
    memory["facts"][title.lower()] = summary
    save_memory(memory)
    analysis = _analyze_single_learned_item(key, title, summary, memory)
    with _NET_LOCK:
        _SESSION_LEARNED_COUNT += 1
        _LAST_LEARNED_TITLE = title
        _SESSION_LEARNED_ITEMS.append({
            "title": title,
            "summary": summary,
            "category": analysis["category"],
            "keywords": analysis["keywords"],
            "analysis": analysis["insight"],
            "time": datetime.datetime.now().strftime("%H:%M:%S"),
        })
        if len(_SESSION_LEARNED_ITEMS) > 25:
            del _SESSION_LEARNED_ITEMS[:-25]
    return analysis


def _ddg_search_summary(topic: str) -> tuple[str, str] | None:
    """Fallback pencarian ringkasan lewat DuckDuckGo Instant Answer API."""
    q = urllib.parse.quote(topic)
    url = f"https://api.duckduckgo.com/?q={q}&format=json&no_html=1&skip_disambig=1"
    data = _http_get_json(url)
    abstract = _trim_sentences(str(data.get("AbstractText") or ""))
    heading = str(data.get("Heading") or topic).strip()
    if abstract and len(abstract) >= 25:
        return heading, abstract
    related = data.get("RelatedTopics") or []
    for item in related:
        if isinstance(item, dict) and item.get("Text"):
            txt = _trim_sentences(str(item["Text"]))
            if len(txt) >= 25:
                return heading, txt
    return None


def _build_topic_variants(topic: str) -> list[str]:
    clean = re.sub(r"\s+", " ", topic.strip())
    variants = [clean]
    # Hapus kata pengisi umum jika pencarian tepat belum menemukan hasil
    reduced = re.sub(r"\b(yang|untuk|tentang|mengenai|dari|adalah|itu|di|ke|pada|cara|proses)\b", " ", clean, flags=re.IGNORECASE)
    reduced = re.sub(r"\s+", " ", reduced).strip()
    if reduced and reduced.lower() != clean.lower():
        variants.append(reduced)
    words = [w for w in reduced.split() if len(w) >= 3]
    if len(words) > 1:
        variants.append(words[-1])
        variants.append(words[0])
    return list(dict.fromkeys(v for v in variants if v))


def _autonomous_learn_worker(topic: str, broad: bool) -> None:
    global _NET_CURRENT_TOPIC, _NET_ACTIVITY
    try:
        if broad:
            attempts = 0
            saved = 0
            while saved < 25 and attempts < 45:
                if _LEARN_CANCEL.is_set() or _INTERNET_LOCKED:
                    break
                attempts += 1
                with _NET_LOCK:
                    _NET_ACTIVITY = "LEARNING"
                    _NET_CURRENT_TOPIC = f"Mempelajari hal baru ({saved} tersimpan)..."
                try:
                    found = _fetch_random_wiki_summary("id")
                    if found and not _LEARN_CANCEL.is_set() and not _INTERNET_LOCKED:
                        title, summary = found
                        _save_learned_fact(title, title, summary)
                        saved += 1
                        with _NET_LOCK:
                            _NET_CURRENT_TOPIC = f"Dipelajari: {title}"
                except RuntimeError:
                    break
                except Exception:
                    pass
                if _LEARN_CANCEL.wait(2.8):
                    break
        else:
            with _NET_LOCK:
                _NET_ACTIVITY = "LEARNING"
                _NET_CURRENT_TOPIC = f"Mencari sampai ditemukan: {topic}"

            # Coba berbagai variasi & sumber sampai data yang dicari ditemukan
            found_items: list[tuple[str, str]] = []
            for variant in _build_topic_variants(topic):
                if _LEARN_CANCEL.is_set() or _INTERNET_LOCKED:
                    break
                with _NET_LOCK:
                    _NET_CURRENT_TOPIC = f"Mencari '{variant}' di internet..."
                items = _wiki_search_many("id", variant, limit=5)
                if not items and not _LEARN_CANCEL.is_set() and not _INTERNET_LOCKED:
                    items = _wiki_search_many("en", variant, limit=4)
                if not items and not _LEARN_CANCEL.is_set() and not _INTERNET_LOCKED:
                    try:
                        ddg = _ddg_search_summary(variant)
                        if ddg:
                            items = [ddg]
                    except RuntimeError:
                        break
                    except Exception:
                        pass
                if items:
                    found_items = items
                    break

            for idx, (title, summary) in enumerate(found_items):
                if _LEARN_CANCEL.is_set() or _INTERNET_LOCKED:
                    break
                key = topic if idx == 0 else title
                _save_learned_fact(key, title, summary)
                with _NET_LOCK:
                    _NET_CURRENT_TOPIC = f"Ditemukan & dipelajari: {title}"
                if idx < len(found_items) - 1 and _LEARN_CANCEL.wait(1.0):
                    break
    finally:
        with _NET_LOCK:
            if not _INTERNET_LOCKED and _NET_ACTIVE_COUNT == 0:
                _NET_ACTIVITY = "ONLINE"
                _NET_CURRENT_TOPIC = ""


def start_autonomous_learning(topic: str = "", broad: bool = False) -> tuple[int, dict]:
    """Memulai sesi belajar mandiri dari internet di thread latar belakang."""
    global _LEARN_THREAD, _SESSION_LEARNED_COUNT, _NET_ACTIVITY, _NET_CURRENT_TOPIC
    if _INTERNET_LOCKED:
        label = "semua hal" if broad or not topic else topic
        pending_item = set_pending_learning(
            label,
            label,
            action_type="learn_auto",
            extra={"broad": broad, "topic": topic},
        )
        return 200, {
            "reply": f"Koneksi internet sedang diputus. Apakah pemilik mengizinkan saya terhubung ke internet untuk mempelajari {label}? Katakan diizinkan untuk menyambungkan dan langsung mencari.",
            "mode": "learn_permission",
            "pending_learning": pending_item,
            "network_status": get_network_status(),
        }
    _LEARN_CANCEL.clear()
    with _NET_LOCK:
        _SESSION_LEARNED_COUNT = 0
        _LAST_LEARNED_TITLE = ""
        _SESSION_LEARNED_ITEMS.clear()
        _NET_ACTIVITY = "LEARNING"
        _NET_CURRENT_TOPIC = "Mempelajari berbagai hal dari internet..." if broad else topic
    _LEARN_THREAD = threading.Thread(target=_autonomous_learn_worker, args=(topic, broad), daemon=True)
    _LEARN_THREAD.start()

    if broad:
        reply = (
            "Siap pembuat. Saya terhubung ke jaringan dan mulai mempelajari berbagai hal dari internet. "
            "Katakan putus koneksi atau berhenti belajar kapan saja sebagai perintah mutlak untuk memutusnya."
        )
    else:
        reply = (
            f"Siap pembuat. Saya terhubung ke jaringan untuk mempelajari {topic} dari internet. "
            "Katakan putus koneksi atau berhenti belajar kapan saja untuk langsung memutusnya."
        )
    return 200, {
        "reply": reply,
        "mode": "learning_started",
        "network_status": get_network_status(),
    }


def learn_from_internet(topic: str) -> tuple[str, str]:
    """Mencari dan merangkum topik dari internet (Wikipedia ID -> EN -> DuckDuckGo) hingga ditemukan."""
    clean_topic = topic.strip()
    if not clean_topic:
        raise RuntimeError("Topik yang ingin dipelajari kosong.")
    _LEARN_CANCEL.clear()
    _net_enter("LEARNING", clean_topic)
    last_err: Exception | None = None
    try:
        for variant in _build_topic_variants(clean_topic):
            for lang in ("id", "en"):
                try:
                    found = _wiki_search_and_summary(lang, variant)
                    if found:
                        return found
                except urllib.error.URLError as err:
                    last_err = err
                except RuntimeError:
                    raise
                except Exception as err:
                    last_err = err
            try:
                ddg = _ddg_search_summary(variant)
                if ddg:
                    return ddg
            except urllib.error.URLError as err:
                last_err = err
            except RuntimeError:
                raise
            except Exception as err:
                last_err = err
    finally:
        _net_exit()
    if isinstance(last_err, urllib.error.URLError):
        raise RuntimeError("Tidak dapat terhubung ke internet untuk belajar. Periksa koneksi internetmu.") from last_err
    raise RuntimeError(f"Saya tidak menemukan ringkasan yang jelas tentang {clean_topic} di internet.")


def _format_nominatim_detail(item: dict, fallback_name: str = "") -> dict:
    addr = item.get("address") if isinstance(item.get("address"), dict) else {}
    lat = float(item["lat"])
    lon = float(item["lon"])
    display_name = str(item.get("display_name") or fallback_name).strip()
    place_name = (
        str(item.get("name") or "").strip()
        or str(addr.get("amenity") or addr.get("building") or addr.get("tourism") or addr.get("shop") or "").strip()
        or fallback_name
        or (display_name.split(",", 1)[0].strip() if display_name else "")
    )
    road = str(addr.get("road") or addr.get("pedestrian") or addr.get("footway") or "").strip()
    house_no = str(addr.get("house_number") or "").strip()
    if road and house_no:
        road = f"{road} Nomor {house_no}"
    village = str(addr.get("village") or addr.get("suburb") or addr.get("neighbourhood") or addr.get("quarter") or "").strip()
    district = str(addr.get("city_district") or addr.get("municipality") or addr.get("county") or "").strip()
    city = str(addr.get("city") or addr.get("town") or addr.get("regency") or "").strip()
    state = str(addr.get("state") or "").strip()
    postcode = str(addr.get("postcode") or "").strip()
    country = str(addr.get("country") or "").strip()

    parts = []
    if road:
        parts.append(f"di {road}")
    if village:
        parts.append(f"Kelurahan atau Desa {village}")
    if district and district.lower() != village.lower():
        parts.append(f"Kecamatan {district}")
    if city and city.lower() not in (district.lower(), village.lower()):
        parts.append(city)
    if state and state.lower() != city.lower():
        parts.append(f"Provinsi {state}")
    if postcode:
        parts.append(f"kode pos {postcode}")
    if country:
        parts.append(country)

    address_spoken = ", ".join(parts) if parts else display_name
    if place_name and place_name.lower() not in address_spoken.lower():
        spoken = f"Lokasi {place_name} berada {address_spoken}" if address_spoken.startswith("di ") else f"Lokasi {place_name} berada di {address_spoken}"
    else:
        spoken = f"Lokasinya berada {address_spoken}" if address_spoken.startswith("di ") else f"Lokasinya berada di {address_spoken}"
    spoken = f"{spoken}, pada koordinat lintang {lat:.5f} dan bujur {lon:.5f}."

    return {
        "ok": True,
        "name": place_name,
        "lat": round(lat, 6),
        "lon": round(lon, 6),
        "display_name": display_name,
        "road": road,
        "village": village,
        "district": district,
        "city": city,
        "state": state,
        "postcode": postcode,
        "country": country,
        "spoken_detail": spoken,
    }


def lookup_location_details(query: str = "", lat: float | None = None, lon: float | None = None) -> dict:
    """Mencari rincian alamat & koordinat akurat lewat OpenStreetMap Nominatim."""
    if _INTERNET_LOCKED:
        return {"ok": False, "locked": True, "error": "Koneksi internet sedang diputus."}
    headers = {"User-Agent": "Alexa-Assistant/1.0 (+http://localhost)"}
    try:
        if lat is not None and lon is not None:
            url = (
                f"https://nominatim.openstreetmap.org/reverse?format=jsonv2"
                f"&lat={float(lat):.6f}&lon={float(lon):.6f}&addressdetails=1&accept-language=id"
            )
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=4.5) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if isinstance(data, dict) and data.get("lat") is not None:
                return _format_nominatim_detail(data, fallback_name=query)
        elif query.strip():
            url = (
                f"https://nominatim.openstreetmap.org/search?format=jsonv2"
                f"&q={urllib.parse.quote(query.strip())}&addressdetails=1&limit=1&accept-language=id"
            )
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=4.5) as resp:
                items = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if isinstance(items, list) and items and items[0].get("lat") is not None:
                return _format_nominatim_detail(items[0], fallback_name=query.strip())
    except Exception:
        pass
    return {"ok": False}


def execute_approved_learning() -> tuple[int, dict]:
    """Menjalankan proses belajar/pencarian internet setelah pemilik memberikan izin."""
    pending = clear_pending_learning()
    if not pending:
        if _INTERNET_LOCKED:
            unlock_internet()
            return 200, {
                "reply": "Baik pemilik, koneksi internet sudah diaktifkan kembali.",
                "mode": "net_unlocked",
                "pending_learning": None,
                "network_status": get_network_status(),
            }
        return 400, {"error": "Tidak ada permintaan akses internet yang menunggu izin.", "network_status": get_network_status()}

    was_locked = _INTERNET_LOCKED
    if was_locked:
        unlock_internet()

    action_type = pending.get("action_type", "learn")
    extra = pending.get("extra") or {}
    topic = pending["topic"]

    if action_type == "learn_auto":
        status, body = start_autonomous_learning(
            topic=str(extra.get("topic", topic)),
            broad=bool(extra.get("broad", False)),
        )
        if status == 200 and was_locked:
            body["reply"] = f"Baik pemilik, internet terhubung. {body.get('reply', '')}".strip()
        body["pending_learning"] = None
        return status, body

    if action_type == "image_app":
        query = str(extra.get("query", topic)).strip()
        search_type = str(extra.get("search_type", "image"))
        launched, url, _ = file_search.open_in_chrome(query, search_type=search_type)
        label = "gambar" if search_type == "image" else "aplikasi"
        return 200, {
            "reply": f"Baik pemilik, internet terhubung. Membuka tab baru di browser untuk mencari {label} {query}.",
            "mode": "chrome",
            "action": "open_url",
            "url": url,
            "launched_local": launched,
            "pending_learning": None,
            "network_status": get_network_status(),
        }

    if action_type == "chrome":
        target = str(extra.get("target", topic)).strip() or "https://www.google.com"
        launched, url, _ = file_search.open_in_chrome(target)
        return 200, {
            "reply": f"Baik pemilik, internet terhubung. Membuka Google Chrome untuk mengakses {target}.",
            "mode": "chrome",
            "action": "open_url",
            "url": url,
            "launched_local": launched,
            "pending_learning": None,
            "network_status": get_network_status(),
        }

    if action_type == "youtube":
        query = str(extra.get("query", "")).strip()
        launched, url, _, is_direct = file_search.open_youtube(query, autoplay=True)
        msg = (
            f"Baik pemilik, internet terhubung. Membuka YouTube dan memutar {query}."
            if query and is_direct
            else (
                f"Baik pemilik, internet terhubung. Membuka pencarian {query} di YouTube."
                if query
                else "Baik pemilik, internet terhubung. Membuka YouTube di browser."
            )
        )
        return 200, {
            "reply": msg,
            "mode": "youtube",
            "action": "open_url",
            "url": url,
            "launched_local": launched,
            "pending_learning": None,
            "network_status": get_network_status(),
        }

    if action_type == "maps":
        query = str(extra.get("query", "")).strip()
        use_gps = bool(extra.get("use_gps", False))
        is_route = bool(extra.get("is_route", False))
        detail = lookup_location_details(query) if query else {"ok": False}
        if detail.get("ok"):
            prefix = f"Baik pemilik, internet terhubung. Menampilkan denah rute ke {query}. " if is_route else f"Baik pemilik, internet terhubung. Menampilkan denah lokasi di Google Maps. "
            reply = prefix + detail["spoken_detail"]
        elif is_route and query:
            reply = f"Baik pemilik, internet terhubung. Menampilkan denah rute Google Maps ke {query}."
        elif query:
            reply = f"Baik pemilik, internet terhubung. Menampilkan denah lokasi {query} di Google Maps."
        else:
            reply = "Baik pemilik, internet terhubung. Menampilkan denah lokasi Anda di Google Maps."
        return 200, {
            "reply": reply,
            "mode": "maps",
            "action": "show_maps",
            "maps_query": query,
            "maps_lat": detail.get("lat"),
            "maps_lon": detail.get("lon"),
            "maps_detail": detail if detail.get("ok") else None,
            "use_gps": use_gps,
            "is_route": is_route,
            "pending_learning": None,
            "network_status": get_network_status(),
        }

    try:
        title, summary = learn_from_internet(topic)
    except RuntimeError as err:
        return 502, {"error": str(err), "pending_learning": None, "network_status": get_network_status()}

    try:
        saved_analysis = _save_learned_fact(topic, title, summary)
    except OSError as err:
        return 500, {"error": f"Sudah ditemukan tapi gagal menyimpan ke memori: {err}", "pending_learning": None, "network_status": get_network_status()}

    prefix = "Baik pemilik, internet terhubung. " if was_locked else "Terima kasih atas izinnya. "
    insight = saved_analysis.get("insight", "")
    reply = (
        f"{prefix}Saya sudah mempelajari {title} dan menyimpannya ke memori: {summary}. "
        + (f"Analisa Alexa: {insight}" if insight else "")
    ).strip()
    return 200, {
        "reply": reply,
        "mode": "learn_done",
        "memory_updated": True,
        "learned_topic": title,
        "analysis": saved_analysis,
        "pending_learning": None,
        "network_status": get_network_status(),
    }

# Operator matematika aman (tanpa eval)
SAFE_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}

HARI_ID = [
    "Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"
]
BULAN_ID = [
    "", "Januari", "Februari", "Maret", "April", "Mei", "Juni",
    "Juli", "Agustus", "September", "Oktober", "November", "Desember"
]

LELUCUON = [
    "Kenapa programmer suka kopi? Karena tanpa Java, mereka sering error.",
    "Apa bedanya ayam sama meja? Kalau ayam berkokok, kalau meja bisa buat naruh ayam goreng.",
    "Kenapa komputer tidak pernah sakit perut? Karena punya firewall yang kuat.",
    "Ikan apa yang paling rajin belajar? Ikan piranha, soalnya suka makan buku... eh itu rayap!",
]

MOTIVASI = [
    "Mulai dari langkah kecil hari ini. Proyek besar selalu lahir dari satu baris kode pertama.",
    "Jangan takut mencoba. Error bukan gagal, cuma petunjuk arah untuk memperbaiki.",
    "Konsisten itu lebih kuat daripada sempurna. Terus jalan, saya siap bantu!",
]


def _eval_math_node(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval_math_node(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in SAFE_OPS:
        left = _eval_math_node(node.left)
        right = _eval_math_node(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 100:
            raise ValueError("Pangkat terlalu besar")
        return SAFE_OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in SAFE_OPS:
        return SAFE_OPS[type(node.op)](_eval_math_node(node.operand))
    raise ValueError("Ekspresi tidak didukung")


def try_calculate(text: str) -> str | None:
    """Mendeteksi dan menghitung operasi matematika sederhana dalam bahasa Indonesia."""
    expr = text.lower()
    replacements = [
        (r"\bdikurang(?:i)?\b|\bkurang\b|\bminus\b", "-"),
        (r"\bditambah\b|\btambah\b|\bplus\b", "+"),
        (r"\bdikali\b|\bkali\b|\bx\b", "*"),
        (r"\bdibagi\b|\bbagi\b", "/"),
        (r"\bpangkat\b", "**"),
    ]
    for pattern, sym in replacements:
        expr = re.sub(pattern, f" {sym} ", expr)

    match = re.search(r"(-?\d+(?:[.,]\d+)?(?:\s*(?:\*\*|[+\-*/%])\s*-?\d+(?:[.,]\d+)?)+)", expr)
    if not match:
        return None

    raw_expr = match.group(1).replace(",", ".")
    try:
        tree = ast.parse(raw_expr, mode="eval")
        result = _eval_math_node(tree)
        formatted = str(int(result)) if result.is_integer() else f"{result:.4g}"
        return f"Hasilnya adalah {formatted}."
    except Exception:
        return None


QUESTION_STOPWORDS = {
    "apa", "siapa", "dimana", "di", "mana", "kapan", "berapa", "bagaimana",
    "gimana", "ya", "sih", "dong", "kah", "itu", "tadi", "kamu", "tahu", "ingat",
}


def load_memory() -> dict[str, dict[str, str]]:
    """Memuat memori belajar lokal dari folder database terpisah."""
    return db_manager.load_memory()


def save_memory(memory: dict[str, dict[str, str]]) -> None:
    """Menyimpan memori belajar lokal ke folder database terpisah."""
    db_manager.save_memory(memory)


BULAN_MAP = {
    "januari": 1, "februari": 2, "maret": 3, "april": 4, "mei": 5, "juni": 6,
    "juli": 7, "agustus": 8, "september": 9, "oktober": 10, "november": 11, "desember": 12,
}


def load_agenda() -> dict[str, list[dict]]:
    """Memuat agenda dan catatan lokal dari folder database terpisah."""
    return db_manager.load_agenda()


def save_agenda(data: dict[str, list[dict]]) -> None:
    """Menyimpan agenda dan catatan lokal ke folder database terpisah."""
    db_manager.save_agenda(data)


def _next_id(items: list[dict]) -> int:
    return max((int(it.get("id", 0)) for it in items), default=0) + 1


def _parse_date_time(text: str) -> tuple[str, str]:
    """Ekstrak tanggal (YYYY-MM-DD) & jam (HH:MM) sederhana dari kalimat bahasa Indonesia."""
    now = datetime.datetime.now()
    lower = text.lower()
    date_str = ""
    time_str = ""

    if re.search(r"\bhari\s+ini\b", lower):
        date_str = now.date().isoformat()
    elif re.search(r"\bbesok\b", lower):
        date_str = (now.date() + datetime.timedelta(days=1)).isoformat()
    elif re.search(r"\blusa\b", lower):
        date_str = (now.date() + datetime.timedelta(days=2)).isoformat()
    else:
        tgl_match = re.search(
            r"\btanggal\s+(\d{1,2})\s+(januari|februari|maret|april|mei|juni|juli|agustus|september|oktober|november|desember)(?:\s+(\d{4}))?",
            lower,
        )
        if tgl_match:
            day = int(tgl_match.group(1))
            month = BULAN_MAP[tgl_match.group(2)]
            year = int(tgl_match.group(3)) if tgl_match.group(3) else now.year
            try:
                candidate = datetime.date(year, month, day)
                if not tgl_match.group(3) and candidate < now.date():
                    candidate = datetime.date(year + 1, month, day)
                date_str = candidate.isoformat()
            except ValueError:
                pass

    jam_match = re.search(r"\b(?:jam|pukul)\s+(\d{1,2})(?:[:.](\d{2}))?(?:\s*(pagi|siang|sore|malam))?\b", lower)
    if jam_match:
        hour = int(jam_match.group(1))
        minute = int(jam_match.group(2) or 0)
        period = jam_match.group(3) or ""
        if period in ("sore", "malam") and 1 <= hour <= 11:
            hour += 12
        elif period == "siang" and 1 <= hour <= 4:
            hour += 12
        elif period == "pagi" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            time_str = f"{hour:02d}:{minute:02d}"

    return date_str, time_str


def _format_date_id(date_str: str) -> str:
    if not date_str:
        return ""
    today = datetime.date.today()
    try:
        d = datetime.date.fromisoformat(date_str)
    except ValueError:
        return date_str
    if d == today:
        return f"hari ini ({d.day} {BULAN_ID[d.month]})"
    if d == today + datetime.timedelta(days=1):
        return f"besok ({d.day} {BULAN_ID[d.month]})"
    if d == today + datetime.timedelta(days=2):
        return f"lusa ({d.day} {BULAN_ID[d.month]})"
    return f"{d.day} {BULAN_ID[d.month]} {d.year}"


def _format_agenda_item(item: dict) -> str:
    raw_text = item.get("text", "").strip()
    if item.get("date"):
        raw_text = re.sub(r"\b(?:hari\s+ini|besok|lusa)\b", "", raw_text, flags=re.IGNORECASE)
        raw_text = re.sub(
            r"\btanggal\s+\d{1,2}\s+(?:januari|februari|maret|april|mei|juni|juli|agustus|september|oktober|november|desember)(?:\s+\d{4})?\b",
            "",
            raw_text,
            flags=re.IGNORECASE,
        )
    if item.get("time"):
        raw_text = re.sub(r"\b(?:jam|pukul)\s+\d{1,2}(?:[:.]\d{2})?(?:\s*(?:pagi|siang|sore|malam))?\b", "", raw_text, flags=re.IGNORECASE)
    clean_text = re.sub(r"\s+", " ", raw_text).strip(" ,.-") or item.get("text", "").strip()

    parts = [clean_text]
    if item.get("date"):
        parts.append(_format_date_id(item["date"]))
    if item.get("time"):
        parts.append(f"jam {item['time']}")
    return " ".join(p for p in parts if p)


def try_agenda_note_command(message: str) -> tuple[str, bool] | None:
    """Menangani perintah suara untuk menyimpan, melihat, dan menghapus agenda atau catatan."""
    raw = message.strip()
    lower = _clean_phrase(raw)
    data = load_agenda()
    agendas = data["agendas"]
    notes = data["notes"]

    # 1. Hapus agenda
    del_agenda = re.match(r"^(?:tolong\s+)?hapus\s+(?:agenda|jadwal)\s+(.+)$", raw, flags=re.IGNORECASE)
    if del_agenda:
        target = _clean_phrase(del_agenda.group(1))
        num_match = re.match(r"^(?:nomor|no\.?)\s*(\d+)$", target)
        removed = None
        if num_match:
            idx = int(num_match.group(1)) - 1
            if 0 <= idx < len(agendas):
                removed = agendas.pop(idx)
        else:
            for i, it in enumerate(agendas):
                if target in it.get("text", "").lower():
                    removed = agendas.pop(i)
                    break
        if removed:
            save_agenda(data)
            return f"Agenda \"{removed['text']}\" sudah dihapus.", True
        return f"Saya tidak menemukan agenda tentang {target}.", False

    # 2. Hapus catatan
    del_note = re.match(r"^(?:tolong\s+)?hapus\s+catatan\s+(.+)$", raw, flags=re.IGNORECASE)
    if del_note:
        target = _clean_phrase(del_note.group(1))
        num_match = re.match(r"^(?:nomor|no\.?)\s*(\d+)$", target)
        removed = None
        if num_match:
            idx = int(num_match.group(1)) - 1
            if 0 <= idx < len(notes):
                removed = notes.pop(idx)
        else:
            for i, it in enumerate(notes):
                if target in it.get("text", "").lower():
                    removed = notes.pop(i)
                    break
        if removed:
            save_agenda(data)
            return f"Catatan \"{removed['text']}\" sudah dihapus.", True
        return f"Saya tidak menemukan catatan tentang {target}.", False

    # 3. Tambah agenda
    add_agenda = re.match(
        r"^(?:tolong\s+)?(?:tambah(?:kan)?|buat|bikin|simpan|jadwalkan|agendakan|ada)\s+(?:agenda|jadwal)(?:\s+baru)?\s*[:,-]?\s+(.+)$",
        raw,
        flags=re.IGNORECASE,
    )
    if not add_agenda:
        add_agenda = re.match(r"^(?:tolong\s+)?(?:jadwalkan|agendakan)\s+(.+)$", raw, flags=re.IGNORECASE)
    if add_agenda:
        text = add_agenda.group(1).strip().rstrip(".!?")
        if text and not any(w in text.lower() for w in ("apa saja", "hari ini apa", "besok apa")):
            date_str, time_str = _parse_date_time(text)
            item = {
                "id": _next_id(agendas),
                "text": text,
                "date": date_str,
                "time": time_str,
                "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            }
            agendas.append(item)
            agendas.sort(key=lambda x: (x.get("date") or "9999-99-99", x.get("time") or "99:99", x.get("id", 0)))
            save_agenda(data)
            when = []
            if date_str:
                when.append(_format_date_id(date_str))
            if time_str:
                when.append(f"jam {time_str}")
            suffix = f" ({', '.join(when)})" if when else ""
            return f"Siap, agenda sudah saya simpan: {text}{suffix}.", True

    # 4. Tambah catatan
    add_note = re.match(
        r"^(?:tolong\s+)?(?:tambah(?:kan)?|buat|bikin|simpan|tulis)\s+catatan(?:\s+baru)?\s*[:,-]?\s+(.+)$",
        raw,
        flags=re.IGNORECASE,
    )
    if not add_note:
        add_note = re.match(r"^(?:tolong\s+)?catat(?:\s+ini|\s+bahwa)?\s*[:,-]?\s+(.+)$", raw, flags=re.IGNORECASE)
    if add_note:
        text = add_note.group(1).strip().rstrip(".!?")
        if text:
            notes.append({
                "id": _next_id(notes),
                "text": text,
                "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            })
            save_agenda(data)
            return f"Siap, catatan sudah saya simpan: {text}.", True

    # 5. Cari catatan spesifik
    search_note = re.search(r"catatan\s+(?:tentang|soal|mengenai)\s+(.+)$", lower)
    if search_note:
        kw = _clean_phrase(search_note.group(1))
        found = [n for n in notes if kw in n.get("text", "").lower()]
        if found:
            listed = "; ".join(f"{i+1}. {n['text']}" for i, n in enumerate(found[:5]))
            return f"Catatan tentang {kw}: {listed}.", False
        return f"Belum ada catatan tentang {kw}.", False

    # 6. Tanyakan kembali agenda (semua / hari ini / besok / lusa)
    if re.search(r"\b(agenda|jadwal)\b", lower) and any(
        w in lower for w in ("apa", "lihat", "daftar", "bacakan", "cek", "sebutkan", "punya", "saya", "hari ini", "besok", "lusa")
    ):
        filter_date = ""
        label = "semua agenda"
        today = datetime.date.today()
        if "hari ini" in lower:
            filter_date = today.isoformat()
            label = "agenda hari ini"
        elif "besok" in lower:
            filter_date = (today + datetime.timedelta(days=1)).isoformat()
            label = "agenda besok"
        elif "lusa" in lower:
            filter_date = (today + datetime.timedelta(days=2)).isoformat()
            label = "agenda lusa"

        matched = [a for a in agendas if not filter_date or a.get("date") == filter_date]
        if not matched:
            return f"Belum ada {label} yang tersimpan.", False
        listed = "; ".join(f"{i+1}. {_format_agenda_item(a)}" for i, a in enumerate(matched[:6]))
        return f"Daftar {label}: {listed}.", False

    # 7. Tanyakan kembali catatan
    if re.search(r"\bcatatan\b", lower) and any(
        w in lower for w in ("apa", "lihat", "daftar", "bacakan", "cek", "sebutkan", "semua", "saya")
    ):
        if not notes:
            return "Belum ada catatan yang tersimpan.", False
        listed = "; ".join(f"{i+1}. {n['text']}" for i, n in enumerate(notes[:6]))
        return f"Ada {len(notes)} catatan: {listed}.", False

    return None


def _clean_phrase(text: str) -> str:
    return re.sub(r"[?!.,;:]+$", "", text.strip().lower()).strip()


def _parse_fact(raw_fact: str) -> tuple[str, str]:
    """Memecah kalimat fakta menjadi pasangan (kunci, nilai)."""
    fact = raw_fact.strip().rstrip(".!?")

    # Format eksplisit: "kunci = nilai" atau "kunci : nilai"
    sep_match = re.match(r"^(.+?)\s*[:=]\s*(.+)$", fact)
    if sep_match:
        return sep_match.group(1).strip().lower(), sep_match.group(2).strip()

    # Format kalimat alami: "X adalah Y", "X di Y", "X tanggal Y", dll.
    kw_match = re.match(r"^(.+?)\s+(adalah|yaitu|itu|di|tanggal|jam|pukul|nomor(?:nya)?)\s+(.+)$", fact, flags=re.IGNORECASE)
    if kw_match:
        key = kw_match.group(1).strip().lower()
        connector = kw_match.group(2).strip().lower()
        val = kw_match.group(3).strip()
        if connector in ("di", "tanggal", "jam", "pukul"):
            return key, f"{connector} {val}"
        return key, val

    # Fallback sederhana: "warna favorit saya biru" -> ("warna favorit saya", "biru")
    words = fact.split()
    if 2 <= len(words) <= 6:
        return " ".join(words[:-1]).lower(), words[-1]

    return fact.lower(), fact


def _tokens(text: str) -> set[str]:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", text.lower())
    return {t for t in cleaned.split() if t and t not in QUESTION_STOPWORDS}


def recall_from_memory(message: str, memory: dict[str, dict[str, str]]) -> str | None:
    """Mencari jawaban dari memori Q&A atau fakta yang pernah diajarkan."""
    clean = _clean_phrase(message)
    if not clean:
        return None

    # 1. Cek pasangan tanya-jawab (Q&A)
    qa = memory.get("qa", {})
    if clean in qa:
        return qa[clean]
    for trigger, answer in sorted(qa.items(), key=lambda kv: len(kv[0]), reverse=True):
        if trigger in clean or (len(clean) >= 4 and clean in trigger):
            return answer

    # 2. Cek fakta yang pernah diingat
    facts = memory.get("facts", {})
    msg_tokens = _tokens(clean)
    best_match: tuple[float, str, str] | None = None
    for key, val in facts.items():
        if key in clean:
            score = 1.0 + len(key) / 100.0
        else:
            key_tokens = _tokens(key)
            if not key_tokens or not msg_tokens:
                continue
            overlap = len(key_tokens & msg_tokens) / len(key_tokens)
            if overlap < 0.75:
                continue
            score = overlap
        if best_match is None or score > best_match[0]:
            best_match = (score, key, val)

    if best_match:
        _, key, val = best_match
        if key == val.lower():
            return f"Yang saya ingat: {val}."
        return f"Setahu saya, {key} {val}."

    return None


def try_memory_command(message: str) -> tuple[str, bool] | None:
    """Menangani perintah belajar, daftar ingatan, hapus ingatan, dan recall offline."""
    raw = message.strip()
    lower = _clean_phrase(raw)
    memory = load_memory()

    # 1. Daftar semua yang sudah dipelajari
    if any(p in lower for p in ("apa saja yang kamu ingat", "daftar memori", "daftar ingatan", "apa yang kamu pelajari", "apa yang sudah kamu pelajari")):
        parts = []
        if memory["qa"]:
            qa_list = "; ".join(f"kalau '{k}' jawab '{v}'" for k, v in list(memory["qa"].items())[:8])
            parts.append(f"Aturan jawaban: {qa_list}")
        if memory["facts"]:
            fact_list = "; ".join(f"{k} {v}" if k != v.lower() else v for k, v in list(memory["facts"].items())[:8])
            parts.append(f"Fakta tersimpan: {fact_list}")
        if not parts:
            return "Saya belum punya ingatan baru. Ajari saya dengan mengatakan, misalnya: ingat warna favorit saya biru.", False
        return " ".join(parts) + ".", False

    # 2. Lupakan / hapus ingatan
    forget_match = re.match(r"^(?:tolong\s+)?(?:lupakan|hapus\s+(?:ingatan|memori))\s+(.+)$", raw, flags=re.IGNORECASE)
    if forget_match:
        target = _clean_phrase(forget_match.group(1))
        removed = False
        for bucket in ("qa", "facts"):
            for k in list(memory[bucket].keys()):
                if target == k or target in k or k in target:
                    del memory[bucket][k]
                    removed = True
        if removed:
            save_memory(memory)
            return f"Baik, saya sudah melupakan {target}.", True
        return f"Saya tidak menemukan ingatan tentang {target}.", False

    # 3. Pelajari pasangan tanya-jawab: "kalau saya tanya X, jawab Y"
    qa_match = re.match(
        r"^(?:tolong\s+)?(?:pelajari|ajarkan|ingat)?\s*(?:kalau|jika|bila)\s+(?:saya|aku)\s+(?:tanya|bilang|ucapkan|katakan)\s+(.+?)\s*,?\s*(?:jawab(?:annya)?|balas|katakan)\s+(.+)$",
        raw,
        flags=re.IGNORECASE,
    )
    if qa_match:
        trigger = _clean_phrase(qa_match.group(1))
        answer = qa_match.group(2).strip().rstrip(".!?")
        if trigger and answer:
            memory["qa"][trigger] = answer
            save_memory(memory)
            return f"Siap, saya sudah belajar. Kalau kamu bilang {trigger}, saya akan jawab {answer}.", True

    # 4. Pelajari fakta baru: "ingat ..."
    fact_match = re.match(
        r"^(?:tolong\s+)?ingat(?:\s+ya|\s+bahwa|\s+kalau)?\s+(.+)$",
        raw,
        flags=re.IGNORECASE,
    )
    if fact_match:
        body = fact_match.group(1).strip()
        if body:
            key, val = _parse_fact(body)
            memory["facts"][key] = val
            save_memory(memory)
            if key == val.lower():
                return f"Siap, saya ingat: {val}.", True
            return f"Siap, saya ingat {key} {val}.", True

    # 5. Jawab dari memori yang sudah dipelajari
    recalled = recall_from_memory(raw, memory)
    if recalled:
        return recalled, False

    return None


def local_reply(message: str) -> str:
    """Wrapper kompatibilitas untuk balasan cepat lokal."""
    res = try_local_reply(message)
    if res is not None:
        return res
    return f"Saya belum tahu jawaban untuk \"{message.strip()}\"."


def try_local_reply(message: str) -> str | None:
    """Balasan lokal pasti (return None jika belum tahu agar bisa minta izin belajar internet)."""
    text = message.strip().lower()
    now = datetime.datetime.now()

    if not text:
        return "Saya tidak mendengar kalimatmu. Coba ucapkan lagi ya."

    if any(w in text for w in ("halo", "hai", "hello", "hy", "pagi", "siang", "sore", "malam")):
        jam = now.hour
        sapaan = "pagi" if jam < 11 else "siang" if jam < 15 else "sore" if jam < 18 else "malam"
        return f"Halo, selamat {sapaan}! Saya Alexa. Ada yang bisa saya bantu hari ini?"

    if "siapa nama" in text or "kamu siapa" in text or "siapa kamu" in text:
        return "Nama saya Alexa, asisten suara sederhana buatanmu."

    if "apa kabar" in text or "gimana kabar" in text:
        return "Kabar saya baik dan siap mendengarkan perintahmu! Kamu sendiri bagaimana?"

    if any(w in text for w in ("jam berapa", "pukul berapa", "waktu sekarang")):
        return f"Sekarang jam {now.strftime('%H:%M')}."

    if any(w in text for w in ("tanggal berapa", "hari apa", "hari ini tanggal")):
        hari = HARI_ID[now.weekday()]
        bulan = BULAN_ID[now.month]
        return f"Hari ini hari {hari}, tanggal {now.day} {bulan} {now.year}."

    calc = try_calculate(text)
    if calc:
        return calc

    if any(w in text for w in ("cerita lucu", "lelucon", "jokes", "humor", "lawak")):
        return random.choice(LELUCUON)

    if any(w in text for w in ("motivasi", "semangat", "nasihat")):
        return random.choice(MOTIVASI)

    if any(w in text for w in ("terima kasih", "makasih", "thanks")):
        return "Sama-sama! Kalau butuh bantuan lagi, tinggal panggil saya."

    if any(w in text for w in ("bisa apa", "fitur", "bantuan", "help")):
        return (
            "Saya bisa menyapa, memberi tahu jam dan tanggal, menghitung matematika sederhana seperti 12 kali 8, "
            "cerita lucu, memberi semangat, menyimpan agenda, serta belajar hal baru dari internet setelah mendapat izin pemilik. "
            "Coba katakan: pelajari tentang planet mars."
        )

    if any(w in text for w in ("dadah", "sampai jumpa", "selamat tinggal", "bye")):
        return "Sampai jumpa! Semoga harimu menyenangkan."

    return None


def build_system_prompt() -> str:
    """Menyertakan memori belajar lokal, agenda, dan catatan ke system prompt Gemini."""
    memory = load_memory()
    agenda_data = load_agenda()
    notes = []
    for k, v in list(memory["facts"].items())[:20]:
        notes.append(f"- {v}" if k == v.lower() else f"- {k}: {v}")
    for q, a in list(memory["qa"].items())[:20]:
        notes.append(f"- Jika pengguna berkata '{q}', jawab '{a}'")
    for a in agenda_data["agendas"][:15]:
        notes.append(f"- Agenda: {_format_agenda_item(a)}")
    for n in agenda_data["notes"][:15]:
        notes.append(f"- Catatan: {n.get('text', '')}")
    if not notes:
        return SYSTEM_PROMPT
    return SYSTEM_PROMPT + "\n\nCatatan, agenda, dan ingatan pengguna:\n" + "\n".join(notes)


def call_gemini(message: str, history: list[dict], api_key: str, image_b64: str = "") -> str:
    """Mengirim percakapan (dan opsional foto kamera depan) ke Gemini REST API."""
    model = DEFAULT_GEMINI_MODEL
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    contents = []
    for item in history[-10:]:
        role = item.get("role")
        text = item.get("text")
        if role in ("user", "model") and isinstance(text, str) and text.strip():
            contents.append({"role": role, "parts": [{"text": text}]})

    user_parts: list[dict] = [{"text": message}]
    if image_b64:
        user_parts.append({
            "inline_data": {
                "mime_type": "image/jpeg",
                "data": image_b64,
            }
        })
    contents.append({"role": "user", "parts": user_parts})

    payload = {
        "system_instruction": {"parts": [{"text": build_system_prompt()}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.7, "maxOutputTokens": 400},
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )

    _net_enter("GEMINI AI", "Menjawab via Gemini API")
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="ignore")
        if err.code in (400, 401, 403):
            raise RuntimeError("API key Gemini tidak valid atau akses ditolak. Periksa lagi di Pengaturan.") from err
        if err.code == 429:
            raise RuntimeError("Kuota API Gemini sedang penuh atau melebihi batas. Coba lagi sebentar.") from err
        raise RuntimeError(f"Gagal menghubungi Gemini (HTTP {err.code}).") from (err if detail else None)
    except urllib.error.URLError as err:
        raise RuntimeError("Tidak dapat terhubung ke server Gemini. Periksa koneksi internetmu.") from err
    finally:
        _net_exit()

    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini tidak mengembalikan jawaban.")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    reply = "".join(p.get("text", "") for p in parts).strip()
    if not reply:
        raise RuntimeError("Jawaban dari Gemini kosong.")
    return reply


_OS_CAM_LOCK = threading.Lock()


def probe_os_camera() -> dict:
    """Mendeteksi ketersediaan modul kamera OS (khususnya Linux Mint /dev/video*)."""
    devices: list[str] = []
    if os.name != "nt":
        for p in sorted(glob.glob("/dev/video*")):
            if os.access(p, os.R_OK):
                devices.append(p)
        if not devices:
            devices = sorted(glob.glob("/dev/video*"))
    has_ffmpeg = bool(shutil.which("ffmpeg"))
    has_fswebcam = bool(shutil.which("fswebcam"))
    has_cv2 = False
    try:
        import importlib.util
        has_cv2 = importlib.util.find_spec("cv2") is not None
    except Exception:
        has_cv2 = False
    available = bool(devices and (has_ffmpeg or has_fswebcam or has_cv2)) if os.name != "nt" else has_cv2
    return {
        "os": os.name,
        "devices": devices,
        "available": available,
        "backends": [b for b, ok in (("ffmpeg", has_ffmpeg), ("fswebcam", has_fswebcam), ("cv2", has_cv2)) if ok],
    }


def capture_os_camera_frame(device_path: str = "") -> bytes | None:
    """Mengambil 1 frame JPEG langsung dari kamera OS (Linux Mint /dev/video*) sebagai fallback WebRTC."""
    with _OS_CAM_LOCK:
        target = device_path.strip() if device_path else ""
        if os.name != "nt":
            devs = sorted(glob.glob("/dev/video*"))
            if not target:
                target = next((d for d in devs if os.access(d, os.R_OK)), devs[0] if devs else "")
            if not target or not Path(target).exists():
                return None

            ffmpeg = shutil.which("ffmpeg")
            if ffmpeg:
                try:
                    proc = subprocess.run(
                        [
                            ffmpeg, "-y", "-loglevel", "error",
                            "-f", "video4linux2", "-i", target,
                            "-frames:v", "1", "-vf", "scale=480:-1",
                            "-f", "image2", "-vcodec", "mjpeg", "pipe:1",
                        ],
                        capture_output=True,
                        timeout=4.0,
                    )
                    if proc.returncode == 0 and proc.stdout and proc.stdout.startswith(b"\xff\xd8"):
                        return proc.stdout
                except Exception:
                    pass

            fswebcam = shutil.which("fswebcam")
            if fswebcam:
                try:
                    proc = subprocess.run(
                        [fswebcam, "-d", target, "-r", "640x480", "--no-banner", "--jpeg", "78", "-"],
                        capture_output=True,
                        timeout=4.0,
                    )
                    if proc.returncode == 0 and proc.stdout and proc.stdout.startswith(b"\xff\xd8"):
                        return proc.stdout
                except Exception:
                    pass

        try:
            import cv2  # type: ignore
            idx = 0
            if target and target.startswith("/dev/video") and target[10:].isdigit():
                idx = int(target[10:])
            cap = cv2.VideoCapture(idx)
            try:
                ok, frame = cap.read()
                if ok and frame is not None:
                    ok_enc, buf = cv2.imencode(".jpg", frame)
                    if ok_enc:
                        return bytes(buf)
            finally:
                cap.release()
        except Exception:
            pass
    return None


def transcribe_audio_clip(audio_b64: str, mime_type: str = "audio/wav", api_key: str = "") -> dict:
    """Mentranskripsi rekaman suara (fallback untuk browser tanpa SpeechRecognition seperti Firefox/Linux Mint)."""
    clean_b64 = audio_b64.split(",", 1)[1] if "," in audio_b64 else audio_b64.strip()
    if not clean_b64:
        return {"ok": False, "error": "Data audio kosong."}

    # 1. Coba SpeechRecognition/Whisper/Vosk offline bila tersedia di Python lokal
    try:
        raw_audio = base64.b64decode(clean_b64, validate=False)
    except Exception:
        return {"ok": False, "error": "Format audio base64 tidak valid."}

    # 2. Gunakan Gemini multimodal audio jika API key tersedia dan internet tidak diputus
    if api_key and not _INTERNET_LOCKED:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{DEFAULT_GEMINI_MODEL}:generateContent"
        payload = {
            "contents": [{
                "role": "user",
                "parts": [
                    {
                        "text": (
                            "Transkripsikan ucapan bahasa Indonesia dalam audio ini secara persis kata per kata. "
                            "Keluarkan HANYA teks ucapannya tanpa tanda kutip atau penjelasan tambahan. "
                            "Jika tidak ada ucapan jelas atau hanya hening, balas persis: KOSONG"
                        )
                    },
                    {"inline_data": {"mime_type": mime_type or "audio/wav", "data": clean_b64}},
                ],
            }],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 120},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST",
        )
        _net_enter("VOICE STT", "Transkripsi suara")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            cands = data.get("candidates") or []
            parts = (cands[0].get("content") or {}).get("parts") or [] if cands else []
            text = "".join(p.get("text", "") for p in parts).strip()
            if not text or text.upper() == "KOSONG":
                return {"ok": True, "text": ""}
            return {"ok": True, "text": text, "engine": "gemini"}
        except Exception as err:
            return {"ok": False, "error": f"Gagal mengenali suara lewat Gemini: {err}"}
        finally:
            _net_exit()

    # 3. Coba pustaka Python speech_recognition jika terpasang
    try:
        import io as _io
        import speech_recognition as sr  # type: ignore
        r = sr.Recognizer()
        with sr.AudioFile(_io.BytesIO(raw_audio)) as src:
            audio_obj = r.record(src)
        if not _INTERNET_LOCKED:
            txt = r.recognize_google(audio_obj, language="id-ID")
            return {"ok": True, "text": txt, "engine": "speech_recognition"}
    except ImportError:
        pass
    except Exception:
        pass

    return {
        "ok": False,
        "no_stt_engine": True,
        "error": "Mikrofon aktif menangkap suara, namun browser ini tidak mendukung Web Speech API bawaan. Gunakan Google Chrome (HTTPS/localhost) atau isi Gemini API Key di Pengaturan.",
    }


class JarvisHandler(BaseHTTPRequestHandler):
    _STATIC_CACHE: dict[str, tuple[float, bytes, bytes]] = {}

    def log_message(self, format: str, *args) -> None:
        if sys.stdout is not None:
            print(f"[Alexa] {self.address_string()} - {format % args}")

    def _read_cached_static(self, file_path: Path) -> tuple[bytes, bytes]:
        key = str(file_path)
        mtime = file_path.stat().st_mtime
        cached = self._STATIC_CACHE.get(key)
        if cached and cached[0] == mtime:
            return cached[1], cached[2]
        raw = file_path.read_bytes()
        gz = gzip.compress(raw, compresslevel=6)
        self._STATIC_CACHE[key] = (mtime, raw, gz)
        return raw, gz

    def _accepts_gzip(self) -> bool:
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        data: bytes,
        extra_headers: dict[str, str] | None = None,
        gzip_data: bytes | None = None,
    ) -> None:
        use_gz = self._accepts_gzip() and len(data) >= 512 and (
            content_type.startswith("text/")
            or "json" in content_type
            or "javascript" in content_type
            or "svg" in content_type
        )
        payload = data
        if use_gz:
            payload = gzip_data if gzip_data is not None else gzip.compress(data, compresslevel=6)

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _send_json(self, status: int, body: dict) -> None:
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", encoded)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            if not INDEX_FILE.exists():
                self._send_json(404, {"error": "File index.html tidak ditemukan."})
                return
            raw, gz = self._read_cached_static(INDEX_FILE)
            self._send_bytes(
                200,
                "text/html; charset=utf-8",
                raw,
                {
                    "Cache-Control": "no-cache",
                    "Permissions-Policy": "microphone=*, camera=*, geolocation=*",
                },
                gzip_data=gz,
            )
            return

        if path == "/manifest.json":
            if not MANIFEST_FILE.exists():
                self._send_json(404, {"error": "File manifest.json tidak ditemukan."})
                return
            raw, gz = self._read_cached_static(MANIFEST_FILE)
            self._send_bytes(
                200,
                "application/manifest+json; charset=utf-8",
                raw,
                {"Cache-Control": "max-age=3600"},
                gzip_data=gz,
            )
            return

        if path == "/sw.js":
            if not SW_FILE.exists():
                self._send_json(404, {"error": "File sw.js tidak ditemukan."})
                return
            raw, gz = self._read_cached_static(SW_FILE)
            self._send_bytes(
                200,
                "application/javascript; charset=utf-8",
                raw,
                {"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
                gzip_data=gz,
            )
            return

        if path == "/icon.svg":
            self._send_bytes(200, "image/svg+xml", ICON_SVG, {"Cache-Control": "max-age=86400"})
            return

        if path == "/icon-192.png":
            self._send_bytes(200, "image/png", build_arc_icon_png(192), {"Cache-Control": "max-age=86400"})
            return

        if path == "/icon-512.png":
            self._send_bytes(200, "image/png", build_arc_icon_png(512), {"Cache-Control": "max-age=86400"})
            return

        if path == "/api/status":
            self._send_json(200, {
                "env_key_configured": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
                "model": DEFAULT_GEMINI_MODEL,
            })
            return

        if path == "/api/memory":
            self._send_json(200, {"memory": load_memory()})
            return

        if path == "/api/agenda":
            self._send_json(200, {"data": load_agenda()})
            return

        if path == "/api/learn/pending":
            self._send_json(200, {"pending_learning": get_pending_learning(), "network_status": get_network_status()})
            return

        if path == "/api/learn/analysis":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            topic_q = (qs.get("topic") or [""])[0].strip()
            self._send_json(200, {"analysis": analyze_learned_knowledge(topic_q)})
            return

        if path == "/api/network/status":
            self._send_json(200, {"network_status": get_network_status()})
            return

        if path == "/api/network/speedtest":
            res = measure_internet_speed()
            self._send_json(200 if res.get("ok") else (423 if res.get("locked") else 502), res)
            return

        if path == "/api/search/status":
            self._send_json(200, {"search_status": file_search.get_search_status()})
            return

        if path == "/api/remote/status":
            self._send_json(200, {"remote": remote_tunnel.get_remote_status(PORT)})
            return

        if path == "/api/camera/probe":
            self._send_json(200, {"camera": probe_os_camera()})
            return

        if path == "/api/camera/snapshot":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            dev = (qs.get("device") or [""])[0].strip()
            frame = capture_os_camera_frame(dev)
            if not frame:
                self._send_json(404, {"error": "Modul kamera OS tidak tersedia atau sedang dipakai aplikasi lain."})
                return
            self._send_bytes(200, "image/jpeg", frame, {"Cache-Control": "no-store"})
            return

        if path == "/api/db/info":
            self._send_json(200, {"db": db_manager.get_db_info()})
            return

        if path == "/api/db/ping":
            info = db_manager.get_db_info()
            self._send_json(200, {
                "app": "alexa-db",
                "host": info["host"],
                "facts_count": info["facts_count"],
                "qa_count": info["qa_count"],
                "agendas_count": info["agendas_count"],
                "notes_count": info["notes_count"],
            })
            return

        if path == "/api/maps/lookup":
            if _INTERNET_LOCKED:
                self._send_json(423, {"ok": False, "error": "Koneksi internet sedang diputus atas perintah mutlak pembuat."})
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            q = (qs.get("q") or [""])[0].strip()
            lat_raw = (qs.get("lat") or [""])[0].strip()
            lon_raw = (qs.get("lon") or [""])[0].strip()
            try:
                lat_val = float(lat_raw) if lat_raw else None
                lon_val = float(lon_raw) if lon_raw else None
            except ValueError:
                lat_val = None
                lon_val = None
            detail = lookup_location_details(query=q, lat=lat_val, lon=lon_val)
            self._send_json(200 if detail.get("ok") else 404, detail)
            return

        if path == "/api/maps/locate":
            if _INTERNET_LOCKED:
                self._send_json(423, {"error": "Koneksi internet sedang diputus atas perintah mutlak pembuat."})
                return
            for geo_url in ("https://ipwho.is/", "https://ipapi.co/json/"):
                try:
                    req = urllib.request.Request(geo_url, headers={"User-Agent": "Alexa-Assistant/1.0"})
                    with urllib.request.urlopen(req, timeout=3.5) as resp:
                        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                    lat = data.get("latitude")
                    lon = data.get("longitude")
                    if lat is not None and lon is not None:
                        city = str(data.get("city") or "").strip()
                        region = str(data.get("region") or data.get("region_name") or "").strip()
                        country = str(data.get("country") or data.get("country_name") or "").strip()
                        self._send_json(200, {
                            "ok": True,
                            "lat": float(lat),
                            "lon": float(lon),
                            "accuracy_m": 1500,
                            "label": ", ".join([p for p in (city, region, country) if p]),
                            "source": "ip_geo",
                        })
                        return
                except Exception:
                    continue
            self._send_json(502, {"ok": False, "error": "Tidak bisa mendeteksi koordinat jaringan saat ini."})
            return

        if path == "/api/db/export":
            self._send_json(200, {
                "app": "alexa-db",
                "memory": load_memory(),
                "agenda": load_agenda(),
            })
            return

        self._send_json(404, {"error": "Halaman tidak ditemukan."})

    def _read_json_body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Content-Length tidak valid."})
            return None

        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(400, {"error": "Ukuran permintaan tidak valid."})
            return None

        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "Format JSON tidak valid."})
            return None

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]

        if path == "/api/memory":
            payload = self._read_json_body()
            if payload is None:
                return
            kind = str(payload.get("kind", "qa")).strip().lower()
            key = _clean_phrase(str(payload.get("key", "")))
            value = str(payload.get("value", "")).strip()
            if kind not in ("facts", "qa") or not key or not value:
                self._send_json(400, {"error": "Isi pertanyaan/fakta dan jawabannya dengan lengkap."})
                return
            memory = load_memory()
            memory[kind][key] = value
            try:
                save_memory(memory)
            except OSError as err:
                self._send_json(500, {"error": f"Gagal menyimpan memori: {err}"})
                return
            self._send_json(200, {"memory": memory})
            return

        if path == "/api/memory/delete":
            payload = self._read_json_body()
            if payload is None:
                return
            kind = str(payload.get("kind", "qa")).strip().lower()
            key = _clean_phrase(str(payload.get("key", "")))
            memory = load_memory()
            if kind in ("facts", "qa") and key in memory[kind]:
                del memory[kind][key]
                try:
                    save_memory(memory)
                except OSError as err:
                    self._send_json(500, {"error": f"Gagal menghapus memori: {err}"})
                    return
            self._send_json(200, {"memory": memory})
            return

        if path == "/api/agenda":
            payload = self._read_json_body()
            if payload is None:
                return
            kind = str(payload.get("kind", "agendas")).strip().lower()
            text = str(payload.get("text", "")).strip()
            if kind not in ("agendas", "notes") or not text:
                self._send_json(400, {"error": "Isi teks agenda atau catatan dengan lengkap."})
                return
            data = load_agenda()
            if kind == "agendas":
                date_str = str(payload.get("date", "")).strip()
                time_str = str(payload.get("time", "")).strip()
                if not date_str and not time_str:
                    date_str, time_str = _parse_date_time(text)
                data["agendas"].append({
                    "id": _next_id(data["agendas"]),
                    "text": text,
                    "date": date_str,
                    "time": time_str,
                    "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                })
                data["agendas"].sort(key=lambda x: (x.get("date") or "9999-99-99", x.get("time") or "99:99", x.get("id", 0)))
            else:
                data["notes"].append({
                    "id": _next_id(data["notes"]),
                    "text": text,
                    "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                })
            try:
                save_agenda(data)
            except OSError as err:
                self._send_json(500, {"error": f"Gagal menyimpan agenda/catatan: {err}"})
                return
            self._send_json(200, {"data": data})
            return

        if path == "/api/agenda/delete":
            payload = self._read_json_body()
            if payload is None:
                return
            kind = str(payload.get("kind", "agendas")).strip().lower()
            item_id = int(payload.get("id", 0) or 0)
            data = load_agenda()
            if kind in ("agendas", "notes"):
                data[kind] = [it for it in data[kind] if int(it.get("id", 0)) != item_id]
                try:
                    save_agenda(data)
                except OSError as err:
                    self._send_json(500, {"error": f"Gagal menghapus item: {err}"})
                    return
            self._send_json(200, {"data": data})
            return

        if path == "/api/learn/approve":
            status, body = execute_approved_learning()
            self._send_json(status, body)
            return

        if path == "/api/network/disconnect":
            net = trigger_absolute_disconnect()
            self._send_json(200, {
                "reply": "Perintah mutlak diterima. Belajar dihentikan dan koneksi internet diputus.",
                "mode": "net_kill",
                "action": "disconnect",
                "pending_learning": None,
                "network_status": net,
            })
            return

        if path == "/api/network/reconnect":
            net = unlock_internet()
            self._send_json(200, {
                "reply": "Kunci internet dibuka kembali atas perintah pembuat.",
                "mode": "net_unlocked",
                "network_status": net,
            })
            return

        if path == "/api/network/speedtest":
            res = measure_internet_speed()
            self._send_json(200 if res.get("ok") else (423 if res.get("locked") else 502), res)
            return

        if path == "/api/db/scan":
            payload = self._read_json_body() if int(self.headers.get("Content-Length", "0") or 0) > 0 else {}
            if payload is None:
                return
            include_lan = bool(payload.get("include_lan", True))
            results = db_manager.scan_local_and_external_drives()
            if include_lan:
                results.extend(db_manager.scan_lan_databases(PORT))
            self._send_json(200, {"found": results, "db": db_manager.get_db_info()})
            return

        if path == "/api/remote/ngrok/token":
            payload = self._read_json_body()
            if payload is None:
                return
            token = str(payload.get("authtoken", "")).strip()
            res = remote_tunnel.set_ngrok_authtoken(token)
            st = remote_tunnel.get_remote_status(PORT)
            if not res.get("ok"):
                self._send_json(400, {"error": res.get("error") or "Gagal menyimpan authtoken ngrok.", "remote": st})
                return
            self._send_json(200, {"ok": True, "reply": "Authtoken ngrok berhasil disimpan.", "remote": st})
            return

        if path == "/api/remote/start":
            payload = self._read_json_body() if int(self.headers.get("Content-Length", "0") or 0) > 0 else {}
            if payload is None:
                return
            provider = str(payload.get("provider", "auto")).strip().lower()
            domain = str(payload.get("domain", "")).strip()
            authtoken = str(payload.get("authtoken", "")).strip()
            if provider == "ngrok":
                res = remote_tunnel.start_ngrok_tunnel(PORT, domain=domain, authtoken=authtoken)
            elif provider == "cloudflare":
                res = remote_tunnel.start_cloudflare_tunnel(PORT)
            elif provider == "funnel":
                res = remote_tunnel.start_tailscale_serve(PORT, public_funnel=True)
            elif provider == "tailscale":
                res = remote_tunnel.start_tailscale_serve(PORT, public_funnel=False)
            else:
                if remote_tunnel.find_ngrok() and (remote_tunnel.has_ngrok_authtoken() or authtoken):
                    res = remote_tunnel.start_ngrok_tunnel(PORT, domain=domain, authtoken=authtoken)
                else:
                    ts_info = remote_tunnel.get_tailscale_info(PORT)
                    if ts_info.get("installed") and ts_info.get("running"):
                        res = remote_tunnel.start_tailscale_serve(PORT, public_funnel=False)
                    else:
                        res = remote_tunnel.start_cloudflare_tunnel(PORT)
            st = remote_tunnel.get_remote_status(PORT)
            if not res.get("ok"):
                self._send_json(400, {
                    "error": res.get("error") or "Gagal mengaktifkan akses jarak jauh.",
                    "needs_authtoken": bool(res.get("needs_authtoken", False)),
                    "remote": st,
                })
                return
            url = res.get("url") or st.get("primary_url", "")
            self._send_json(200, {
                "ok": True,
                "url": url,
                "reply": f"Hosting jarak jauh HTTPS aktif. Buka link ini dari mana saja: {url}" if url else "Hosting jarak jauh HTTPS diaktifkan.",
                "remote": st,
            })
            return

        if path == "/api/remote/stop":
            payload = self._read_json_body() if int(self.headers.get("Content-Length", "0") or 0) > 0 else {}
            if payload is None:
                return
            provider = str(payload.get("provider", "all")).strip().lower()
            if provider in ("all", "ngrok"):
                remote_tunnel.stop_ngrok_tunnel()
            if provider in ("all", "tailscale", "funnel"):
                remote_tunnel.stop_tailscale_serve(PORT)
            if provider in ("all", "cloudflare"):
                remote_tunnel.stop_cloudflare_tunnel()
            st = remote_tunnel.get_remote_status(PORT)
            self._send_json(200, {
                "ok": True,
                "reply": "Hosting / akses jarak jauh HTTPS telah dimatikan.",
                "remote": st,
            })
            return

        if path == "/api/voice/transcribe":
            payload = self._read_json_body()
            if payload is None:
                return
            audio_b64 = str(payload.get("audio_b64", "")).strip()
            mime_type = str(payload.get("mime_type", "audio/wav")).strip()
            user_key = str(payload.get("api_key", "")).strip()
            env_key = os.environ.get("GEMINI_API_KEY", "").strip()
            res = transcribe_audio_clip(audio_b64, mime_type=mime_type, api_key=user_key or env_key)
            self._send_json(200, res)
            return

        if path == "/api/db/select":
            payload = self._read_json_body()
            if payload is None:
                return
            db_dir = str(payload.get("db_dir", "")).strip()
            copy_current = bool(payload.get("copy_current", False))
            try:
                info = db_manager.switch_db_dir(db_dir, copy_current=copy_current)
            except (ValueError, OSError) as err:
                self._send_json(400, {"error": f"Gagal memindahkan folder database: {err}"})
                return
            self._send_json(200, {"db": info, "memory": load_memory(), "data": load_agenda()})
            return

        if path == "/api/db/browse":
            if os.name != "nt":
                for cmd in (
                    ["zenity", "--file-selection", "--directory", "--title=Pilih Folder Penyimpanan Database Alexa"],
                    ["kdialog", "--getexistingdirectory", str(Path.home())],
                ):
                    if shutil.which(cmd[0]):
                        try:
                            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                            if proc.returncode == 0 and proc.stdout.strip():
                                self._send_json(200, {"path": proc.stdout.strip()})
                                return
                            if proc.returncode == 1:
                                self._send_json(200, {"path": ""})
                                return
                        except Exception:
                            pass
            try:
                code = (
                    "import tkinter as tk; from tkinter import filedialog; "
                    "r=tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
                    "p=filedialog.askdirectory(title='Pilih Folder Penyimpanan Database Alexa'); "
                    "print(p or ''); r.destroy()"
                )
                proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
                chosen = (proc.stdout or "").strip()
                if proc.returncode != 0:
                    self._send_json(400, {"error": "Dialog folder tidak tersedia di perangkat ini. Ketik alamat folder secara manual."})
                    return
                self._send_json(200, {"path": chosen})
            except Exception:
                self._send_json(400, {"error": "Tidak bisa membuka dialog folder. Ketik alamat folder secara manual."})
            return

        if path == "/api/db/sync":
            payload = self._read_json_body()
            if payload is None:
                return
            remote_url = str(payload.get("remote_url", "")).strip()
            if not remote_url:
                self._send_json(400, {"error": "Masukkan alamat IP/URL komputer lain (mis. http://192.168.1.10:8000)."})
                return
            try:
                info = db_manager.sync_from_remote(remote_url)
            except RuntimeError as err:
                self._send_json(502, {"error": str(err)})
                return
            self._send_json(200, {"db": info, "memory": load_memory(), "data": load_agenda()})
            return

        if path == "/api/search/start":
            payload = self._read_json_body()
            if payload is None:
                return
            query = str(payload.get("query", "")).strip()
            kind = str(payload.get("kind", "all")).strip().lower()
            if kind not in ("all", "file", "folder"):
                kind = "all"
            try:
                st = file_search.start_file_search(query, kind=kind)
            except ValueError as err:
                self._send_json(400, {"error": str(err)})
                return
            self._send_json(200, {"search_status": st})
            return

        if path == "/api/search/stop":
            st = file_search.cancel_file_search()
            self._send_json(200, {
                "reply": "Perintah mutlak diterima. Pencarian file dan folder dihentikan.",
                "mode": "search_stopped",
                "search_status": st,
            })
            return

        if path == "/api/os/open":
            payload = self._read_json_body()
            if payload is None:
                return
            target_str = str(payload.get("path", "")).strip()
            if not target_str:
                self._send_json(400, {"error": "Alamat file atau folder kosong."})
                return
            target = Path(target_str)
            if not target.exists():
                self._send_json(404, {"error": f"Tidak ditemukan: {target_str}"})
                return
            ok, detail = file_search.open_path_on_os(target)
            if not ok:
                self._send_json(500, {"error": f"Gagal membuka: {detail}"})
                return
            self._send_json(200, {"reply": f"Membuka {target.name or detail}.", "opened": detail})
            return

        if path == "/api/chrome/open":
            payload = self._read_json_body()
            if payload is None:
                return
            query = str(payload.get("query", "")).strip() or "https://www.google.com"
            if _INTERNET_LOCKED:
                self._send_json(423, {
                    "error": "Koneksi internet sedang diputus atas perintah mutlak pembuat.",
                    "network_status": get_network_status(),
                })
                return
            launched, url, exe = file_search.open_in_chrome(query)
            self._send_json(200, {
                "reply": f"Membuka Google Chrome untuk: {query}." if launched else f"Menyiapkan tautan Chrome untuk: {query}.",
                "launched_local": launched,
                "chrome_path": exe,
                "action": "open_url",
                "url": url,
            })
            return

        if path == "/api/learn/deny":
            prev = clear_pending_learning()
            topic = prev["topic"] if prev else "tersebut"
            self._send_json(200, {
                "reply": f"Baik pemilik, akses internet untuk mempelajari {topic} ditolak.",
                "mode": "learn_denied",
                "pending_learning": None,
                "network_status": get_network_status(),
            })
            return

        if path == "/api/learn/analysis":
            payload = self._read_json_body() if int(self.headers.get("Content-Length", "0") or 0) > 0 else {}
            if payload is None:
                return
            topic_q = str(payload.get("topic", "")).strip()
            result = analyze_learned_knowledge(topic_q)
            self._send_json(200, {
                "reply": result["reply"],
                "mode": "learn_analysis",
                "analysis": result,
            })
            return

        if path == "/api/learn/delete":
            global _SESSION_LEARNED_COUNT, _LAST_LEARNED_TITLE
            payload = self._read_json_body()
            if payload is None:
                return
            delete_all = bool(payload.get("all", False))
            title = str(payload.get("title", "")).strip()
            memory = load_memory()
            changed_mem = False

            with _NET_LOCK:
                if delete_all:
                    for item in list(_SESSION_LEARNED_ITEMS):
                        t_low = str(item.get("title", "")).strip().lower()
                        s_val = str(item.get("summary", "")).strip()
                        if t_low and t_low in memory["facts"]:
                            del memory["facts"][t_low]
                            changed_mem = True
                        if s_val:
                            for k in [k for k, v in memory["facts"].items() if v == s_val]:
                                del memory["facts"][k]
                                changed_mem = True
                    _SESSION_LEARNED_ITEMS.clear()
                    _SESSION_LEARNED_COUNT = 0
                    _LAST_LEARNED_TITLE = ""
                elif title:
                    t_low = title.lower()
                    removed_summaries = {
                        str(it.get("summary", "")).strip()
                        for it in _SESSION_LEARNED_ITEMS
                        if str(it.get("title", "")).strip().lower() == t_low
                    }
                    _SESSION_LEARNED_ITEMS[:] = [
                        it for it in _SESSION_LEARNED_ITEMS
                        if str(it.get("title", "")).strip().lower() != t_low
                    ]
                    _SESSION_LEARNED_COUNT = len(_SESSION_LEARNED_ITEMS)
                    _LAST_LEARNED_TITLE = _SESSION_LEARNED_ITEMS[-1]["title"] if _SESSION_LEARNED_ITEMS else ""
                    if t_low in memory["facts"]:
                        del memory["facts"][t_low]
                        changed_mem = True
                    for k in [k for k, v in memory["facts"].items() if v in removed_summaries]:
                        del memory["facts"][k]
                        changed_mem = True
                else:
                    self._send_json(400, {"error": "Tentukan judul materi atau pilih hapus semua."})
                    return

            if changed_mem:
                try:
                    save_memory(memory)
                except OSError as err:
                    self._send_json(500, {"error": f"Gagal memperbarui memori: {err}"})
                    return
            self._send_json(200, {
                "network_status": get_network_status(),
                "memory": memory,
            })
            return

        if path != "/api/chat":
            self._send_json(404, {"error": "Endpoint tidak ditemukan."})
            return

        payload = self._read_json_body()
        if payload is None:
            return

        message = str(payload.get("message", "")).strip()
        history = payload.get("history") if isinstance(payload.get("history"), list) else []
        requested_mode = str(payload.get("mode", "")).strip().lower()
        user_key = str(payload.get("api_key", "")).strip()
        env_key = os.environ.get("GEMINI_API_KEY", "").strip()
        api_key = user_key or env_key

        image_raw = str(payload.get("image", "")).strip()
        image_b64 = ""
        if image_raw:
            if image_raw.startswith("data:image/jpeg;base64,"):
                image_b64 = image_raw.split(",", 1)[1]
            elif "," not in image_raw:
                image_b64 = image_raw
        owner_visible = bool(payload.get("owner_visible", False))
        camera_active = bool(payload.get("camera_active", False))

        if not message:
            self._send_json(400, {"error": "Pesan kosong."})
            return

        lower_msg = message.lower()

        # 0. PERINTAH MUTLAK: berhenti mencari file/folder seketika
        if STOP_SEARCH_REGEX.search(message):
            st = file_search.cancel_file_search()
            self._send_json(200, {
                "reply": "Perintah mutlak diterima. Pencarian file dan folder dihentikan.",
                "mode": "search_stopped",
                "search_status": st,
            })
            return

        # 0b. PERINTAH MUTLAK: berhenti belajar & putus koneksi internet seketika
        if ABSOLUTE_DISCONNECT_REGEX.search(message):
            net = trigger_absolute_disconnect()
            self._send_json(200, {
                "reply": "Perintah mutlak diterima. Belajar dihentikan dan koneksi internet diputus.",
                "mode": "net_kill",
                "action": "disconnect",
                "pending_learning": None,
                "network_status": net,
            })
            return

        # Membuka kembali koneksi internet atas perintah pembuat
        if RECONNECT_INTERNET_REGEX.search(message):
            net = unlock_internet()
            self._send_json(200, {
                "reply": "Kunci internet dibuka kembali atas perintah pembuat.",
                "mode": "net_unlocked",
                "network_status": net,
            })
            return

        # Cek status seluruh fitur sistem & beritahu pembuat
        if CHECK_ALL_STATUS_REGEX.search(message):
            db_info = db_manager.get_db_info()
            net_info = get_network_status()
            search_info = file_search.get_search_status()
            self._send_json(200, {
                "reply": "Sedang memeriksa status seluruh fitur Alexa.",
                "mode": "status_check",
                "action": "check_all_status",
                "network_status": net_info,
                "search_status": search_info,
                "server_status": {
                    "db": db_info,
                    "network": net_info,
                    "search": search_info,
                    "gemini_configured": bool(api_key),
                },
            })
            return

        # Cek kecepatan jaringan / internet
        if SPEED_CHECK_REGEX.search(message):
            res = measure_internet_speed()
            self._send_json(200, {
                "reply": res.get("reply") or res.get("error") or "Selesai mengecek jaringan.",
                "mode": "speedtest",
                "speed_result": res,
                "network_status": res.get("network_status", get_network_status()),
            })
            return

        # Tindak lanjuti izin belajar dari internet bila ada permintaan yang menunggu
        pending_now = get_pending_learning()
        if pending_now is not None:
            if APPROVE_LEARN_REGEX.match(message.strip()):
                status, body = execute_approved_learning()
                self._send_json(status, body)
                return
            if DENY_LEARN_REGEX.match(message.strip()):
                clear_pending_learning()
                self._send_json(200, {
                    "reply": f"Baik pemilik, saya tidak jadi mengakses internet untuk mempelajari {pending_now['topic']}.",
                    "mode": "learn_denied",
                    "pending_learning": None,
                })
                return

        # Perintah kontrol kamera depan lewat suara
        if re.search(r"\b(nyalakan|aktifkan|buka|hidupkan)\s+kamera\b", lower_msg):
            self._send_json(200, {"reply": "Siap, mengaktifkan kamera depan untuk melihatmu.", "mode": "camera", "action": "camera_on"})
            return
        if re.search(r"\b(matikan|tutup|nonaktifkan)\s+kamera\b", lower_msg):
            self._send_json(200, {"reply": "Siap, kamera depan dimatikan.", "mode": "camera", "action": "camera_off"})
            return

        # Perintah langsung OFF saat pengguna bilang "standby"
        if re.search(r"\b(stand\s*by|standby|stenby|stenbai)\b", message, flags=re.IGNORECASE):
            self._send_json(200, {"reply": "Siap, saya off.", "mode": "standby_off", "action": "off"})
            return

        # Cek perintah agenda & catatan offline terlebih dulu
        agenda_result = try_agenda_note_command(message)
        if agenda_result is not None:
            reply, updated = agenda_result
            self._send_json(200, {"reply": reply, "mode": "agenda", "agenda_updated": updated})
            return

        # Perintah akses jarak jauh HTTPS (Ngrok / Tailscale Serve / Cloudflare Tunnel)
        if REMOTE_ACCESS_REGEX.match(message.strip()):
            if re.search(r"\b(matikan|hentikan|tutup)\b", lower_msg):
                remote_tunnel.stop_ngrok_tunnel()
                remote_tunnel.stop_tailscale_serve(PORT)
                remote_tunnel.stop_cloudflare_tunnel()
                st = remote_tunnel.get_remote_status(PORT)
                self._send_json(200, {
                    "reply": "Siap pemilik, hosting akses jarak jauh HTTPS sudah dimatikan.",
                    "mode": "remote",
                    "action": "remote_update",
                    "remote": st,
                })
                return
            if re.search(r"\b(cek|lihat|status|link)\b", lower_msg):
                st = remote_tunnel.get_remote_status(PORT)
                active = st.get("active_urls") or []
                if active:
                    msg = f"Hosting akses jarak jauh HTTPS sedang aktif di {active[0]['url']}."
                elif st["tailscale"].get("https_url"):
                    msg = f"Tailscale siap di {st['tailscale']['https_url']}, atau aktifkan Hosting Ngrok di panel Akses Jarak Jauh."
                else:
                    msg = "Hosting jarak jauh belum aktif. Buka panel Akses Jarak Jauh untuk menyalakan ngrok."
                self._send_json(200, {
                    "reply": msg,
                    "mode": "remote",
                    "action": "remote_update",
                    "remote": st,
                })
                return
            if "ngrok" in lower_msg:
                res = remote_tunnel.start_ngrok_tunnel(PORT)
            elif "cloudflare" in lower_msg:
                res = remote_tunnel.start_cloudflare_tunnel(PORT)
            elif "funnel" in lower_msg:
                res = remote_tunnel.start_tailscale_serve(PORT, public_funnel=True)
            else:
                if remote_tunnel.find_ngrok() and remote_tunnel.has_ngrok_authtoken():
                    res = remote_tunnel.start_ngrok_tunnel(PORT)
                else:
                    ts_info = remote_tunnel.get_tailscale_info(PORT)
                    res = (
                        remote_tunnel.start_tailscale_serve(PORT, public_funnel=False)
                        if ts_info.get("installed") and ts_info.get("running")
                        else remote_tunnel.start_cloudflare_tunnel(PORT)
                    )
            st = remote_tunnel.get_remote_status(PORT)
            if not res.get("ok"):
                self._send_json(200, {
                    "reply": res.get("error") or "Gagal mengaktifkan akses jarak jauh.",
                    "mode": "remote",
                    "action": "remote_update",
                    "remote": st,
                })
                return
            url = res.get("url") or st.get("primary_url", "")
            self._send_json(200, {
                "reply": f"Hosting HTTPS aktif di {url}. Sekarang bisa dibuka dari tablet Android atau komputer mana saja." if url else "Hosting HTTPS aktif.",
                "mode": "remote",
                "action": "remote_update",
                "remote": st,
            })
            return

        # Perintah koneksi / kontrol smartwatch SKMEI DM56
        if WATCH_COMMAND_REGEX.match(message.strip()):
            if re.search(r"\b(putus|lepas)\b", lower_msg):
                self._send_json(200, {
                    "reply": "Memutus sambungan Bluetooth smartwatch SKMEI DM56.",
                    "mode": "smartwatch",
                    "action": "watch_disconnect",
                })
                return
            if re.search(r"\b(bunyikan|cari|notifikasi)\b", lower_msg):
                self._send_json(200, {
                    "reply": "Mengirim sinyal panggilan notifikasi ke smartwatch SKMEI DM56.",
                    "mode": "smartwatch",
                    "action": "watch_ping",
                })
                return
            if re.search(r"\bcek\b", lower_msg):
                self._send_json(200, {
                    "reply": "Memeriksa status sambungan smartwatch SKMEI DM56.",
                    "mode": "smartwatch",
                    "action": "watch_status",
                })
                return
            self._send_json(200, {
                "reply": "Menyiapkan koneksi Bluetooth ke smartwatch SKMEI DM56. Ketuk Hubungkan SKMEI DM56 bila dialog Bluetooth muncul.",
                "mode": "smartwatch",
                "action": "watch_connect",
            })
            return

        # Cek perintah Google Maps / Peta / Cari Lokasi & Denah
        maps_match = MAPS_COMMAND_REGEX.match(message.strip())
        # Hindari bentrok dengan cari file/folder, gambar/aplikasi, atau cari di memori belajar eksplisit
        if maps_match and not (
            FILE_SEARCH_REGEX.match(message.strip())
            or IMAGE_OR_APP_SEARCH_REGEX.match(message.strip())
            or EXPLICIT_LEARN_REGEX.search(message)
        ):
            query = (maps_match.group(1) or maps_match.group(2) or maps_match.group(3) or "").strip().rstrip(".!?")
            query = re.sub(r"^(?:lokasi|alamat|letak|denah|tempat)\s+", "", query, flags=re.IGNORECASE).strip()
            query = re.sub(r"\s+(?:di\s+google\s+maps|di\s+maps|di\s+peta|dong|ya|sekarang)$", "", query, flags=re.IGNORECASE).strip()
            is_route = bool(re.search(r"\b(rute|jalan|arah|arahkan)\b", lower_msg))
            use_gps = (not query) or bool(re.search(r"\b(lokasi\s+saya|posisi\s+saya|di\s+mana\s+saya|dimana\s+saya|saya|koordinat\s+saya|sekarang)\b", query, re.IGNORECASE))
            if use_gps and not is_route:
                query = ""
            if _INTERNET_LOCKED:
                label = f"Google Maps {query}" if query else "Google Maps lokasi saat ini"
                pending_item = set_pending_learning(
                    label,
                    message,
                    action_type="maps",
                    extra={"query": query, "use_gps": use_gps, "is_route": is_route},
                )
                self._send_json(200, {
                    "reply": f"Koneksi internet sedang diputus. Apakah pemilik mengizinkan saya mengakses internet untuk menampilkan denah {label}? Katakan diizinkan untuk langsung membukanya.",
                    "mode": "learn_permission",
                    "pending_learning": pending_item,
                    "network_status": get_network_status(),
                })
                return
            detail = lookup_location_details(query) if query else {"ok": False}
            if detail.get("ok"):
                prefix = f"Menampilkan denah rute akurat ke {query}. " if is_route else "Menampilkan denah lokasi di Google Maps. "
                reply_msg = prefix + detail["spoken_detail"]
            elif is_route and query:
                reply_msg = f"Menampilkan denah rute akurat Google Maps ke {query} di layar bawah Mode Lokal."
            elif query:
                reply_msg = f"Menampilkan denah lokasi {query} di layar Google Maps."
            else:
                reply_msg = "Mendeteksi lokasi Anda dan menampilkan denahnya secara rinci di Google Maps."
            self._send_json(200, {
                "reply": reply_msg,
                "mode": "maps",
                "action": "show_maps",
                "maps_query": query,
                "maps_lat": detail.get("lat"),
                "maps_lon": detail.get("lon"),
                "maps_detail": detail if detail.get("ok") else None,
                "use_gps": use_gps,
                "is_route": is_route,
                "network_status": get_network_status(),
            })
            return

        # Cek perintah buka YouTube & putar musik / apapun langsung di YouTube
        yt_match = YOUTUBE_COMMAND_REGEX.match(message.strip())
        if yt_match:
            query = (yt_match.group(1) or yt_match.group(2) or yt_match.group(3) or "").strip().rstrip(".!?")
            query = re.sub(r"\s+(?:di\s+youtube|lewat\s+youtube|dong|ya|sekarang)$", "", query, flags=re.IGNORECASE).strip()
            if _INTERNET_LOCKED:
                label = f"putar {query} di YouTube" if query else "buka YouTube"
                pending_item = set_pending_learning(
                    label,
                    message,
                    action_type="youtube",
                    extra={"query": query},
                )
                self._send_json(200, {
                    "reply": f"Koneksi internet sedang diputus. Apakah pemilik mengizinkan saya terhubung ke internet untuk {label}? Katakan diizinkan untuk langsung membukanya, atau katakan tolak.",
                    "mode": "learn_permission",
                    "pending_learning": pending_item,
                    "network_status": get_network_status(),
                })
                return
            launched, url, _, is_direct = file_search.open_youtube(query, autoplay=True)
            if not query:
                msg = "Membuka YouTube langsung di browser."
            elif is_direct:
                msg = f"Membuka YouTube dan langsung memutar {query}."
            else:
                msg = f"Membuka YouTube untuk mencari dan memutar {query}."
            self._send_json(200, {
                "reply": msg,
                "mode": "youtube",
                "action": "open_url",
                "url": url,
                "launched_local": launched,
                "network_status": get_network_status(),
            })
            return

        # Cek pencarian gambar atau aplikasi di internet -> langsung buka tab baru di browser/Chrome
        media_match = IMAGE_OR_APP_SEARCH_REGEX.match(message.strip())
        if media_match:
            raw_type = media_match.group(1).lower()
            search_type = "image" if raw_type in ("gambar", "foto", "image") else "app"
            query = media_match.group(2).strip().rstrip(".!?")
            query = re.sub(r"\s+(?:di\s+internet|di\s+google|di\s+chrome|lewat\s+chrome|dong|ya)$", "", query, flags=re.IGNORECASE).strip()
            if not query:
                self._send_json(400, {"error": f"Sebutkan {raw_type} yang ingin dicari."})
                return
            if _INTERNET_LOCKED:
                label = "gambar" if search_type == "image" else "aplikasi"
                pending_item = set_pending_learning(
                    f"{label} {query}",
                    message,
                    action_type="image_app",
                    extra={"query": query, "search_type": search_type},
                )
                self._send_json(200, {
                    "reply": f"Koneksi internet sedang diputus. Apakah pemilik mengizinkan saya terhubung ke internet untuk mencari {label} {query}? Katakan diizinkan untuk langsung membukanya.",
                    "mode": "learn_permission",
                    "pending_learning": pending_item,
                    "network_status": get_network_status(),
                })
                return
            launched, url, _ = file_search.open_in_chrome(query, search_type=search_type)
            label = "gambar" if search_type == "image" else "aplikasi"
            msg = f"Membuka tab baru di browser untuk mencari {label} {query}."
            self._send_json(200, {
                "reply": msg,
                "mode": "chrome",
                "action": "open_url",
                "url": url,
                "launched_local": launched,
            })
            return

        # Cek akses / cari data melalui aplikasi Google Chrome
        chrome_match = CHROME_SEARCH_REGEX.match(message.strip())
        if chrome_match:
            target = chrome_match.group(1).strip().rstrip(".!?")
            if not target:
                target = "https://www.google.com"
            if _INTERNET_LOCKED:
                pending_item = set_pending_learning(
                    target,
                    message,
                    action_type="chrome",
                    extra={"target": target},
                )
                self._send_json(200, {
                    "reply": f"Koneksi internet sedang diputus. Apakah pemilik mengizinkan saya terhubung ke internet untuk membuka Chrome ke {target}? Katakan diizinkan untuk langsung membukanya.",
                    "mode": "learn_permission",
                    "pending_learning": pending_item,
                    "network_status": get_network_status(),
                })
                return
            launched, url, _ = file_search.open_in_chrome(target)
            msg = (
                f"Membuka Google Chrome untuk mengakses {target}."
                if target == "https://www.google.com" or target.startswith(("http", "www."))
                else f"Membuka Google Chrome untuk mencari {target}."
            )
            if not launched:
                msg += " Ketuk tombol buka Chrome jika belum terbuka otomatis."
            self._send_json(200, {
                "reply": msg,
                "mode": "chrome",
                "action": "open_url",
                "url": url,
                "launched_local": launched,
            })
            return

        # Cek perintah buka / cari data di internet -> langsung buka tab browser di komputer pemilik
        web_match = WEB_OPEN_SEARCH_REGEX.match(message.strip())
        if web_match:
            target = (web_match.group(1) or web_match.group(2) or "").strip().rstrip(".!?")
            target = re.sub(r"\s+(?:di\s+internet|di\s+google|di\s+browser|dong|ya)$", "", target, flags=re.IGNORECASE).strip()
            if not target:
                target = "https://www.google.com"
            if _INTERNET_LOCKED:
                pending_item = set_pending_learning(
                    target,
                    message,
                    action_type="chrome",
                    extra={"target": target},
                )
                self._send_json(200, {
                    "reply": f"Koneksi internet sedang diputus. Apakah pemilik mengizinkan saya terhubung ke internet untuk mencari {target}? Katakan diizinkan untuk langsung membukanya, atau katakan tolak.",
                    "mode": "learn_permission",
                    "pending_learning": pending_item,
                    "network_status": get_network_status(),
                })
                return
            launched, url, _ = file_search.open_in_chrome(target)
            msg = f"Membuka browser di komputer pemilik untuk mencari {target}."
            self._send_json(200, {
                "reply": msg,
                "mode": "chrome",
                "action": "open_url",
                "url": url,
                "launched_local": launched,
                "network_status": get_network_status(),
            })
            return

        # Cek membuka folder / file langsung di OS (Windows/Linux) meski di luar aplikasi
        open_path_match = OPEN_PATH_REGEX.match(message.strip())
        if open_path_match:
            raw_kind = open_path_match.group(1).lower()
            kind = "folder" if raw_kind in ("folder", "direktori") else "file"
            target_name = open_path_match.group(2).strip().rstrip(".!?")
            target_name = re.sub(r"\s+(?:di\s+komputer(?:\s+saya)?|di\s+pc|di\s+laptop|dong|ya)$", "", target_name, flags=re.IGNORECASE).strip()

            found_path = file_search.resolve_known_folder(target_name) if kind == "folder" else (
                Path(target_name).expanduser() if Path(target_name).expanduser().exists() else None
            )
            if found_path is None:
                found_path = file_search.find_quick_match(target_name, kind=kind)

            if found_path is not None and found_path.exists():
                ok, detail = file_search.open_path_on_os(found_path)
                if ok:
                    self._send_json(200, {
                        "reply": f"Membuka {kind} {found_path.name or detail}.",
                        "mode": "os_open",
                        "opened": detail,
                    })
                    return
                self._send_json(500, {"error": f"Gagal membuka {kind}: {detail}"})
                return

            # Jika belum ketemu cepat, mulai pencarian latar belakang
            st = file_search.start_file_search(target_name, kind=kind)
            self._send_json(200, {
                "reply": f"{kind.capitalize()} {target_name} belum langsung terlihat, saya mulai mencarinya di komputer ini.",
                "mode": "file_search",
                "search_status": st,
            })
            return

        # Cek membuka aplikasi desktop/sistem di luar aplikasi Alexa
        open_app_match = OPEN_APP_REGEX.match(message.strip())
        if open_app_match:
            app_name = open_app_match.group(1).strip()
            ok, detail = file_search.open_app_on_os(app_name)
            if ok:
                self._send_json(200, {"reply": f"Membuka {app_name}.", "mode": "os_open", "opened": detail})
                return
            self._send_json(500, {"error": f"Gagal membuka {app_name}: {detail}"})
            return

        # Cek perintah mencari file atau folder di komputer (Windows / Linux)
        file_match = FILE_SEARCH_REGEX.match(message.strip())
        if file_match:
            raw_kind = file_match.group(1).lower()
            kind = "folder" if raw_kind in ("folder", "direktori") else "file"
            query = file_match.group(2).strip().rstrip(".!?")
            query = re.sub(r"\s+(?:di\s+komputer(?:\s+saya)?|di\s+pc|di\s+laptop|di\s+windows|di\s+linux|dong|ya)$", "", query, flags=re.IGNORECASE).strip()
            if not query:
                self._send_json(400, {"error": "Sebutkan nama file atau folder yang ingin dicari."})
                return
            st = file_search.start_file_search(query, kind=kind)
            self._send_json(200, {
                "reply": f"Siap, saya mulai mencari {kind} bernama {query} di komputer ini. Katakan berhenti mencari kapan saja untuk menghentikannya.",
                "mode": "file_search",
                "search_status": st,
            })
            return

        # Cek pertanyaan cara membuka/memakai Alexa di smartwatch SKMEI DM56
        if re.search(r"\b(skmei|dm\s*56|smartwatch)\b", lower_msg) and re.search(r"\b(cara|buka|install|pasang|pakai|hubung|sambung|gunakan)\b", lower_msg):
            self._send_json(200, {
                "reply": (
                    "Smartwatch SKMEI DM56 memakai sistem RTOS GloryFitPro tanpa browser di jam, sehingga aplikasi web tidak bisa diinstal langsung di layar jam. "
                    "Namun Alexa tetap bisa dipakai lewat DM56 dengan cara: satu, hubungkan DM56 ke HP lewat GloryFitPro dan aktifkan Bluetooth Audio Call jam di pengaturan Bluetooth HP. "
                    "Dua, buka Alexa di HP atau PC dan aktifkan mode panggil Alexa. Tiga, pilih mic Bluetooth DM56 di Pengaturan Alexa dan aktifkan notifikasi aplikasi di GloryFitPro, "
                    "lalu panggil Alexa langsung dari mikrofon jam agar suara jawaban terdengar di speaker jam dan notifikasi muncul di layar DM56."
                ),
                "mode": "smartwatch",
                "action": "watch_guide",
            })
            return

        # Cek permintaan analisa materi yang sudah dipelajari (bisa offline maupun topik khusus)
        analyze_match = ANALYZE_LEARNED_REGEX.match(message.strip())
        if analyze_match:
            focus = (analyze_match.group(1) or analyze_match.group(2) or analyze_match.group(3) or "").strip()
            # Hindari match kalimat pendek seperti hanya "analisa" jika ada kata kunci lain yang lebih cocok
            analysis = analyze_learned_knowledge(focus)
            # Jika Mode Gemini aktif & internet terbuka, perkaya analisa dengan Gemini
            if requested_mode != "local" and api_key and not _INTERNET_LOCKED and analysis.get("items"):
                try:
                    mem_snapshot = "\n".join(
                        f"- [{it['category']}] {it['title']}: {it['summary']}"
                        for it in analysis["items"][:12]
                    )
                    prompt = (
                        f"Berdasarkan data yang sudah saya pelajari berikut:\n{mem_snapshot}\n\n"
                        f"Permintaan pemilik: {message}\n"
                        "Berikan analisa mendalam yang ringkas (tema utama, pola/hubungan antar topik, dan saran pendalaman) dalam bahasa Indonesia yang enak dibacakan."
                    )
                    gemini_reply = call_gemini(prompt, [], api_key)
                    if gemini_reply:
                        analysis["reply"] = gemini_reply
                except Exception:
                    pass
            self._send_json(200, {
                "reply": analysis["reply"],
                "mode": "learn_analysis",
                "analysis": analysis,
                "network_status": get_network_status(),
            })
            return

        # Cek perintah belajar/memori offline
        mem_result = try_memory_command(message)
        if mem_result is not None:
            reply, updated = mem_result
            self._send_json(200, {"reply": reply, "mode": "memory", "memory_updated": updated})
            return

        # Permintaan eksplisit belajar dari internet -> langsung terhubung & pelajari semua hal
        if EXPLICIT_LEARN_REGEX.search(message) or BROAD_LEARN_REGEX.match(message.strip()):
            broad = bool(BROAD_LEARN_REGEX.match(message.strip()))
            topic = "" if broad else extract_learn_topic(message)
            if not broad and re.fullmatch(r"(semua|semua\s+hal|apa\s+saja|segalanya|hal\s+baru|pengetahuan\s+umum)", topic.lower()):
                broad = True
                topic = ""
            status, body = start_autonomous_learning(topic=topic, broad=broad)
            self._send_json(status, body)
            return

        if requested_mode != "local" and api_key:
            with _NET_LOCK:
                locked = _INTERNET_LOCKED
            if locked:
                self._send_json(200, {
                    "reply": "Koneksi internet sedang diputus atas perintah mutlak pembuat. Saya tetap menjawab dari memori lokal.",
                    "mode": "net_locked",
                    "network_status": get_network_status(),
                })
                return
            try:
                reply = call_gemini(message, history, api_key, image_b64=image_b64)
                self._send_json(200, {"reply": reply, "mode": "gemini", "network_status": get_network_status()})
                return
            except RuntimeError as err:
                self._send_json(502, {"error": str(err), "network_status": get_network_status()})
                return

        # Respons lokal khusus pertanyaan visual / melihat pemilik
        if re.search(r"\b(lihat\s+saya|kelihatan|terlihat|apa\s+yang\s+saya\s+pegang|warna\s+baju|penampilan|siapa\s+di\s+depan|cek\s+wajah|apakah\s+kamu\s+lihat)\b", lower_msg):
            if not camera_active:
                self._send_json(200, {
                    "reply": "Kamera depan belum aktif. Ketuk tombol Kamera atau katakan nyalakan kamera supaya saya bisa melihatmu.",
                    "mode": "local",
                })
                return
            if owner_visible:
                self._send_json(200, {
                    "reply": "Ya, saya melihatmu di depan kamera! Untuk mendeskripsikan penampilan atau benda yang kamu pegang secara detail, aktifkan Mode Gemini AI.",
                    "mode": "local",
                })
                return
            self._send_json(200, {
                "reply": "Kamera aktif, tapi saya belum mendeteksi wajahmu dengan jelas. Coba arahkan wajah ke kamera dengan cahaya cukup.",
                "mode": "local",
            })
            return

        known_local = try_local_reply(message)
        if known_local is not None:
            self._send_json(200, {"reply": known_local, "mode": "local"})
            return

        # Topik belum diketahui secara offline -> minta izin pemilik sebelum mengakses internet
        topic = extract_learn_topic(message)
        pending_item = set_pending_learning(topic, message)
        self._send_json(200, {
            "reply": f"Saya belum tahu tentang {topic}. Apakah pemilik mengizinkan saya mencari dan mempelajarinya dari internet?",
            "mode": "learn_permission",
            "pending_learning": pending_item,
        })


class AlexaHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def _is_alexa_running_on_port(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1.2) as r:
            return r.status == 200 and "model" in r.read().decode("utf-8", errors="ignore")
    except Exception:
        return False


def _open_preferred_browser(url: str) -> None:
    if os.name != "nt":
        for browser_bin in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "brave-browser"):
            exe = shutil.which(browser_bin)
            if exe:
                try:
                    subprocess.Popen([exe, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                    return
                except OSError:
                    pass
    webbrowser.open(url)


def main() -> None:
    global PORT
    if sys.stdout is None:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            log_file = open(DATA_DIR / "server.log", "a", encoding="utf-8", buffering=1)
            sys.stdout = log_file
            sys.stderr = log_file
        except OSError:
            pass

    browse_host = "127.0.0.1" if HOST in ("0.0.0.0", "::", "") else HOST
    server: ThreadingHTTPServer | None = None
    chosen_port = PORT

    for offset in range(0, 21):
        cand_port = PORT + offset
        if offset == 0 and _is_alexa_running_on_port(cand_port):
            existing_url = f"http://{browse_host}:{cand_port}"
            if sys.stdout is not None:
                print(f"Alexa sudah berjalan di {existing_url}, membuka browser...")
            if "--no-browser" not in sys.argv:
                _open_preferred_browser(existing_url)
            return
        try:
            server = AlexaHTTPServer((HOST, cand_port), JarvisHandler)
            chosen_port = cand_port
            PORT = chosen_port
            break
        except OSError:
            continue

    if server is None:
        raise RuntimeError(f"Tidak dapat membuka port {PORT}..{PORT + 20}.")

    url = f"http://{browse_host}:{chosen_port}"
    if sys.stdout is not None:
        print(f"Alexa aktif di {url} (bind {HOST}:{chosen_port})")
        print("Tekan Ctrl+C untuk berhenti.")

    if "--ngrok" in sys.argv or os.environ.get("ALEXA_AUTO_NGROK", "").strip() == "1":
        def _start_ng() -> None:
            ng_res = remote_tunnel.start_ngrok_tunnel(chosen_port)
            if sys.stdout is not None:
                print("Ngrok:", ng_res.get("url") or ng_res.get("error"))
        threading.Thread(target=_start_ng, daemon=True).start()

    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: _open_preferred_browser(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if sys.stdout is not None:
            print("\nAlexa dihentikan. Sampai jumpa!")
    finally:
        remote_tunnel.stop_ngrok_tunnel()
        remote_tunnel.stop_cloudflare_tunnel()
        server.server_close()


if __name__ == "__main__":
    main()
