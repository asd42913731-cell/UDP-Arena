"""UDP Arena launcher: client updater, saved server list, and one-click host creation."""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import hashlib
import hmac
import ipaddress
import json
import secrets
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

APP_NAME = "UDP Arena"
REPOSITORY = "asd42913731-cell/UDP-Arena"
GITHUB_RELEASE_API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
APP_ROOT = Path(os.environ.get("LOCALAPPDATA", Path.home())) / APP_NAME
VERSIONS_DIR = APP_ROOT / "versions"
SERVER_VERSIONS_DIR = APP_ROOT / "server_versions"
CONFIG_PATH = APP_ROOT / "settings.json"
SERVERS_PATH = APP_ROOT / "servers.json"
USER_AGENT = "UDP-Arena-Launcher/2.0"
DEFAULT_PORT = 5000


class LauncherReturnBridge:
    """A local-only IPC bridge so the running Launcher can show its menu again."""
    def __init__(self):
        self.token = secrets.token_urlsafe(32)
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.listener.setblocking(False)
        self.port = self.listener.getsockname()[1]
        self.client_process = None
        self.return_requested = False
        self.client_exit_seen_at = None

    def poll_return_request(self):
        """Return True only for a child Client carrying this launcher's secret token."""
        received = False
        while True:
            try:
                connection, _address = self.listener.accept()
            except BlockingIOError:
                break
            except OSError:
                break
            try:
                connection.settimeout(0.3)
                raw = connection.recv(4096)
                packet = json.loads(raw.decode("utf-8"))
                supplied = str(packet.get("token", ""))
                if (packet.get("action") == "return_to_server_menu"
                        and secrets.compare_digest(supplied, self.token)):
                    received = True
            except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
                pass
            finally:
                try:
                    connection.close()
                except OSError:
                    pass
        if received:
            self.return_requested = True
        return self.return_requested

    def close(self):
        try:
            self.listener.close()
        except OSError:
            pass


def find_tailscale_ipv4():
    """Find the active Tailscale IPv4 using its CLI, then Windows adapter data."""
    candidates = []
    cli = shutil.which("tailscale")
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    for candidate in (
        cli,
        os.path.join(program_files, "Tailscale", "tailscale.exe"),
        os.path.join(program_files_x86, "Tailscale", "tailscale.exe"),
    ):
        if candidate and candidate not in candidates and os.path.isfile(candidate):
            candidates.append(candidate)

    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for executable in candidates:
        try:
            result = subprocess.run(
                [executable, "ip", "-4"], capture_output=True, text=True,
                timeout=4, check=False, creationflags=no_window,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        for token in re.findall(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])", result.stdout or ""):
            try:
                address = ipaddress.IPv4Address(token)
                if address in ipaddress.ip_network("100.64.0.0/10"):
                    return str(address)
            except ValueError:
                continue

    # If the CLI exists but reports no address, Tailscale is not currently connected.
    if candidates:
        return ""

    # The Tailscale adapter can be discovered even when its CLI is not on PATH.
    if os.name == "nt":
        powershell = shutil.which("powershell") or shutil.which("pwsh")
        if powershell:
            command = (
                "Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue "
                "| Select-Object -ExpandProperty IPAddress"
            )
            try:
                result = subprocess.run(
                    [powershell, "-NoProfile", "-Command", command],
                    capture_output=True, text=True, timeout=5, check=False,
                    creationflags=no_window,
                )
                for token in (result.stdout or "").split():
                    try:
                        address = ipaddress.IPv4Address(token.strip())
                        if address in ipaddress.ip_network("100.64.0.0/10"):
                            return str(address)
                    except ValueError:
                        continue
            except (OSError, subprocess.SubprocessError):
                pass
    return ""


