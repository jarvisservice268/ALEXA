"""Pencarian File/Folder Lintas OS (Windows & Linux) dan Peluncur Chrome untuk Alexa.

Mendukung:
1. Pencarian file atau folder secara bertahap (folder pengguna terlebih dulu, lalu seluruh drive/mount).
2. Pembatalan instan (perintah mutlak berhenti mencari) di tengah pemindaian.
3. Membuka / mencari data melalui aplikasi Google Chrome di Windows maupun Linux.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import string
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

_SEARCH_LOCK = threading.RLock()
_SEARCH_CANCEL = threading.Event()
_SEARCH_THREAD: threading.Thread | None = None
_SEARCH_STATE: dict = {
    "searching": False,
    "stopped_by_user": False,
    "query": "",
    "kind": "all",
    "current_dir": "",
    "scanned_dirs": 0,
    "results": [],
    "done": False,
    "os": platform.system(),
}

WIN_SKIP_DIRS = {
    "windows", "program files", "program files (x86)", "programdata",
    "$recycle.bin", "system volume information", "recovery", "perflogs",
    "node_modules", ".git", "__pycache__", ".venv", "venv",
}

LINUX_SKIP_ROOTS = {"/proc", "/sys", "/dev", "/run", "/snap", "/lost+found"}
LINUX_SKIP_NAMES = {"node_modules", ".git", "__pycache__", ".cache", ".venv", "venv"}


def get_search_status() -> dict:
    with _SEARCH_LOCK:
        running = bool(_SEARCH_THREAD is not None and _SEARCH_THREAD.is_alive() and not _SEARCH_CANCEL.is_set())
        return {
            "searching": running,
            "stopped_by_user": _SEARCH_STATE["stopped_by_user"],
            "query": _SEARCH_STATE["query"],
            "kind": _SEARCH_STATE["kind"],
            "current_dir": _SEARCH_STATE["current_dir"],
            "scanned_dirs": _SEARCH_STATE["scanned_dirs"],
            "results": list(_SEARCH_STATE["results"]),
            "done": _SEARCH_STATE["done"],
            "os": _SEARCH_STATE["os"],
        }


def cancel_file_search() -> dict:
    """Perintah mutlak: hentikan pencarian file/folder seketika."""
    _SEARCH_CANCEL.set()
    with _SEARCH_LOCK:
        _SEARCH_STATE["searching"] = False
        _SEARCH_STATE["stopped_by_user"] = True
        _SEARCH_STATE["done"] = True
        _SEARCH_STATE["current_dir"] = ""
    return get_search_status()


def _candidate_roots() -> list[Path]:
    """Menyusun urutan folder pencarian: folder pribadi dahulu, lalu drive/mount."""
    home = Path.home()
    roots: list[Path] = []
    for sub in ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos"):
        p = home / sub
        if p.exists():
            roots.append(p)
    if home.exists():
        roots.append(home)

    if os.name == "nt":
        for letter in string.ascii_uppercase:
            drv = Path(f"{letter}:\\")
            try:
                if drv.exists():
                    roots.append(drv)
            except OSError:
                continue
    else:
        for base in ("/media", "/mnt", "/opt", "/home", "/"):
            p = Path(base)
            if p.exists():
                roots.append(p)

    # Hilangkan duplikat dengan mempertahankan urutan prioritas
    unique: list[Path] = []
    seen: set[str] = set()
    for r in roots:
        try:
            key = str(r.resolve()).lower()
        except OSError:
            key = str(r).lower()
        if key not in seen:
            seen.add(key)
            unique.append(r)
    return unique


def _should_skip_dir(path_str: str, name: str) -> bool:
    low_name = name.lower()
    if os.name == "nt":
        if low_name in WIN_SKIP_DIRS:
            return True
        # Lewati AppData kecuali jika sedang mencari di dalam AppData
        if low_name == "appdata" and "appdata" not in _SEARCH_STATE["query"].lower():
            return True
        return False

    if path_str in LINUX_SKIP_ROOTS or any(path_str.startswith(r + "/") for r in LINUX_SKIP_ROOTS):
        return True
    return low_name in LINUX_SKIP_NAMES


def _search_worker(query: str, kind: str, max_results: int = 30) -> None:
    q = query.strip().lower()
    seen_paths: set[str] = set()

    try:
        for root in _candidate_roots():
            if _SEARCH_CANCEL.is_set():
                break
            try:
                for dirpath, dirnames, filenames in os.walk(str(root), topdown=True, followlinks=False):
                    if _SEARCH_CANCEL.is_set():
                        break

                    with _SEARCH_LOCK:
                        _SEARCH_STATE["current_dir"] = dirpath
                        _SEARCH_STATE["scanned_dirs"] += 1

                    # Filter direktori yang tidak perlu dipindai
                    kept_dirs: list[str] = []
                    for d in dirnames:
                        if _SEARCH_CANCEL.is_set():
                            break
                        full_d = os.path.join(dirpath, d)
                        if not _should_skip_dir(full_d, d):
                            kept_dirs.append(d)
                        if kind in ("all", "folder") and q in d.lower():
                            norm = full_d.lower()
                            if norm not in seen_paths:
                                seen_paths.add(norm)
                                with _SEARCH_LOCK:
                                    _SEARCH_STATE["results"].append({
                                        "name": d,
                                        "path": full_d,
                                        "kind": "folder",
                                    })
                                if len(seen_paths) >= max_results:
                                    break
                    dirnames[:] = kept_dirs

                    if len(seen_paths) >= max_results or _SEARCH_CANCEL.is_set():
                        break

                    if kind in ("all", "file"):
                        for f in filenames:
                            if _SEARCH_CANCEL.is_set():
                                break
                            if q in f.lower():
                                full_f = os.path.join(dirpath, f)
                                norm = full_f.lower()
                                if norm not in seen_paths:
                                    seen_paths.add(norm)
                                    with _SEARCH_LOCK:
                                        _SEARCH_STATE["results"].append({
                                            "name": f,
                                            "path": full_f,
                                            "kind": "file",
                                        })
                                    if len(seen_paths) >= max_results:
                                        break

                    if len(seen_paths) >= max_results:
                        break
            except OSError:
                continue

            if len(seen_paths) >= max_results:
                break
    finally:
        with _SEARCH_LOCK:
            _SEARCH_STATE["searching"] = False
            _SEARCH_STATE["done"] = True
            _SEARCH_STATE["current_dir"] = ""


def start_file_search(query: str, kind: str = "all", max_results: int = 30) -> dict:
    """Memulai pencarian file/folder lintas Windows & Linux di thread latar belakang."""
    global _SEARCH_THREAD
    clean_q = query.strip()
    if not clean_q:
        raise ValueError("Kata kunci file atau folder tidak boleh kosong.")

    # Hentikan pencarian lama bila masih berjalan
    if _SEARCH_THREAD is not None and _SEARCH_THREAD.is_alive():
        _SEARCH_CANCEL.set()
        _SEARCH_THREAD.join(timeout=0.5)

    _SEARCH_CANCEL.clear()
    with _SEARCH_LOCK:
        _SEARCH_STATE["searching"] = True
        _SEARCH_STATE["stopped_by_user"] = False
        _SEARCH_STATE["query"] = clean_q
        _SEARCH_STATE["kind"] = kind
        _SEARCH_STATE["current_dir"] = ""
        _SEARCH_STATE["scanned_dirs"] = 0
        _SEARCH_STATE["results"] = []
        _SEARCH_STATE["done"] = False
        _SEARCH_STATE["os"] = platform.system()

    _SEARCH_THREAD = threading.Thread(
        target=_search_worker,
        args=(clean_q, kind, max_results),
        daemon=True,
    )
    _SEARCH_THREAD.start()
    return get_search_status()


def find_chrome_executable() -> str | None:
    """Mencari aplikasi Google Chrome / Chromium di Windows atau Linux."""
    if os.name == "nt":
        candidates = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            str(Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        ]
        for c in candidates:
            if c and os.path.isfile(c):
                return c
        return shutil.which("chrome") or shutil.which("chrome.exe")

    for cmd in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(cmd)
        if found:
            return found
    return None


def build_chrome_target_url(query_or_url: str, search_type: str = "web") -> tuple[str, bool]:
    """Mengubah permintaan menjadi URL Google Search, Google Gambar, atau URL situs langsung.

    Returns (url, is_direct_site).
    """
    raw = query_or_url.strip()
    if raw.startswith(("http://", "https://")):
        return raw, True
    if re.fullmatch(r"[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(?:/[^\s]*)?", raw):
        return f"https://{raw}", True
    if search_type == "image":
        return f"https://www.google.com/search?tbm=isch&q={urllib.parse.quote(raw)}", False
    if search_type == "app":
        q = raw if re.search(r"\b(aplikasi|app|software|apk)\b", raw, re.I) else f"aplikasi {raw}"
        return f"https://www.google.com/search?q={urllib.parse.quote(q)}", False
    return f"https://www.google.com/search?q={urllib.parse.quote(raw)}", False


def open_in_chrome(query_or_url: str, search_type: str = "web") -> tuple[bool, str, str]:
    """Membuka URL atau pencarian di tab baru browser langsung di komputer pemilik."""
    url, _ = build_chrome_target_url(query_or_url, search_type=search_type)
    chrome_exe = find_chrome_executable()
    if chrome_exe:
        try:
            subprocess.Popen(
                [chrome_exe, "--new-tab", url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=(os.name != "nt"),
            )
            return True, url, chrome_exe
        except OSError:
            pass
    # Fallback: buka langsung di browser bawaan OS komputer pemilik
    try:
        if os.name == "nt":
            os.startfile(url)
            return True, url, "os.startfile"
        import webbrowser
        if webbrowser.open_new_tab(url):
            return True, url, "webbrowser"
    except Exception:
        pass
    return False, url, ""


def resolve_youtube_url(query: str, autoplay: bool = True) -> tuple[str, bool]:
    """Mencari video pertama di YouTube agar musik/video langsung diputar; fallback ke halaman pencarian."""
    clean = query.strip()
    if not clean:
        return "https://www.youtube.com", False
    search_url = f"https://www.youtube.com/results?search_query={urllib.parse.quote(clean)}"
    if autoplay:
        try:
            req = urllib.request.Request(
                search_url,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                    "Accept-Language": "id-ID,id;q=0.9,en;q=0.8",
                },
            )
            with urllib.request.urlopen(req, timeout=3.5) as resp:
                html_text = resp.read(350000).decode("utf-8", errors="ignore")
            m = re.search(r'"videoId"\s*:\s*"([a-zA-Z0-9_-]{11})"', html_text)
            if m:
                return f"https://www.youtube.com/watch?v={m.group(1)}&autoplay=1", True
        except Exception:
            pass
    return search_url, False


def open_youtube(query: str = "", autoplay: bool = True) -> tuple[bool, str, str, bool]:
    """Membuka YouTube (atau langsung memutar video/musik) di browser yang terbuka di komputer pemilik."""
    url, is_direct_video = resolve_youtube_url(query, autoplay=autoplay)
    launched, opened_url, exe = open_in_chrome(url)
    return launched, opened_url, exe, is_direct_video


def resolve_known_folder(name: str) -> Path | None:
    """Mengenali nama folder umum (Downloads, Dokumen, Desktop, Drive C/D, dll.) atau path langsung."""
    raw = name.strip().strip('"\'').rstrip(".!?")
    if not raw:
        return None

    direct = Path(raw).expanduser()
    if direct.exists():
        return direct

    low = raw.lower()
    home = Path.home()
    alias_map = {
        "home": home,
        "beranda": home,
        "user": home,
        "desktop": home / "Desktop",
        "downloads": home / "Downloads",
        "download": home / "Downloads",
        "unduhan": home / "Downloads",
        "documents": home / "Documents",
        "document": home / "Documents",
        "dokumen": home / "Documents",
        "pictures": home / "Pictures",
        "picture": home / "Pictures",
        "gambar": home / "Pictures",
        "foto": home / "Pictures",
        "music": home / "Music",
        "musik": home / "Music",
        "videos": home / "Videos",
        "video": home / "Videos",
    }
    if low in alias_map and alias_map[low].exists():
        return alias_map[low]

    if os.name == "nt":
        drv_match = re.fullmatch(r"(?:drive|partisi|disk)?\s*([a-zA-Z])\s*:?", low)
        if drv_match:
            drv = Path(f"{drv_match.group(1).upper()}:\\")
            if drv.exists():
                return drv
    return None


def find_quick_match(query: str, kind: str = "all", timeout_sec: float = 2.5) -> Path | None:
    """Mencari kecocokan cepat file/folder dari hasil terakhir atau folder pengguna."""
    q = query.strip().lower()
    if not q:
        return None

    # 1. Cek hasil pencarian terakhir di memori
    with _SEARCH_LOCK:
        for item in _SEARCH_STATE.get("results") or []:
            if kind in ("all", item.get("kind")) and q in str(item.get("name", "")).lower():
                p = Path(item["path"])
                if p.exists():
                    return p

    # 2. Pindai cepat di folder pengguna dan root drive
    deadline = time.monotonic() + timeout_sec
    scanned = 0
    for root in _candidate_roots():
        if time.monotonic() > deadline:
            break
        try:
            for dirpath, dirnames, filenames in os.walk(str(root), topdown=True, followlinks=False):
                scanned += 1
                if scanned > 1800 or time.monotonic() > deadline:
                    break
                kept: list[str] = []
                for d in dirnames:
                    full_d = os.path.join(dirpath, d)
                    if not _should_skip_dir(full_d, d):
                        kept.append(d)
                    if kind in ("all", "folder") and q in d.lower():
                        p = Path(full_d)
                        if p.exists():
                            return p
                dirnames[:] = kept
                if kind in ("all", "file"):
                    for f in filenames:
                        if q in f.lower():
                            p = Path(os.path.join(dirpath, f))
                            if p.exists():
                                return p
        except OSError:
            continue
    return None


def open_path_on_os(target: Path) -> tuple[bool, str]:
    """Membuka file atau folder langsung di OS (Windows/Linux) meski di luar aplikasi Alexa."""
    try:
        resolved = str(target)
        if os.name == "nt":
            os.startfile(resolved)
        else:
            subprocess.Popen(
                ["xdg-open", resolved],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        return True, resolved
    except OSError as err:
        return False, str(err)


def open_app_on_os(app_name: str) -> tuple[bool, str]:
    """Membuka aplikasi desktop/sistem di Windows atau Linux."""
    raw = app_name.strip().rstrip(".!?")
    low = raw.lower()
    if not low:
        return False, "Nama aplikasi kosong."

    if "chrome" in low:
        exe = find_chrome_executable()
        if exe:
            try:
                subprocess.Popen([exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=(os.name != "nt"))
                return True, exe
            except OSError:
                pass

    if os.name == "nt":
        win_apps = {
            "kalkulator": "calc.exe",
            "calculator": "calc.exe",
            "calc": "calc.exe",
            "notepad": "notepad.exe",
            "catatan": "notepad.exe",
            "paint": "mspaint.exe",
            "cmd": "cmd.exe",
            "command prompt": "cmd.exe",
            "terminal": "wt.exe" if shutil.which("wt.exe") else "cmd.exe",
            "powershell": "powershell.exe",
            "explorer": "explorer.exe",
            "file explorer": "explorer.exe",
            "file manager": "explorer.exe",
            "task manager": "taskmgr.exe",
            "pengaturan": "ms-settings:",
            "settings": "ms-settings:",
            "word": "winword",
            "excel": "excel",
            "powerpoint": "powerpnt",
            "vscode": "code",
            "vs code": "code",
            "spotify": "spotify:",
        }
        cmd = win_apps.get(low) or shutil.which(raw) or raw
        try:
            if cmd.endswith(":"):
                os.startfile(cmd)
            else:
                subprocess.Popen(
                    [cmd],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    shell=False,
                )
            return True, cmd
        except OSError:
            try:
                os.startfile(cmd)
                return True, cmd
            except OSError as err:
                return False, str(err)

    linux_apps = {
        "kalkulator": ["gnome-calculator", "kcalc", "xcalc"],
        "calculator": ["gnome-calculator", "kcalc", "xcalc"],
        "notepad": ["gedit", "kate", "mousepad", "xed", "nano"],
        "terminal": ["x-terminal-emulator", "gnome-terminal", "konsole", "xfce4-terminal", "xterm"],
        "file manager": ["xdg-open"],
        "explorer": ["xdg-open"],
        "vscode": ["code"],
    }
    candidates = linux_apps.get(low, [raw, low.replace(" ", "-")])
    for c in candidates:
        if c == "xdg-open":
            return open_path_on_os(Path.home())
        exe = shutil.which(c)
        if exe:
            try:
                subprocess.Popen([exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                return True, exe
            except OSError:
                continue
    return False, f"Aplikasi {raw} tidak ditemukan."
