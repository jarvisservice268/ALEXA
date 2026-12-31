"""Manajer Database Terpisah untuk Asisten Suara Alexa.

Memisahkan penyimpanan database (memori belajar & agenda/catatan) ke folder khusus
yang terpisah dari kode program maupun sistem lain, serta menyediakan fitur:
1. Migrasi otomatis dari folder lama (jika ada) tanpa menghapus data lama.
2. Pemindahan folder database ke drive lain / USB / network share (\\\\PC\\Share).
3. Pencarian otomatis database di seluruh drive lokal/eksternal dan komputer lain di LAN.
"""

from __future__ import annotations

import concurrent.futures
import datetime
import ipaddress
import json
import os
import shutil
import socket
import string
import urllib.error
import urllib.request
from pathlib import Path

APP_DATA_ROOT = Path(os.environ.get("LOCALAPPDATA") or Path.home())
CONFIG_DIR = APP_DATA_ROOT / "Alexa"
CONFIG_FILE = CONFIG_DIR / "db_config.json"
DEFAULT_DB_DIR = APP_DATA_ROOT / "AlexaDatabase"
LEGACY_DIR = APP_DATA_ROOT / "Jarvis"

META_FILENAME = "alexa_db.meta.json"
MEMORY_FILENAME = "memory.json"
AGENDA_FILENAME = "agenda.json"

SKIP_SCAN_DIRS = {
    "windows", "program files", "program files (x86)", "programdata",
    "$recycle.bin", "system volume information", "node_modules", ".git",
    "__pycache__", "venv", ".venv", "appdata",
}


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else default
    except (OSError, json.JSONDecodeError):
        return default


def load_config() -> dict:
    cfg = _read_json(CONFIG_FILE, {})
    return {
        "db_dir": str(cfg.get("db_dir") or DEFAULT_DB_DIR),
        "remote_url": str(cfg.get("remote_url") or "").strip().rstrip("/"),
        "configured": bool(cfg.get("configured", False)),
    }


def save_config(
    db_dir: str | None = None,
    remote_url: str | None = None,
    configured: bool | None = None,
) -> dict:
    cfg = load_config()
    if db_dir is not None:
        cfg["db_dir"] = str(db_dir)
    if remote_url is not None:
        cfg["remote_url"] = str(remote_url).strip().rstrip("/")
    if configured is not None:
        cfg["configured"] = bool(configured)
    _atomic_write_json(CONFIG_FILE, cfg)
    return cfg