def detect_lan_ipv4():
    """Get the preferred outbound LAN IPv4 without sending application data."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # UDP connect only selects a route; it does not transmit a datagram.
        probe.connect(("192.0.2.1", 80))
        address = probe.getsockname()[0]
        if address and not ipaddress.ip_address(address).is_loopback:
            return address
    except (OSError, ValueError):
        pass
    finally:
        probe.close()

    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_DGRAM):
            address = item[4][0]
            ip = ipaddress.ip_address(address)
            if ip.version == 4 and not ip.is_loopback and not ip.is_link_local:
                return address
    except (OSError, ValueError):
        pass
    return ""


def detect_public_ipv4():
    """Best-effort public egress IPv4 discovery; port forwarding/CGNAT still needs checking."""
    request = urllib.request.Request(
        "https://api.ipify.org",
        headers={"User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            value = response.read(64).decode("ascii", errors="ignore").strip()
        address = ipaddress.ip_address(value)
        if address.version == 4 and address.is_global:
            return str(address)
    except (OSError, ValueError, UnicodeDecodeError):
        pass
    return ""


def detect_server_share_addresses():
    """Prefer Tailscale, then public IPv4, then LAN IPv4; keep a local route for the host PC."""
    tailscale_ip = find_tailscale_ipv4()
    lan_ip = detect_lan_ipv4()
    public_ip = "" if tailscale_ip else detect_public_ipv4()
    preferred = tailscale_ip or public_ip or lan_ip
    local_connect = tailscale_ip or lan_ip or preferred
    return {
        "tailscale": tailscale_ip,
        "public": public_ip,
        "lan": lan_ip,
        "preferred": preferred,
        "local_connect": local_connect,
        "kind": ("Tailscale" if tailscale_ip else
                 ("公開 IPv4" if public_ip else
                  ("區域網路 IPv4" if lan_ip else "未偵測到可分享的 IPv4"))),
    }


def http_get_json(url):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT,
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28"},
    )
    with urllib.request.urlopen(request, timeout=25) as response:
        return json.loads(response.read().decode("utf-8"))


def is_loopback_host(host):
    """Return True for localhost and loopback IPs, which are only local to this PC."""
    value = str(host or "").strip().lower().rstrip(".")
    if value in {"localhost", "ip6-localhost"}:
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def clean_server_records(records):
    return [
        item for item in records
        if isinstance(item, dict) and item.get("host") and not is_loopback_host(item.get("host"))
    ]


def load_servers():
    try:
        data = json.loads(SERVERS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, list):
            cleaned = clean_server_records(data)
            # Migrate old lists automatically: localhost entries are never shared servers.
            if cleaned != data:
                write_servers(cleaned)
            return cleaned
    except (OSError, json.JSONDecodeError):
        pass
    return []


def write_servers(records):
    APP_ROOT.mkdir(parents=True, exist_ok=True)
    cleaned = clean_server_records(records)
    SERVERS_PATH.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")


def load_config():
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_config(config):
    APP_ROOT.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")


def fetch_latest_release():
    release = http_get_json(GITHUB_RELEASE_API)
    if release.get("draft") or release.get("prerelease"):
        raise RuntimeError("目前沒有可供玩家使用的正式版本。")
    tag = str(release.get("tag_name", ""))
    manifest_asset = next((a for a in release.get("assets", [])
                           if a.get("name", "").lower() == "manifest.json"), None)
    if not manifest_asset:
        raise RuntimeError("最新 GitHub Release 找不到 manifest.json。")
    manifest = http_get_json(manifest_asset["browser_download_url"])
    for key in ("version", "package_url", "sha256"):
        if not manifest.get(key):
            raise RuntimeError(f"更新資訊缺少欄位：{key}")
    if str(manifest["version"]) != tag or len(str(manifest["sha256"])) != 64:
        raise RuntimeError("更新資訊版本或 SHA-256 格式錯誤。")
    return release, manifest


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_version(version):
    version = str(version)
    return bool(version) and all(ch.isalnum() or ch in "._-" for ch in version)


def install_client_update(manifest):
    version = str(manifest["version"])
    if not safe_version(version):
        raise RuntimeError("更新版本號格式不合法。")
    target = VERSIONS_DIR / version
    exe = target / "ArenaClient" / "ArenaClient.exe"
    if exe.is_file():
        return exe
    VERSIONS_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="udp_arena_update_") as temp_name:
        temp_dir = Path(temp_name)
        archive = temp_dir / "client.zip"
        request = urllib.request.Request(manifest["package_url"], headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=180) as response, archive.open("wb") as out:
            shutil.copyfileobj(response, out)
        if sha256_file(archive).lower() != str(manifest["sha256"]).lower():
            raise RuntimeError("更新檔 SHA-256 驗證失敗，已取消安裝。")
        staging = temp_dir / "staging"
        staging.mkdir()
        with zipfile.ZipFile(archive) as package:
            root = staging.resolve()
            for item in package.infolist():
                member = PurePosixPath(item.filename.replace("\\", "/"))
                if member.is_absolute() or ".." in member.parts or (member.parts and ":" in member.parts[0]):
                    raise RuntimeError("更新檔包含不安全的路徑。")
                destination = (staging / Path(*member.parts)).resolve()
                if root not in destination.parents and destination != root:
                    raise RuntimeError("更新檔包含不安全的路徑。")
            package.extractall(staging)
        packaged = staging / "ArenaClient"
        if not (packaged / "ArenaClient.exe").is_file():
            raise RuntimeError("更新包格式錯誤：找不到 ArenaClient/ArenaClient.exe。")
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(staging, target)
    return exe


def latest_server_asset(release):
    tag = str(release.get("tag_name", ""))
    expected = f"UDP-Arena-Server-{tag}.exe"
    asset = next((a for a in release.get("assets", []) if a.get("name") == expected), None)
    if not asset or not asset.get("browser_download_url"):
        raise RuntimeError(f"最新版本找不到伺服器程式：{expected}")
    digest = str(asset.get("digest") or "")
    if not digest.startswith("sha256:") or len(digest) != 71:
        raise RuntimeError("GitHub Release 沒有提供有效的 Server SHA-256。")
    return asset, digest.split(":", 1)[1].lower()


def ensure_server_exe(release):
    version = str(release.get("tag_name", ""))
    if not safe_version(version):
        raise RuntimeError("伺服器版本號格式不合法。")
    target_dir = SERVER_VERSIONS_DIR / version
    exe = target_dir / f"UDP-Arena-Server-{version}.exe"
    if exe.is_file():
        return exe
    asset, expected_sha = latest_server_asset(release)
    target_dir.mkdir(parents=True, exist_ok=True)
    temp = exe.with_suffix(".exe.download")
    request = urllib.request.Request(asset["browser_download_url"], headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=180) as response, temp.open("wb") as out:
            shutil.copyfileobj(response, out)
        if sha256_file(temp).lower() != expected_sha:
            raise RuntimeError("Server EXE SHA-256 驗證失敗，已取消安裝。")
        temp.replace(exe)
    finally:
        if temp.exists():
            temp.unlink(missing_ok=True)
    return exe


# Windows DPAPI protects optionally remembered server passwords for the current Windows account.
def dpapi_encrypt(text):
    if sys.platform != "win32" or not text:
        return ""
    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]
    raw = text.encode("utf-8")
    in_buf = ctypes.create_string_buffer(raw)
    in_blob = DATA_BLOB(len(raw), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = DATA_BLOB()
    crypt32 = ctypes.WinDLL("Crypt32.dll", use_last_error=True)
    kernel32 = ctypes.WinDLL("Kernel32.dll", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [ctypes.POINTER(DATA_BLOB), ctypes.c_wchar_p,
                                         ctypes.POINTER(DATA_BLOB), ctypes.c_void_p,
                                         ctypes.c_void_p, ctypes.wintypes.DWORD,
                                         ctypes.POINTER(DATA_BLOB)]
    crypt32.CryptProtectData.restype = ctypes.wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    ok = crypt32.CryptProtectData(ctypes.byref(in_blob), "UDP Arena server password", None, None, None, 0,
                                  ctypes.byref(out_blob))
    if not ok:
        raise OSError(ctypes.get_last_error(), "CryptProtectData failed")
    try:
        encrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        return base64.b64encode(encrypted).decode("ascii")
    finally:
        kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def dpapi_decrypt(encoded):
    if sys.platform != "win32" or not encoded:
        return ""
    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]
    raw = base64.b64decode(encoded)
    in_buf = ctypes.create_string_buffer(raw)
    in_blob = DATA_BLOB(len(raw), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = DATA_BLOB()
    crypt32 = ctypes.WinDLL("Crypt32.dll", use_last_error=True)
    kernel32 = ctypes.WinDLL("Kernel32.dll", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [ctypes.POINTER(DATA_BLOB), ctypes.POINTER(ctypes.c_wchar_p),
                                           ctypes.POINTER(DATA_BLOB), ctypes.c_void_p,
                                           ctypes.c_void_p, ctypes.wintypes.DWORD,
                                           ctypes.POINTER(DATA_BLOB)]
    crypt32.CryptUnprotectData.restype = ctypes.wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    ok = crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob))
    if not ok:
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData).decode("utf-8")
    finally:
        kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def parse_endpoint(value):
    value = (value or "").strip()
    if not value:
        raise ValueError("請輸入伺服器 IP 或網域。")
    if value.startswith("[") and "]" in value:
        host, rest = value[1:].split("]", 1)
        port = int(rest[1:]) if rest.startswith(":") else DEFAULT_PORT
    elif value.count(":") == 1:
        maybe_host, maybe_port = value.rsplit(":", 1)
        if maybe_port.isdigit():
            host, port = maybe_host, int(maybe_port)
        else:
            host, port = value, DEFAULT_PORT
    else:
        host, port = value, DEFAULT_PORT
    if not host or not 1 <= port <= 65535:
        raise ValueError("伺服器 IP 或連接埠格式不正確。")
    return host, port


def query_server(host, port, timeout=1.5):
    """Query a UDP Arena server; None means offline or incompatible old server."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(json.dumps({"type": "query"}).encode("utf-8"), (host, port))
        raw, address = sock.recvfrom(8192)
        packet = json.loads(raw.decode("utf-8"))
        if address[1] != port or packet.get("type") != "server_info":
            return None
        return packet
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    finally:
        sock.close()


