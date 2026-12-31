"""Builder paket installer Windows (.exe) dan Linux (.deb) untuk Alexa Assistant."""

from __future__ import annotations

import gzip
import io
import os
import subprocess
import tarfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = Path(os.environ.get("TEMP", str(ROOT))) / "alexa_build"
APP_FILES = [
    "server.py",
    "index.html",
    "db_manager.py",
    "file_search.py",
    "remote_tunnel.py",
    "manifest.json",
    "sw.js",
]

LAUNCHER_CS = r'''using System;
using System.Diagnostics;
using System.IO;
using System.Net.Sockets;
using System.Threading;
using System.Windows.Forms;

namespace AlexaLauncher {
    static class Program {
        static bool IsPortOpen(string host, int port) {
            try {
                using (var client = new TcpClient()) {
                    var res = client.BeginConnect(host, port, null, null);
                    bool ok = res.AsyncWaitHandle.WaitOne(TimeSpan.FromMilliseconds(350));
                    if (!ok) return false;
                    client.EndConnect(res);
                    return true;
                }
            } catch { return false; }
        }

        static string FindPython() {
            string[] candidates = new[] { "pythonw.exe", "python.exe", "py.exe" };
            foreach (var c in candidates) {
                try {
                    var psi = new ProcessStartInfo("where", c) {
                        CreateNoWindow = true,
                        UseShellExecute = false,
                        RedirectStandardOutput = true
                    };
                    using (var p = Process.Start(psi)) {
                        string outStr = p.StandardOutput.ReadToEnd();
                        p.WaitForExit(2000);
                        if (p.ExitCode == 0 && !string.IsNullOrWhiteSpace(outStr)) {
                            return outStr.Split(new[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries)[0].Trim();
                        }
                    }
                } catch {}
            }
            return "python.exe";
        }

        [STAThread]
        static void Main(string[] args) {
            string baseDir = AppDomain.CurrentDomain.BaseDirectory;
            string serverPath = Path.Combine(baseDir, "server.py");
            if (!File.Exists(serverPath)) {
                MessageBox.Show("File server.py tidak ditemukan di: " + baseDir, "Alexa Assistant", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return;
            }

            if (!IsPortOpen("127.0.0.1", 8000)) {
                string py = FindPython();
                string pyArgs = py.EndsWith("py.exe", StringComparison.OrdinalIgnoreCase)
                    ? "-3 \"" + serverPath + "\" --no-browser"
                    : "\"" + serverPath + "\" --no-browser";
                var psi = new ProcessStartInfo(py, pyArgs) {
                    WorkingDirectory = baseDir,
                    CreateNoWindow = true,
                    UseShellExecute = false
                };
                try {
                    Process.Start(psi);
                } catch (Exception ex) {
                    MessageBox.Show("Gagal menjalankan server Alexa (pastikan Python 3 terpasang): " + ex.Message, "Alexa Assistant", MessageBoxButtons.OK, MessageBoxIcon.Error);
                    return;
                }
                for (int i = 0; i < 25; i++) {
                    if (IsPortOpen("127.0.0.1", 8000)) break;
                    Thread.Sleep(200);
                }
            }

            string url = "http://127.0.0.1:8000";
            string[] chromePaths = new[] {
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), @"Google\Chrome\Application\chrome.exe"),
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86), @"Google\Chrome\Application\chrome.exe"),
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), @"Google\Chrome\Application\chrome.exe")
            };
            foreach (var cp in chromePaths) {
                if (File.Exists(cp)) {
                    Process.Start(cp, "--app=" + url);
                    return;
                }
            }
            Process.Start(new ProcessStartInfo(url) { UseShellExecute = true });
        }
    }
}
'''

