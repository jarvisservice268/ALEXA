"""Manajer Akses Jarak Jauh HTTPS (Ngrok, Tailscale Serve/Funnel & Cloudflare Tunnel) untuk Alexa."""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

_TUNNEL_LOCK = threading.RLock()
_CF_PROC: subprocess.Popen | None = None
_CF_URL: str = ""
_CF_ERROR: str = ""

_NGROK_PROC: subprocess.Popen | None = None
_NGROK_URL: str = ""
_NGROK_ERROR: str = ""


def find_ngrok() -> str | None:
    exe = shutil.which("ngrok") or shutil.which("ngrok.exe")
    if exe:
        return exe
    cands = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "ngrok.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "ngrok" / "ngrok.exe",
        Path("C:/ngrok/ngrok.exe"),
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "ngrok" / "ngrok.exe",
        Path("/usr/local/bin/ngrok"),
        Path("/usr/bin/ngrok"),
        Path("/snap/bin/ngrok"),
    ]
    pkg_glob = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\*Ngrok*\ngrok.exe")
    cands.extend(Path(p) for p in glob.glob(pkg_glob))
    for cand in cands:
        if cand and cand.exists():
            return str(cand)
    return None


def find_ngrok_config() -> Path | None:
    for p in (
        Path(os.environ.get("LOCALAPPDATA", "")) / "ngrok" / "ngrok.yml",
        Path(os.environ.get("APPDATA", "")) / "ngrok" / "ngrok.yml",
        Path.home() / ".config" / "ngrok" / "ngrok.yml",
        Path.home() / ".ngrok2" / "ngrok.yml",
    ):
        if p and p.exists():
            return p
    return None


def has_ngrok_authtoken() -> bool:
    if os.environ.get("NGROK_AUTHTOKEN", "").strip():
        return True
    cfg = find_ngrok_config()
    if not cfg:
        return False
    try:
        txt = cfg.read_text(encoding="utf-8", errors="ignore")
        return bool(re.search(r"authtoken\s*:\s*\S{8,}", txt))
    except OSError:
        return False


def find_tailscale() -> str | None:
    exe = shutil.which("tailscale") or shutil.which("tailscale.exe")
    if exe:
        return exe
    for cand in (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Tailscale" / "tailscale.exe",
        Path("/usr/bin/tailscale"),
        Path("/usr/local/bin/tailscale"),
    ):
        if cand.exists():
            return str(cand)
    return None


def find_cloudflared() -> str | None:
    exe = shutil.which("cloudflared") or shutil.which("cloudflared.exe")
    if exe:
        return exe
    for cand in (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "cloudflared" / "cloudflared.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "cloudflared" / "cloudflared.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "cloudflared" / "cloudflared.exe",
        Path("/usr/bin/cloudflared"),
        Path("/usr/local/bin/cloudflared"),
    ):
        if cand and cand.exists():
            return str(cand)
    return None


def _run_cmd(cmd: list[str], timeout: float = 8.0) -> tuple[int, str, str]:
    kwargs: dict = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(cmd, **kwargs)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "Perintah melewati batas waktu."
    except OSError as err:
        return 127, "", str(err)


def _fetch_live_ngrok_url(port: int = 8000) -> str:
    try:
        with urllib.request.urlopen("http://127.0.0.1:4040/api/tunnels", timeout=1.2) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        tunnels = data.get("tunnels") or []
        https_first = ""
        any_url = ""
        for t in tunnels:
            pub = str(t.get("public_url") or "").strip()
            cfg = t.get("config") or {}
            addr = str(cfg.get("addr") or "")
            if str(port) in addr or not addr:
                if pub.startswith("https://"):
                    https_first = pub
                    break
                if pub and not any_url:
                    any_url = pub
        return https_first or any_url
    except Exception:
        return ""


def set_ngrok_authtoken(token: str) -> dict:
    clean = token.strip()
    if len(clean) < 12:
        return {"ok": False, "error": "Authtoken ngrok tidak valid (terlalu pendek)."}
    ng = find_ngrok()
    if not ng:
        return {"ok": False, "error": "ngrok.exe belum terpasang di komputer ini."}
    rc, out, err = _run_cmd([ng, "config", "add-authtoken", clean], timeout=8.0)
    if rc != 0:
        return {"ok": False, "error": (err or out).strip() or "Gagal menyimpan authtoken ngrok."}
    return {"ok": True, "authtoken_configured": has_ngrok_authtoken()}