def verify_server_password(host, port, password, timeout=3.0):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        address = (host, port)
        sock.sendto(json.dumps({"type": "auth_start", "name": "Launcher"}).encode("utf-8"), address)
        raw, source = sock.recvfrom(8192)
        challenge = json.loads(raw.decode("utf-8"))
        if source[1] != port or challenge.get("type") != "auth_challenge":
            return False
        salt = bytes.fromhex(challenge["salt"])
        nonce = str(challenge["nonce"])
        iterations = int(challenge["iterations"])
        if len(salt) < 16 or len(nonce) < 32 or not 10000 <= iterations <= 1000000:
            return False
        key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations, dklen=32)
        proof = hmac.new(key, nonce.encode("ascii"), hashlib.sha256).hexdigest()
        sock.sendto(json.dumps({"type": "auth_check", "proof": proof}).encode("utf-8"), address)
        raw, source = sock.recvfrom(8192)
        response = json.loads(raw.decode("utf-8"))
        return source[1] == port and response.get("type") == "auth_ok"
    except (OSError, ValueError, KeyError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    finally:
        sock.close()


def ask_password(parent, server_name, remembered=""):
    if remembered:
        if messagebox.askyesno(APP_NAME, f"要使用已記住的「{server_name}」密碼嗎？", parent=parent):
            return remembered, True
    dialog = tk.Toplevel(parent)
    dialog.title("伺服器密碼")
    dialog.resizable(False, False)
    dialog.transient(parent)
    dialog.grab_set()
    result = {"password": None, "remember": False}
    ttk.Label(dialog, text=f"「{server_name}」需要加入密碼", padding=(18, 16, 18, 8)).pack(anchor="w")
    entry = ttk.Entry(dialog, show="*", width=34)
    entry.pack(padx=18, pady=6, fill="x")
    remember_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(dialog, text="記住這台電腦上的密碼", variable=remember_var).pack(anchor="w", padx=18, pady=6)
    buttons = ttk.Frame(dialog, padding=12)
    buttons.pack(fill="x")
    def confirm():
        value = entry.get()
        if not value:
            messagebox.showwarning(APP_NAME, "請輸入伺服器密碼。", parent=dialog)
            return
        result.update(password=value, remember=remember_var.get())
        dialog.destroy()
    ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="right", padx=(6, 0))
    ttk.Button(buttons, text="確認", command=confirm).pack(side="right")
    entry.bind("<Return>", lambda _e: confirm())
    dialog.update_idletasks()
    dialog.geometry(f"+{parent.winfo_rootx()+parent.winfo_width()//2-dialog.winfo_width()//2}+{parent.winfo_rooty()+parent.winfo_height()//2-dialog.winfo_height()//2}")
    entry.focus_set()
    parent.wait_window(dialog)
    return result["password"], result["remember"]