INSTALLER_CS = r'''using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

namespace AlexaInstaller {
    static class Program {
        static void CreateShortcut(string shortcutPath, string targetPath, string workDir) {
            string ps = "$s=(New-Object -COM WScript.Shell).CreateShortcut('" + shortcutPath.Replace("'", "''") + "');" +
                        "$s.TargetPath='" + targetPath.Replace("'", "''") + "';" +
                        "$s.WorkingDirectory='" + workDir.Replace("'", "''") + "';" +
                        "$s.Description='Alexa Voice Assistant';" +
                        "$s.Save()";
            var psi = new ProcessStartInfo("powershell.exe", "-NoProfile -ExecutionPolicy Bypass -Command \"" + ps.Replace("\"", "\\\"") + "\"") {
                CreateNoWindow = true,
                UseShellExecute = false
            };
            using (var p = Process.Start(psi)) { p.WaitForExit(5000); }
        }

        [STAThread]
        static void Main() {
            string srcDir = AppDomain.CurrentDomain.BaseDirectory;
            string installDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), @"Programs\AlexaAssistant");
            Directory.CreateDirectory(installDir);

            string[] files = new[] { "server.py", "remote_tunnel.py", "index.html", "db_manager.py", "file_search.py", "manifest.json", "sw.js", "AlexaAssistant.exe" };
            int copied = 0;
            foreach (var f in files) {
                string src = Path.Combine(srcDir, f);
                if (!File.Exists(src) && Directory.GetParent(srcDir) != null) {
                    src = Path.Combine(Directory.GetParent(srcDir).FullName, f);
                }
                if (File.Exists(src)) {
                    File.Copy(src, Path.Combine(installDir, f), true);
                    copied++;
                }
            }

            string exeTarget = Path.Combine(installDir, "AlexaAssistant.exe");
            string desktopLnk = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), "Alexa Assistant.lnk");
            string startMenuDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.StartMenu), @"Programs\Alexa Assistant");
            Directory.CreateDirectory(startMenuDir);
            string startLnk = Path.Combine(startMenuDir, "Alexa Assistant.lnk");

            if (File.Exists(exeTarget)) {
                CreateShortcut(desktopLnk, exeTarget, installDir);
                CreateShortcut(startLnk, exeTarget, installDir);
            }

            var res = MessageBox.Show(
                "Alexa Assistant berhasil diinstal di:\n" + installDir + "\n(" + copied + " file disalin, shortcut Desktop & Start Menu dibuat).\n\nJalankan Alexa sekarang?",
                "Instalasi Alexa Assistant Selesai",
                MessageBoxButtons.YesNo,
                MessageBoxIcon.Information
            );
            if (res == DialogResult.Yes && File.Exists(exeTarget)) {
                Process.Start(new ProcessStartInfo(exeTarget) { WorkingDirectory = installDir });
            }
        }
    }
}
'''


def _ar_header(name: str, size: int, mtime: int) -> bytes:
    header = f"{name:<16}{mtime:<12}0     0     100644  {size:<10}`\n".encode("ascii")
    assert len(header) == 60
    return header