def _read_ngrok_output(proc: subprocess.Popen) -> None:
    global _NGROK_URL, _NGROK_ERROR
    try:
        stream = proc.stdout or proc.stderr
        if not stream:
            return
        for raw_line in iter(stream.readline, ""):
            if not raw_line:
                break
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                u = str(obj.get("url") or "").strip()
                if u.startswith("https://"):
                    with _TUNNEL_LOCK:
                        _NGROK_URL = u
                err_txt = str(obj.get("err") or obj.get("msg") or "").strip()
                lvl = str(obj.get("lvl") or "").lower()
                if lvl in ("eror", "error", "crit") and err_txt:
                    with _TUNNEL_LOCK:
                        if not _NGROK_URL:
                            _NGROK_ERROR = err_txt[:240]
            except json.JSONDecodeError:
                m = re.search(r"https://[a-zA-Z0-9.-]+\.ngrok(?:-free)?\.(?:app|io|dev)", line)
                if m:
                    with _TUNNEL_LOCK:
                        _NGROK_URL = m.group(0)
                elif "ERR_NGROK" in line or "ERROR:" in line:
                    with _TUNNEL_LOCK:
                        if not _NGROK_URL:
                            _NGROK_ERROR = line[:240]
    except Exception:
        pass


def start_ngrok_tunnel(port: int = 8000, domain: str = "", authtoken: str = "") -> dict:
    global _NGROK_PROC, _NGROK_URL, _NGROK_ERROR
    ng = find_ngrok()
    if not ng:
        return {
            "ok": False,
            "error": "ngrok belum terpasang. Pasang lewat PowerShell: winget install --id Ngrok.Ngrok --source winget",
        }

    if authtoken.strip():
        res_tok = set_ngrok_authtoken(authtoken)
        if not res_tok.get("ok"):
            return res_tok

    if not has_ngrok_authtoken():
        return {
            "ok": False,
            "needs_authtoken": True,
            "error": "Authtoken ngrok belum diisi. Ambil token gratis di https://dashboard.ngrok.com/get-started/your-authtoken lalu tempel di kolom Authtoken Ngrok.",
        }

    live_existing = _fetch_live_ngrok_url(port)
    if live_existing and not domain.strip():
        with _TUNNEL_LOCK:
            _NGROK_URL = live_existing
        return {"ok": True, "provider": "ngrok", "url": live_existing}

    with _TUNNEL_LOCK:
        stop_ngrok_tunnel()
        _NGROK_URL = ""
        _NGROK_ERROR = ""
        cmd = [ng, "http", str(port), "--log=stdout", "--log-format=json"]
        if domain.strip():
            cmd.append(f"--domain={domain.strip()}")
        kwargs: dict = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "bufsize": 1,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            _NGROK_PROC = subprocess.Popen(cmd, **kwargs)
        except OSError as err:
            _NGROK_ERROR = str(err)
            return {"ok": False, "error": _NGROK_ERROR}

        threading.Thread(target=_read_ngrok_output, args=(_NGROK_PROC,), daemon=True).start()

    deadline = time.time() + 12.0
    while time.time() < deadline:
        live = _fetch_live_ngrok_url(port)
        with _TUNNEL_LOCK:
            if live:
                _NGROK_URL = live
                return {"ok": True, "provider": "ngrok", "url": live}
            if _NGROK_URL:
                return {"ok": True, "provider": "ngrok", "url": _NGROK_URL}
            if _NGROK_PROC is None or _NGROK_PROC.poll() is not None:
                return {
                    "ok": False,
                    "error": _NGROK_ERROR or "Ngrok berhenti sebelum menghasilkan link HTTPS. Periksa authtoken atau koneksi internet.",
                }
        time.sleep(0.3)

    with _TUNNEL_LOCK:
        err_msg = _NGROK_ERROR or "Menunggu link ngrok terlalu lama. Periksa authtoken & internet Anda."
    return {"ok": False, "error": err_msg}


def stop_ngrok_tunnel() -> dict:
    global _NGROK_PROC, _NGROK_URL, _NGROK_ERROR
    with _TUNNEL_LOCK:
        if _NGROK_PROC is not None:
            try:
                _NGROK_PROC.terminate()
                _NGROK_PROC.wait(timeout=3)
            except Exception:
                try:
                    _NGROK_PROC.kill()
                except Exception:
                    pass
            _NGROK_PROC = None
        _NGROK_URL = ""
        _NGROK_ERROR = ""
    return {"ok": True}