def ask_create_options(parent, addresses):
    dialog = tk.Toplevel(parent)
    dialog.title("建立伺服器")
    dialog.resizable(False, False)
    dialog.transient(parent)
    dialog.grab_set()
    result = {"value": None}
    body = ttk.Frame(dialog, padding=18)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text="伺服器名稱").grid(row=0, column=0, sticky="w", pady=5)
    name_var = tk.StringVar(value="我的 UDP Arena")
    ttk.Entry(body, textvariable=name_var, width=34).grid(row=0, column=1, sticky="ew", pady=5)
    ttk.Label(body, text="加入密碼（可留空）").grid(row=1, column=0, sticky="w", pady=5)
    password_var = tk.StringVar()
    ttk.Entry(body, textvariable=password_var, show="*", width=34).grid(row=1, column=1, sticky="ew", pady=5)
    ttk.Label(body, text="最大玩家數").grid(row=2, column=0, sticky="w", pady=5)
    max_var = tk.IntVar(value=4)
    ttk.Spinbox(body, from_=2, to=4, textvariable=max_var, width=8).grid(row=2, column=1, sticky="w", pady=5)

    address_options = []
    address_to_value = {}
    if addresses.get("tailscale"):
        label = f"Tailscale（推薦，同 Tailscale 網路的朋友）：{addresses['tailscale']}"
        address_options.append(label)
        address_to_value[label] = addresses["tailscale"]
    if addresses.get("public"):
        label = f"公開 IPv4（外網加入；需 UDP 5000 轉發）：{addresses['public']}"
        if label not in address_to_value:
            address_options.append(label)
            address_to_value[label] = addresses["public"]
    if addresses.get("lan"):
        label = f"區域網路 IPv4（同一個 Wi-Fi／區網）：{addresses['lan']}"
        if label not in address_to_value:
            address_options.append(label)
            address_to_value[label] = addresses["lan"]

    ttk.Label(body, text="分享給其他玩家的 IP").grid(row=3, column=0, sticky="w", pady=5)
    if address_options:
        address_var = tk.StringVar(value=address_options[0])
        address_combo = ttk.Combobox(body, textvariable=address_var, values=address_options,
                                     state="readonly", width=55)
        address_combo.grid(row=3, column=1, sticky="ew", pady=5)
        default_share_host = address_to_value[address_options[0]]
        info_text = ("伺服器會監聽所有網路介面（0.0.0.0），不會綁定 127.0.0.1。"
                     "優先使用 Tailscale；公開 IPv4 需要路由器轉發 UDP 5000，且須確認不是 CGNAT；"
                     "區域網路 IPv4 只適用同一個 Wi-Fi／區網。")
    else:
        address_var = tk.StringVar(value="未偵測到可分享的 IPv4")
        address_combo = ttk.Combobox(body, textvariable=address_var, values=[address_var.get()],
                                     state="disabled", width=55)
        address_combo.grid(row=3, column=1, sticky="ew", pady=5)
        default_share_host = ""
        info_text = "找不到非本機 IPv4。請先連上網路或啟動 Tailscale，再建立可供其他玩家加入的伺服器。"
    ttk.Label(body, text=info_text, foreground="#777777", wraplength=430,
              justify="left").grid(row=4, column=0, columnspan=2, sticky="w", pady=(2, 8))

    remember_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(body, text="記住本機伺服器密碼", variable=remember_var).grid(
        row=5, column=0, columnspan=2, sticky="w", pady=8
    )
    button_row = ttk.Frame(body)
    button_row.grid(row=6, column=0, columnspan=2, sticky="e", pady=(12, 0))

    def confirm():
        name = name_var.get().strip()[:32]
        if not name:
            messagebox.showwarning(APP_NAME, "請輸入伺服器名稱。", parent=dialog)
            return
        if not default_share_host:
            messagebox.showwarning(APP_NAME, "目前沒有可分享的 IPv4，請先連上 Tailscale 或區域網路。", parent=dialog)
            return
        try:
            max_players = int(max_var.get())
        except (TypeError, ValueError):
            max_players = 4
        if max_players not in (2, 3, 4):
            messagebox.showwarning(APP_NAME, "最大玩家數只能設定為 2、3 或 4。", parent=dialog)
            return
        selected_share_host = address_to_value.get(address_var.get(), default_share_host)
        if is_loopback_host(selected_share_host):
            messagebox.showwarning(APP_NAME, "分享位址不能是 127.0.0.1 或 localhost。", parent=dialog)
            return
        if selected_share_host == addresses.get("public"):
            local_connect_host = addresses.get("tailscale") or addresses.get("lan") or selected_share_host
        else:
            local_connect_host = selected_share_host
        result["value"] = {
            "name": name,
            "password": password_var.get(),
            "max_players": max_players,
            "remember": remember_var.get(),
            "share_host": selected_share_host,
            "local_host": local_connect_host,
        }
        dialog.destroy()

    ttk.Button(button_row, text="取消", command=dialog.destroy).pack(side="right", padx=(6, 0))
    ttk.Button(button_row, text="建立", command=confirm).pack(side="right")
    dialog.update_idletasks()
    dialog.geometry(f"+{parent.winfo_rootx()+parent.winfo_width()//2-dialog.winfo_width()//2}+{parent.winfo_rooty()+parent.winfo_height()//2-dialog.winfo_height()//2}")
    parent.wait_window(dialog)
    return result["value"]