def _build_tar_gz(entries: list[tuple[str, bytes, int]]) -> bytes:
    buf = io.BytesIO()
    now = int(time.time())
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=now) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tf:
            for arc_path, data, mode in entries:
                ti = tarfile.TarInfo(name=arc_path)
                ti.size = len(data)
                ti.mode = mode
                ti.mtime = now
                ti.uid = 0
                ti.gid = 0
                ti.uname = "root"
                ti.gname = "root"
                tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def build_linux_deb() -> Path:
    DIST.mkdir(parents=True, exist_ok=True)
    deb_path = DIST / "alexa-assistant_1.0.0_all.deb"

    import sys
    sys.path.insert(0, str(ROOT))
    import server as alexa_server
    icon_png = alexa_server.build_arc_icon_png(192)

    data_entries: list[tuple[str, bytes, int]] = []
    for fname in APP_FILES:
        fpath = ROOT / fname
        if fpath.exists():
            data_entries.append((f"./usr/share/alexa-assistant/{fname}", fpath.read_bytes(), 0o644))

    launcher_sh = (
        "#!/usr/bin/env bash\n"
        "set -e\n"
        "cd /usr/share/alexa-assistant\n"
        "exec python3 /usr/share/alexa-assistant/server.py \"$@\"\n"
    ).encode("utf-8")
    data_entries.append(("./usr/bin/alexa-assistant", launcher_sh, 0o755))

    desktop_entry = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Alexa Assistant\n"
        "Comment=Asisten Suara Pintar Alexa (Offline & Berizin)\n"
        "Exec=/usr/bin/alexa-assistant\n"
        "Icon=alexa-assistant\n"
        "Terminal=false\n"
        "Categories=Utility;AudioVideo;\n"
    ).encode("utf-8")
    data_entries.append(("./usr/share/applications/alexa-assistant.desktop", desktop_entry, 0o644))
    data_entries.append(("./usr/share/icons/hicolor/192x192/apps/alexa-assistant.png", icon_png, 0o644))

    data_tar_gz = _build_tar_gz(data_entries)
    installed_kb = max(1, sum(len(d) for _, d, _ in data_entries) // 1024)

    control_txt = (
        "Package: alexa-assistant\n"
        "Version: 1.0.0\n"
        "Section: utils\n"
        "Priority: optional\n"
        "Architecture: all\n"
        "Depends: python3\n"
        "Recommends: google-chrome-stable | chromium | chromium-browser, ffmpeg, zenity, python3-tk\n"
        f"Installed-Size: {installed_kb}\n"
        "Maintainer: Alexa Industries <alexa@localhost>\n"
        "Description: Alexa Voice Assistant (Offline & Controlled Internet)\n"
        " Asisten suara lokal dengan kunci wajah, otorisasi suara pemilik,\n"
        " pencarian file lintas OS, dan integrasi Chrome/YouTube.\n"
    ).encode("utf-8")
    control_tar_gz = _build_tar_gz([("./control", control_txt, 0o644)])

    debian_bin = b"2.0\n"
    mtime = int(time.time())
    ar = bytearray(b"!<arch>\n")
    for name, payload in (
        ("debian-binary", debian_bin),
        ("control.tar.gz", control_tar_gz),
        ("data.tar.gz", data_tar_gz),
    ):
        ar.extend(_ar_header(name, len(payload), mtime))
        ar.extend(payload)
        if len(payload) % 2 == 1:
            ar.extend(b"\n")

    deb_path.write_bytes(bytes(ar))
    return deb_path


def build_windows_exes() -> list[Path]:
    DIST.mkdir(parents=True, exist_ok=True)
    csc = Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe")
    if not csc.exists():
        raise FileNotFoundError(f"csc.exe tidak ditemukan: {csc}")

    launcher_cs = DIST / "_launcher.cs"
    installer_cs = DIST / "_installer.cs"
    launcher_cs.write_text(LAUNCHER_CS, encoding="utf-8")
    installer_cs.write_text(INSTALLER_CS, encoding="utf-8")

    launcher_exe = DIST / "AlexaAssistant.exe"
    installer_exe = DIST / "AlexaInstaller.exe"

    for cs_file, out_exe in ((launcher_cs, launcher_exe), (installer_cs, installer_exe)):
        proc = subprocess.run(
            [str(csc), "/nologo", "/target:winexe", f"/out:{out_exe}", "/r:System.Windows.Forms.dll", str(cs_file)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Gagal compile {out_exe.name}: {proc.stdout}\n{proc.stderr}")

    launcher_cs.unlink(missing_ok=True)
    installer_cs.unlink(missing_ok=True)

    return [launcher_exe, installer_exe]


if __name__ == "__main__":
    exes = build_windows_exes()
    deb = build_linux_deb()
    for p in [*exes, deb]:
        print(f"BUILT: {p} ({p.stat().st_size} bytes)")