def ensure_db_folder(folder: Path) -> Path:
    """Memastikan folder database khusus Alexa siap pakai & memiliki file penanda."""
    folder.mkdir(parents=True, exist_ok=True)
    meta_file = folder / META_FILENAME
    if not meta_file.exists():
        _atomic_write_json(meta_file, {
            "app": "alexa-db",
            "schema": 1,
            "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
    mem_file = folder / MEMORY_FILENAME
    if not mem_file.exists():
        _atomic_write_json(mem_file, {"facts": {}, "qa": {}})
    agd_file = folder / AGENDA_FILENAME
    if not agd_file.exists():
        _atomic_write_json(agd_file, {"agendas": [], "notes": []})
    return folder


def init_database() -> Path:
    """Inisialisasi folder database terpisah + migrasi awal dari folder lama jika kosong."""
    cfg = load_config()
    db_dir = Path(cfg["db_dir"])
    try:
        ensure_db_folder(db_dir)
    except OSError:
        db_dir = ensure_db_folder(DEFAULT_DB_DIR)
        save_config(db_dir=str(db_dir))

    # Migrasi satu kali jika DB baru masih kosong dan folder lama punya data
    mem_now = _read_json(db_dir / MEMORY_FILENAME, {"facts": {}, "qa": {}})
    agd_now = _read_json(db_dir / AGENDA_FILENAME, {"agendas": [], "notes": []})
    is_empty = (
        not mem_now.get("facts")
        and not mem_now.get("qa")
        and not agd_now.get("agendas")
        and not agd_now.get("notes")
    )
    if is_empty and LEGACY_DIR.exists():
        old_mem = LEGACY_DIR / MEMORY_FILENAME
        old_agd = LEGACY_DIR / AGENDA_FILENAME
        if old_mem.exists():
            try:
                shutil.copy2(old_mem, db_dir / MEMORY_FILENAME)
            except OSError:
                pass
        if old_agd.exists():
            try:
                shutil.copy2(old_agd, db_dir / AGENDA_FILENAME)
            except OSError:
                pass
    return db_dir


def get_db_dir() -> Path:
    cfg = load_config()
    db_dir = Path(cfg["db_dir"])
    if not (db_dir / META_FILENAME).exists():
        try:
            ensure_db_folder(db_dir)
        except OSError:
            db_dir = ensure_db_folder(DEFAULT_DB_DIR)
    return db_dir


def get_memory_file() -> Path:
    return get_db_dir() / MEMORY_FILENAME


def get_agenda_file() -> Path:
    return get_db_dir() / AGENDA_FILENAME


def load_memory() -> dict[str, dict[str, str]]:
    """Memuat memori belajar lokal dari database terpisah."""
    empty: dict[str, dict[str, str]] = {"facts": {}, "qa": {}}
    data = _read_json(get_memory_file(), empty)
    facts = data.get("facts") if isinstance(data.get("facts"), dict) else {}
    qa = data.get("qa") if isinstance(data.get("qa"), dict) else {}
    return {
        "facts": {str(k).strip().lower(): str(v).strip() for k, v in facts.items() if str(k).strip() and str(v).strip()},
        "qa": {str(k).strip().lower(): str(v).strip() for k, v in qa.items() if str(k).strip() and str(v).strip()},
    }


def save_memory(memory: dict[str, dict[str, str]]) -> None:
    _atomic_write_json(get_memory_file(), memory)


def load_agenda() -> dict[str, list[dict]]:
    """Memuat agenda dan catatan dari database terpisah."""
    empty: dict[str, list[dict]] = {"agendas": [], "notes": []}
    data = _read_json(get_agenda_file(), empty)
    agendas = data.get("agendas") if isinstance(data.get("agendas"), list) else []
    notes = data.get("notes") if isinstance(data.get("notes"), list) else []
    return {"agendas": agendas, "notes": notes}


def save_agenda(data: dict[str, list[dict]]) -> None:
    _atomic_write_json(get_agenda_file(), data)


def get_db_info() -> dict:
    cfg = load_config()
    db_dir = get_db_dir()
    mem = load_memory()
    agd = load_agenda()
    return {
        "db_dir": str(db_dir),
        "remote_url": cfg.get("remote_url", ""),
        "configured": bool(cfg.get("configured", False)),
        "facts_count": len(mem["facts"]),
        "qa_count": len(mem["qa"]),
        "agendas_count": len(agd["agendas"]),
        "notes_count": len(agd["notes"]),
        "host": socket.gethostname(),
    }


def switch_db_dir(new_path_str: str, copy_current: bool = False) -> dict:
    """Memindahkan / menyambungkan folder database ke lokasi baru (drive lain / USB / UNC)."""
    raw = str(new_path_str or "").strip().strip('"\'')
    if not raw:
        raise ValueError("Alamat folder database tidak boleh kosong.")
    if os.name == "nt" and len(raw) == 2 and raw[1] == ":" and raw[0].isalpha():
        raw = f"{raw}\\AlexaDatabase"

    target = Path(raw).expanduser()
    if not target.is_absolute():
        target = (APP_DATA_ROOT / target).resolve()

    old_mem = load_memory()
    old_agd = load_agenda()
    ensure_db_folder(target)

    if copy_current:
        cur_mem = _read_json(target / MEMORY_FILENAME, {"facts": {}, "qa": {}})
        cur_agd = _read_json(target / AGENDA_FILENAME, {"agendas": [], "notes": []})
        if not cur_mem.get("facts") and not cur_mem.get("qa"):
            _atomic_write_json(target / MEMORY_FILENAME, old_mem)
        if not cur_agd.get("agendas") and not cur_agd.get("notes"):
            _atomic_write_json(target / AGENDA_FILENAME, old_agd)

    save_config(db_dir=str(target), remote_url="", configured=True)
    return get_db_info()


def _inspect_candidate_dir(candidate: Path) -> dict | None:
    try:
        if not candidate.is_dir():
            return None
        has_meta = (candidate / META_FILENAME).is_file()
        has_mem = (candidate / MEMORY_FILENAME).is_file()
        has_agd = (candidate / AGENDA_FILENAME).is_file()
        if not (has_meta or (has_mem and has_agd)):
            return None
        mem = _read_json(candidate / MEMORY_FILENAME, {"facts": {}, "qa": {}})
        agd = _read_json(candidate / AGENDA_FILENAME, {"agendas": [], "notes": []})
        return {
            "type": "local",
            "location": str(candidate),
            "label": f"Folder Lokal ({candidate.drive or 'UNC'})",
            "facts_count": len(mem.get("facts") or {}),
            "qa_count": len(mem.get("qa") or {}),
            "agendas_count": len(agd.get("agendas") or []),
            "notes_count": len(agd.get("notes") or []),
        }
    except OSError:
        return None


def scan_local_and_external_drives(max_depth: int = 2) -> list[dict]:
    """Mencari folder database Alexa di seluruh drive lokal & penyimpanan eksternal (USB/SD/HDD)."""
    found: dict[str, dict] = {}
    candidates: list[Path] = [
        DEFAULT_DB_DIR,
        get_db_dir(),
        Path.home() / "AlexaDatabase",
        Path.home() / "Documents" / "AlexaDatabase",
        Path.home() / "Desktop" / "AlexaDatabase",
    ]

    drives: list[Path] = []
    for letter in string.ascii_uppercase:
        root = Path(f"{letter}:\\")
        try:
            if root.exists():
                drives.append(root)
                candidates.append(root / "AlexaDatabase")
                candidates.append(root / "alexa_db")
        except OSError:
            continue

    def walk_shallow(folder: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            for entry in folder.iterdir():
                if not entry.is_dir():
                    continue
                low = entry.name.lower()
                if low in SKIP_SCAN_DIRS or low.startswith("."):
                    continue
                if low in ("alexadatabase", "alexa_db", "alexa") or (entry / META_FILENAME).is_file():
                    candidates.append(entry)
                if depth < max_depth:
                    walk_shallow(entry, depth + 1)
        except OSError:
            return

    for drv in drives:
        walk_shallow(drv, 1)

    for cand in candidates:
        info = _inspect_candidate_dir(cand)
        if info:
            key = str(Path(info["location"]).resolve()).lower()
            found[key] = info
    return list(found.values())


def _probe_remote_peer(ip: str, port: int = 8000, timeout: float = 0.35) -> dict | None:
    url = f"http://{ip}:{port}/api/db/ping"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data.get("app") == "alexa-db":
            return {
                "type": "remote",
                "location": f"http://{ip}:{port}",
                "label": f"Komputer Lain ({data.get('host', ip)})",
                "facts_count": int(data.get("facts_count", 0)),
                "qa_count": int(data.get("qa_count", 0)),
                "agendas_count": int(data.get("agendas_count", 0)),
                "notes_count": int(data.get("notes_count", 0)),
            }
    except Exception:
        return None
    return None


def scan_lan_databases(port: int = 8000) -> list[dict]:
    """Mencari database Alexa di komputer lain dalam jaringan LAN yang sama."""
    local_ips: set[str] = set()
    subnets: list[ipaddress.IPv4Network] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and not ip.startswith("169.254."):
                local_ips.add(ip)
                net = ipaddress.IPv4Network(f"{ip}/24", strict=False)
                if net not in subnets:
                    subnets.append(net)
    except OSError:
        return []

    targets: list[str] = []
    for net in subnets[:2]:
        for host in net.hosts():
            s = str(host)
            if s not in local_ips:
                targets.append(s)

    if not targets:
        return []

    results: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=48) as pool:
        for item in pool.map(lambda ip: _probe_remote_peer(ip, port), targets):
            if item:
                results.append(item)
    return results


def sync_from_remote(remote_url: str) -> dict:
    """Mengambil & menggabungkan database dari komputer lain (HTTP) ke database lokal aktif."""
    clean_url = remote_url.strip().rstrip("/")
    if not clean_url.startswith(("http://", "https://")):
        clean_url = f"http://{clean_url}"
    export_url = f"{clean_url}/api/db/export"
    try:
        req = urllib.request.Request(export_url, method="GET")
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as err:
        raise RuntimeError(f"Tidak bisa terhubung ke database di {clean_url}: {err}") from err

    remote_mem = payload.get("memory") if isinstance(payload.get("memory"), dict) else {}
    remote_agd = payload.get("agenda") if isinstance(payload.get("agenda"), dict) else {}

    mem = load_memory()
    for k, v in (remote_mem.get("facts") or {}).items():
        mem["facts"][str(k).strip().lower()] = str(v).strip()
    for k, v in (remote_mem.get("qa") or {}).items():
        mem["qa"][str(k).strip().lower()] = str(v).strip()
    save_memory(mem)

    agd = load_agenda()
    existing_agendas = {(a.get("text", "").lower(), a.get("date", ""), a.get("time", "")) for a in agd["agendas"]}
    next_a_id = max((int(a.get("id", 0)) for a in agd["agendas"]), default=0) + 1
    for item in (remote_agd.get("agendas") or []):
        sig = (str(item.get("text", "")).lower(), str(item.get("date", "")), str(item.get("time", "")))
        if sig[0] and sig not in existing_agendas:
            agd["agendas"].append({**item, "id": next_a_id})
            next_a_id += 1
            existing_agendas.add(sig)

    existing_notes = {str(n.get("text", "")).lower() for n in agd["notes"]}
    next_n_id = max((int(n.get("id", 0)) for n in agd["notes"]), default=0) + 1
    for item in (remote_agd.get("notes") or []):
        t = str(item.get("text", "")).strip()
        if t and t.lower() not in existing_notes:
            agd["notes"].append({**item, "id": next_n_id})
            next_n_id += 1
            existing_notes.add(t.lower())
    save_agenda(agd)

    save_config(remote_url=clean_url)
    return get_db_info()