def launch_client(root, bridge, installed_exe, host, port, password="", pending_record=None):
    env = os.environ.copy()
    if password:
        env["UDP_ARENA_JOIN_PASSWORD"] = password
    else:
        env.pop("UDP_ARENA_JOIN_PASSWORD", None)
    if pending_record:
        env["UDP_ARENA_PENDING_SERVER"] = json.dumps(pending_record, ensure_ascii=False)
    else:
        env.pop("UDP_ARENA_PENDING_SERVER", None)

    # Keep this Launcher process alive (hidden) while the Pygame Client is running.
    # The Client sends a token-authenticated loopback IPC message to return here.
    env["UDP_ARENA_RETURN_HOST"] = "127.0.0.1"
    env["UDP_ARENA_RETURN_PORT"] = str(bridge.port)
    env["UDP_ARENA_RETURN_TOKEN"] = bridge.token
    try:
        process = subprocess.Popen([str(installed_exe), host, "--port", str(port)],
                                   cwd=str(installed_exe.parent), env=env, close_fds=True)
    except OSError as exc:
        messagebox.showerror(APP_NAME, f"無法啟動遊戲：\n{exc}", parent=root)
        return False
    bridge.client_process = process
    bridge.return_requested = False
    bridge.client_exit_seen_at = None
    root.withdraw()
    return True