def get_tailscale_info(port: int = 8000) -> dict:
    ts = find_tailscale()
    info = {
        "installed": bool(ts),
        "exe": ts or "",
        "running": False,
        "dns_name": "",
        "tailscale_ip": "",
        "https_url": "",
        "serving": False,
        "funnel_enabled": False,
        "error": "",
    }
    if not ts:
        return info

    rc, out, err = _run_cmd([ts, "status", "--json"], timeout=4.0)
    if rc != 0:
        info["error"] = (err or out).strip()
        return info
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        info["error"] = "Gagal membaca status Tailscale."
        return info

    self_node = data.get("Self") or {}
    dns_name = str(self_node.get("DNSName") or "").strip().rstrip(".")
    ips = self_node.get("TailscaleIPs") or []
    ts_ip = str(ips[0]) if ips else ""
    backend = str(data.get("BackendState") or "")
    info["running"] = backend.lower() == "running"
    info["dns_name"] = dns_name
    info["tailscale_ip"] = ts_ip
    if dns_name:
        info["https_url"] = f"https://{dns_name}"

    rc_s, out_s, _ = _run_cmd([ts, "serve", "status", "--json"], timeout=3.5)
    if rc_s == 0 and out_s.strip():
        try:
            sdata = json.loads(out_s)
            if isinstance(sdata, dict) and (sdata.get("Web") or sdata.get("TCP") or sdata.get("AllowFunnel")):
                info["serving"] = True
                if sdata.get("AllowFunnel"):
                    info["funnel_enabled"] = True
        except json.JSONDecodeError:
            if str(port) in out_s or "127.0.0.1" in out_s or "localhost" in out_s:
                info["serving"] = True
    return info


def start_tailscale_serve(port: int = 8000, public_funnel: bool = False) -> dict:
    ts = find_tailscale()
    if not ts:
        return {"ok": False, "error": "Tailscale belum terpasang di komputer ini."}
    info = get_tailscale_info(port)
    if not info["running"]:
        return {"ok": False, "error": "Tailscale belum aktif atau belum login di komputer ini.", "status": info}

    subcmd = "funnel" if public_funnel else "serve"
    kwargs: dict = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen([ts, subcmd, "--bg", str(port)], **kwargs)
    except OSError as err:
        return {"ok": False, "error": str(err), "status": info}

    lines: list[str] = []

    def _reader() -> None:
        if not proc.stdout:
            return
        for ln in iter(proc.stdout.readline, ""):
            if not ln:
                break
            lines.append(ln.rstrip())

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    deadline = time.time() + 4.5
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        joined = "\n".join(lines)
        if "login.tailscale.com/f/" in joined:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            m = re.search(r"https://login\.tailscale\.com/f/\S+", joined)
            enable_url = m.group(0) if m else "https://login.tailscale.com"
            return {
                "ok": False,
                "error": f"Fitur Tailscale Serve belum diaktifkan di akun Anda. Buka dulu {enable_url} untuk menyetujui, atau gunakan Ngrok Hosting.",
                "status": get_tailscale_info(port),
            }
        time.sleep(0.2)

    if proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass
        return {
            "ok": False,
            "error": "Tailscale Serve tidak merespon cepat (perlu persetujuan tailnet). Gunakan Ngrok Hosting agar langsung online.",
            "status": get_tailscale_info(port),
        }

    t.join(timeout=0.5)
    combined = "\n".join(lines).strip()
    if proc.returncode != 0:
        return {"ok": False, "error": combined or f"Gagal menjalankan tailscale {subcmd}.", "status": get_tailscale_info(port)}

    updated = get_tailscale_info(port)
    return {
        "ok": True,
        "provider": subcmd,
        "url": updated.get("https_url", ""),
        "detail": combined,
        "status": updated,
    }


def stop_tailscale_serve(port: int = 8000) -> dict:
    ts = find_tailscale()
    if not ts:
        return {"ok": True, "status": get_tailscale_info(port)}
    _run_cmd([ts, "serve", "reset"], timeout=5.0)
    return {"ok": True, "status": get_tailscale_info(port)}