def build_main_window(root, bridge, installed_exe, release):
    root.title("UDP Arena Launcher")
    root.geometry("720x650")
    root.minsize(640, 540)
    root.deiconify()
    style = ttk.Style(root)
    try:
        style.theme_use("vista")
    except tk.TclError:
        pass

    outer = ttk.Frame(root, padding=22)
    outer.pack(fill="both", expand=True)
    ttk.Label(outer, text="UDP ARENA", font=("Segoe UI", 24, "bold")).pack(pady=(2, 0))
    ttk.Label(outer, text="多人連線競技遊戲", foreground="#777777").pack(pady=(0, 18))

    top = ttk.Frame(outer)
    top.pack(fill="x", pady=(0, 16))
    ttk.Button(top, text="加入伺服器", command=lambda: join_manual()).pack(side="left", fill="x", expand=True, padx=(0, 8), ipady=10)
    ttk.Button(top, text="建立伺服器", command=lambda: create_server()).pack(side="left", fill="x", expand=True, padx=(8, 0), ipady=10)

    heading = ttk.Frame(outer)
    heading.pack(fill="x", pady=(2, 8))
    ttk.Label(heading, text="已保存的伺服器", font=("Segoe UI", 13, "bold")).pack(side="left")
    ttk.Button(heading, text="重新整理狀態", command=lambda: render_servers()).pack(side="right")

    list_frame = ttk.Frame(outer)
    list_frame.pack(fill="both", expand=True)
    canvas = tk.Canvas(list_frame, highlightthickness=0)
    scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=canvas.yview)
    rows = ttk.Frame(canvas)
    rows.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
    canvas_window = canvas.create_window((0, 0), window=rows, anchor="nw")
    canvas.configure(yscrollcommand=scrollbar.set)
    canvas.bind("<Configure>", lambda e: canvas.itemconfigure(canvas_window, width=e.width))
    canvas.pack(side="left", fill="both", expand=True)
    scrollbar.pack(side="right", fill="y")

    def join_record(record):
        host = str(record.get("host", "")).strip()
        connect_host = str(record.get("local_host") or host).strip()
        try:
            port = int(record.get("port", DEFAULT_PORT))
        except (TypeError, ValueError):
            port = DEFAULT_PORT
        info = query_server(connect_host, port)
        if not info:
            messagebox.showwarning(APP_NAME,
                f"目前無法連線到「{record.get('name', host)}」。\\n伺服器可能已關閉，或網路暫時無法到達。\\n這筆紀錄會保留，你也可以稍後再試。", parent=root)
            render_servers()
            return
        password = ""
        remembered = ""
        if info.get("password_required"):
            try:
                remembered = dpapi_decrypt(record.get("password_dpapi", ""))
            except Exception:
                remembered = ""
            password, remember = ask_password(root, info.get("server_name", record.get("name", host)), remembered)
            if password is None:
                return
            if not verify_server_password(connect_host, port, password):
                messagebox.showerror(APP_NAME, "伺服器密碼錯誤，請重新輸入。", parent=root)
                password, remember = ask_password(root, info.get("server_name", record.get("name", host)))
                if password is None:
                    return
                if not verify_server_password(connect_host, port, password):
                    messagebox.showerror(APP_NAME, "密碼驗證失敗，請確認密碼是否正確。", parent=root)
                    return
        pending = {"host": host, "port": port,
                   "name": info.get("server_name") or record.get("name") or host,
                   "password_required": bool(info.get("password_required"))}
        if record.get("local_host") and not is_loopback_host(record.get("local_host")):
            pending["local_host"] = str(record["local_host"])
        if info.get("password_required"):
            if remember:
                try:
                    pending["password_dpapi"] = dpapi_encrypt(password)
                except Exception as exc:
                    messagebox.showwarning(APP_NAME, f"無法安全保存密碼，本次仍可正常加入。\n{exc}", parent=root)
            else:
                pending["forget_password"] = True
        elif record.get("password_dpapi"):
            pending["forget_password"] = True
        launch_client(root, bridge, installed_exe, connect_host, port, password, pending)

    def join_manual():
        value = simpledialog.askstring(APP_NAME, "請輸入伺服器 IP 或網域（可加 :連接埠）：", parent=root)
        if not value:
            return
        try:
            host, port = parse_endpoint(value)
        except ValueError as exc:
            messagebox.showerror(APP_NAME, str(exc), parent=root)
            return
        info = query_server(host, port)
        if not info:
            messagebox.showerror(APP_NAME, "找不到 UDP Arena 伺服器。\\n請確認 IP、連接埠及伺服器是否正在執行。", parent=root)
            return
        record = {"host": host, "port": port,
                  "name": info.get("server_name") or host,
                  "password_required": bool(info.get("password_required"))}
        join_record(record)

    def create_server():
        if release is None:
            messagebox.showerror(APP_NAME, "目前無法取得 GitHub Release 資訊，暫時不能下載 Server。", parent=root)
            return
        addresses = detect_server_share_addresses()
        options = ask_create_options(root, addresses)
        if not options:
            return
        try:
            server_exe = ensure_server_exe(release)
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"無法下載伺服器程式：\\n{exc}", parent=root)
            return
        env = os.environ.copy()
        env["UDP_ARENA_SERVER_NAME"] = options["name"]
        env["UDP_ARENA_MAX_PLAYERS"] = str(options["max_players"])
        if options["password"]:
            env["UDP_ARENA_SERVER_PASSWORD"] = options["password"]
        else:
            env.pop("UDP_ARENA_SERVER_PASSWORD", None)
        # Run the console-built Server EXE without opening a visible terminal.
        # Keep stdout/stderr in a log file so startup errors remain diagnosable.
        APP_ROOT.mkdir(parents=True, exist_ok=True)
        server_log_path = APP_ROOT / "server.log"
        no_console = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            with server_log_path.open("ab") as server_log:
                proc = subprocess.Popen(
                    [str(server_exe), "--port", str(DEFAULT_PORT)],
                    cwd=str(server_exe.parent),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=server_log,
                    stderr=subprocess.STDOUT,
                    creationflags=no_console,
                    close_fds=True,
                )
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"無法在背景啟動 Server：\n{exc}", parent=root)
            return
        info = None
        for _ in range(30):
            if proc.poll() is not None:
                break
            info = query_server(options["local_host"], DEFAULT_PORT, timeout=0.25)
            if info:
                break
            time.sleep(0.25)
        if not info:
            messagebox.showerror(APP_NAME,
                "Server 沒有成功啟動。可能是 UDP 5000 已被其他程式使用。\n"
                f"請查看背景記錄檔：\n{server_log_path}", parent=root)
            return
        share_host = options["share_host"]
        # The Server binds 0.0.0.0, so the selected Tailscale/LAN address is usable
        # by this PC and other peers on that network. Never save localhost as a server.
        pending = {"host": share_host, "port": DEFAULT_PORT,
                   "name": options["name"],
                   "password_required": bool(options["password"])}
        local_host = str(options.get("local_host") or share_host)
        if local_host != share_host and not is_loopback_host(local_host):
            pending["local_host"] = local_host
        if options["password"] and options["remember"]:
            try:
                pending["password_dpapi"] = dpapi_encrypt(options["password"])
            except Exception as exc:
                messagebox.showwarning(APP_NAME, f"無法安全保存密碼，本次仍會使用該密碼。\\n{exc}", parent=root)
        address_kind = ("Tailscale IP" if share_host == addresses.get("tailscale") else
                        ("公開 IPv4" if share_host == addresses.get("public") else "區域網路 IPv4"))
        messagebox.showinfo(APP_NAME,
            f"伺服器已在背景啟動！\n\n分享位址：{share_host}:{DEFAULT_PORT}（{address_kind}）\n"
            "不會顯示終端機視窗，Server 會持續在背景執行。\n"
            f"啟動記錄檔：{server_log_path}\n\n"
            "若使用 Tailscale，朋友必須加入相同 Tailscale 網路；"
            "若使用公開 IPv4，路由器必須轉發 UDP 5000 且不能受 CGNAT 阻擋；"
            "若使用區域網路 IPv4，朋友必須位於同一個區域網路。", parent=root)
        launch_client(root, bridge, installed_exe, local_host, DEFAULT_PORT,
                      options["password"], pending)

    def delete_record(record):
        name = record.get("name") or record.get("host")
        if not messagebox.askyesno(APP_NAME, f"確定要從已保存清單刪除「{name}」嗎？\\n不會關閉對方的伺服器。", parent=root):
            return
        records = load_servers()
        records = [r for r in records if not (str(r.get("host", "")).lower() == str(record.get("host", "")).lower()
                                                and int(r.get("port", DEFAULT_PORT)) == int(record.get("port", DEFAULT_PORT)))]
        write_servers(records)
        render_servers()

    def render_servers():
        for child in rows.winfo_children():
            child.destroy()
        records = load_servers()
        if not records:
            ttk.Label(rows, text="目前沒有保存的伺服器。\\n點擊「加入伺服器」輸入朋友的 IP，或點擊「建立伺服器」自己開房。",
                      justify="center", foreground="#777777", padding=28).pack(fill="x")
            return
        for record in records:
            host = str(record.get("host", ""))
            try:
                port = int(record.get("port", DEFAULT_PORT))
            except (TypeError, ValueError):
                port = DEFAULT_PORT
            connect_host = str(record.get("local_host") or host).strip()
            info = query_server(connect_host, port, timeout=0.55)
            card = ttk.Frame(rows, padding=10, relief="solid")
            card.pack(fill="x", pady=5)
            title = str(record.get("name") or host)
            status_text = "離線"
            if info:
                status_text = f"線上 · {info.get('players', 0)}/{info.get('max_players', 4)} 人"
            top_line = ttk.Frame(card)
            top_line.pack(fill="x")
            ttk.Label(top_line, text=title, font=("Segoe UI", 11, "bold")).pack(side="left")
            ttk.Label(top_line, text=status_text,
                      foreground=("#16834a" if info else "#888888")).pack(side="right")
            sub = f"{host}:{port}  ·  {'需要密碼' if record.get('password_required') else '無密碼'}"
            ttk.Label(card, text=sub, foreground="#777777").pack(anchor="w", pady=(3, 8))
            actions = ttk.Frame(card)
            actions.pack(fill="x")
            join_btn = ttk.Button(actions, text="加入", command=lambda r=record: join_record(r))
            join_btn.pack(side="left", fill="x", expand=True, padx=(0, 6))
            if not info:
                join_btn.state(["disabled"])
            ttk.Button(actions, text="刪除", command=lambda r=record: delete_record(r)).pack(side="left", padx=(6, 0))

    render_servers()
    ttk.Label(outer, text=f"Client 版本：{release.get('tag_name', '已安裝版本') if release else '離線模式'}  ·  UDP Arena",
              foreground="#888888").pack(pady=(12, 0))
    return render_servers


def main():
    APP_ROOT.mkdir(parents=True, exist_ok=True)
    root = tk.Tk()
    root.withdraw()
    bridge = LauncherReturnBridge()
    release = None
    installed_exe = None
    update_error = None
    try:
        release, manifest = fetch_latest_release()
        config = load_config()
        if config.get("last_version") != manifest["version"]:
            messagebox.showinfo(APP_NAME,
                f"目前遊戲版本：{manifest['version']}\n正在檢查並安裝最新版，請稍候。", parent=root)
        installed_exe = install_client_update(manifest)
        config["last_version"] = manifest["version"]
        save_config(config)
    except Exception as exc:
        update_error = exc
        existing = sorted(VERSIONS_DIR.glob("*/ArenaClient/ArenaClient.exe"), reverse=True)
        if existing:
            installed_exe = existing[0]
        else:
            messagebox.showerror(APP_NAME, f"目前無法下載遊戲：\n{exc}", parent=root)
            bridge.close()
            root.destroy()
            return
    if update_error and not installed_exe:
        bridge.close()
        root.destroy()
        return
    render_servers = build_main_window(root, bridge, installed_exe, release)
    if update_error:
        messagebox.showwarning(APP_NAME,
            f"無法檢查最新更新，將使用已安裝版本。\n{update_error}", parent=root)

    def monitor_client():
        if not root.winfo_exists():
            return
        bridge.poll_return_request()
        process = bridge.client_process
        if process is not None:
            exit_code = process.poll()
            if exit_code is not None:
                if bridge.return_requested:
                    bridge.client_process = None
                    bridge.return_requested = False
                    bridge.client_exit_seen_at = None
                    root.deiconify()
                    root.lift()
                    try:
                        root.focus_force()
                    except tk.TclError:
                        pass
                    render_servers()
                else:
                    # Normal game exit (window X / 離開遊戲) closes the whole app.
                    root.destroy()
                    return
        root.after(120, monitor_client)

    def close_launcher():
        bridge.close()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", close_launcher)
    root.after(120, monitor_client)
    try:
        root.mainloop()
    finally:
        bridge.close()


if __name__ == "__main__":
    main()