def _read_cf_output(proc: subprocess.Popen) -> None:
    global _CF_URL, _CF_ERROR
    try:
        stream = proc.stderr or proc.stdout
        if not stream:
            return
        for line in iter(stream.readline, ""):
            if not line:
                break
            m = re.search(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", line)
            if m:
                with _TUNNEL_LOCK:
                    _CF_URL = m.group(0)
            elif "ERR" in line or "failed" in line.lower():
                with _TUNNEL_LOCK:
                    if not _CF_URL:
                        _CF_ERROR = line.strip()[:220]
    except Exception:
        pass


def start_cloudflare_tunnel(port: int = 8000) -> dict:
    global _CF_PROC, _CF_URL, _CF_ERROR
    cf = find_cloudflared()
    if not cf:
        return {
            "ok": False,
            "error": "cloudflared belum terpasang. Pasang di Windows dengan: winget install --id Cloudflare.cloudflared --source winget",
        }
    with _TUNNEL_LOCK:
        if _CF_PROC is not None and _CF_PROC.poll() is None and _CF_URL:
            return {"ok": True, "provider": "cloudflare", "url": _CF_URL}
        stop_cloudflare_tunnel()
        _CF_URL = ""
        _CF_ERROR = ""
        kwargs: dict = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "bufsize": 1,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            _CF_PROC = subprocess.Popen(
                [cf, "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"],
                **kwargs,
            )
        except OSError as err:
            _CF_ERROR = str(err)
            return {"ok": False, "error": _CF_ERROR}

        threading.Thread(target=_read_cf_output, args=(_CF_PROC,), daemon=True).start()

    deadline = time.time() + 12.0
    while time.time() < deadline:
        with _TUNNEL_LOCK:
            if _CF_URL:
                return {"ok": True, "provider": "cloudflare", "url": _CF_URL}
            if _CF_PROC is None or _CF_PROC.poll() is not None:
                return {"ok": False, "error": _CF_ERROR or "Cloudflare Tunnel berhenti sebelum menghasilkan URL."}
        time.sleep(0.25)
    return {"ok": False, "error": _CF_ERROR or "Menunggu URL Cloudflare Tunnel terlalu lama."}


def stop_cloudflare_tunnel() -> dict:
    global _CF_PROC, _CF_URL, _CF_ERROR
    with _TUNNEL_LOCK:
        if _CF_PROC is not None:
            try:
                _CF_PROC.terminate()
                _CF_PROC.wait(timeout=3)
            except Exception:
                try:
                    _CF_PROC.kill()
                except Exception:
                    pass
            _CF_PROC = None
        _CF_URL = ""
        _CF_ERROR = ""
    return {"ok": True}


def get_remote_status(port: int = 8000) -> dict:
    ts_info = get_tailscale_info(port)
    cf_exe = find_cloudflared()
    ng_exe = find_ngrok()
    ng_token_ok = has_ngrok_authtoken()
    live_ng_url = _fetch_live_ngrok_url(port)

    with _TUNNEL_LOCK:
        cf_running = bool(_CF_PROC is not None and _CF_PROC.poll() is None)
        cf_url = _CF_URL if cf_running else ""
        cf_err = _CF_ERROR

        ng_proc_alive = bool(_NGROK_PROC is not None and _NGROK_PROC.poll() is None)
        ng_running = bool(live_ng_url) or ng_proc_alive
        ng_url = live_ng_url or (_NGROK_URL if ng_proc_alive else "")
        ng_err = _NGROK_ERROR

    active_urls: list[dict[str, str]] = []
    if ng_url:
        active_urls.append({"provider": "ngrok", "url": ng_url})
    if ts_info.get("serving") and ts_info.get("https_url"):
        active_urls.append({
            "provider": "tailscale_funnel" if ts_info.get("funnel_enabled") else "tailscale_serve",
            "url": ts_info["https_url"],
        })
    if cf_url:
        active_urls.append({"provider": "cloudflare", "url": cf_url})

    return {
        "port": port,
        "ngrok": {
            "installed": bool(ng_exe),
            "exe": ng_exe or "",
            "authtoken_configured": ng_token_ok,
            "running": ng_running,
            "https_url": ng_url,
            "error": ng_err,
        },
        "tailscale": ts_info,
        "cloudflare": {
            "installed": bool(cf_exe),
            "exe": cf_exe or "",
            "running": cf_running,
            "https_url": cf_url,
            "error": cf_err,
        },
        "active_urls": active_urls,
        "primary_url": active_urls[0]["url"] if active_urls else "",
    }
