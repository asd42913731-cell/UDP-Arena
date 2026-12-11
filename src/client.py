import argparse
import hashlib
import hmac
import ipaddress
import json
import math
import socket
import sys
import time
import os

# Ask SDL to display the native IME candidate window on supported systems.
os.environ.setdefault('SDL_IME_SHOW_UI', '1')

import pygame

# Read physical keys on Windows so Chinese IME mode does not affect movement.
if sys.platform == "win32":
    import ctypes
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    def physical_key_down(vk):
        return bool(_user32.GetAsyncKeyState(vk) & 0x8000)
    def this_window_is_foreground(window_handle):
        return bool(window_handle) and int(_user32.GetForegroundWindow()) == int(window_handle)
else:
    def physical_key_down(vk):
        return False
    def this_window_is_foreground(window_handle):
        return True

# Read the real insertion position from the Windows IME. Arrow keys are
# consumed by the IME, so SDL/Pygame KEYDOWN and TEXTEDITING.start can be stale.
if sys.platform == "win32":
    _imm32 = ctypes.WinDLL("imm32", use_last_error=True)
    _imm32.ImmGetContext.argtypes = [ctypes.c_void_p]
    _imm32.ImmGetContext.restype = ctypes.c_void_p
    _imm32.ImmReleaseContext.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _imm32.ImmReleaseContext.restype = ctypes.c_int
    _imm32.ImmGetCompositionStringW.argtypes = [
        ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint
    ]
    _imm32.ImmGetCompositionStringW.restype = ctypes.c_long
    _imm32.ImmNotifyIME.argtypes = [
        ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint
    ]
    _imm32.ImmNotifyIME.restype = ctypes.c_int

    def commit_windows_ime(window_handle):
        """Ask Windows to commit the currently selected IME composition."""
        if not window_handle:
            return
        hwnd = ctypes.c_void_p(int(window_handle))
        himc = _imm32.ImmGetContext(hwnd)
        if not himc:
            return
        try:
            # NI_COMPOSITIONSTR (0x0015), CPS_COMPLETE (0x0001)
            _imm32.ImmNotifyIME(himc, 0x0015, 0x0001, 0)
        finally:
            _imm32.ImmReleaseContext(hwnd, himc)

    def windows_ime_cursor_position(window_handle):
        if not window_handle:
            return None
        hwnd = ctypes.c_void_p(int(window_handle))
        himc = _imm32.ImmGetContext(hwnd)
        if not himc:
            return None
        try:
            # GCS_CURSORPOS = 0x0080
            position = _imm32.ImmGetCompositionStringW(
                himc, 0x0080, None, 0
            )
            return int(position) if position >= 0 else None
        finally:
            _imm32.ImmReleaseContext(hwnd, himc)
else:
    def commit_windows_ime(window_handle):
        return
    def windows_ime_cursor_position(window_handle):
        return None

VIEW_WIDTH, VIEW_HEIGHT = 1280, 720
FPS = 60
FPS_PRESETS = (60, 90, 144, 0)  # 0 means unlimited.
FPS_DROPDOWN_OPTIONS = (("60 FPS", 60), ("90 FPS", 90), ("144 FPS", 144), ("無限制", 0), ("自訂", None))

KEY_ACTIONS = ("shoot", "up", "down", "left", "right")
KEY_ACTION_LABELS = {
    "shoot": "射擊",
    "up": "往前",
    "down": "往後",
    "left": "往左",
    "right": "往右",
}
DEFAULT_KEY_BINDINGS = {
    "shoot": ["mouse:1", None],
    "up": ["key:w", "key:up"],
    "down": ["key:s", "key:down"],
    "left": ["key:a", "key:left"],
    "right": ["key:d", "key:right"],
}
KEY_NAME_TO_VK = {
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "space": 0x20, "tab": 0x09, "return": 0x0D, "escape": 0x1B,
    "backspace": 0x08, "left shift": 0xA0, "right shift": 0xA1,
    "left ctrl": 0xA2, "right ctrl": 0xA3, "left alt": 0xA4, "right alt": 0xA5,
}


def normalize_key_bindings(raw):
    """Return a complete, validated copy of the player's two-slot controls."""
    result = {action: list(values) for action, values in DEFAULT_KEY_BINDINGS.items()}
    if not isinstance(raw, dict):
        return result
    for action in KEY_ACTIONS:
        values = raw.get(action)
        if not isinstance(values, (list, tuple)):
            continue
        for index in range(min(2, len(values))):
            value = values[index]
            if not isinstance(value, str):
                result[action][index] = None
                continue
            value = value.strip().lower()
            if value.startswith("key:") and value[4:].strip():
                result[action][index] = "key:" + value[4:].strip()
            elif value.startswith("mouse:") and value[6:] in ("1", "2", "3"):
                result[action][index] = value
            else:
                result[action][index] = None
    return result


def keybinding_conflicts(bindings):
    """Return every (action, slot) involved in a duplicated keyboard or mouse input."""
    seen = {}
    conflicts = set()
    normalized = normalize_key_bindings(bindings)
    for action in KEY_ACTIONS:
        for slot, binding in enumerate(normalized[action]):
            if not binding:
                continue
            if binding in seen:
                conflicts.add(seen[binding])
                conflicts.add((action, slot))
            else:
                seen[binding] = (action, slot)
    return conflicts


def key_binding_label(binding):
    if not binding:
        return "未設定"
    if binding.startswith("mouse:"):
        return {"mouse:1": "滑鼠左鍵", "mouse:2": "滑鼠中鍵", "mouse:3": "滑鼠右鍵"}.get(binding, "未設定")
    if binding.startswith("key:"):
        name = binding[4:]
        labels = {"up": "↑", "down": "↓", "left": "←", "right": "→",
                  "space": "Space", "left shift": "左 Shift", "right shift": "右 Shift",
                  "left ctrl": "左 Ctrl", "right ctrl": "右 Ctrl"}
        return labels.get(name, name.upper())
    return "未設定"


def key_binding_pressed(binding, key_state, mouse_buttons):
    """Check one saved keyboard or mouse binding, including physical Windows key state."""
    if not binding:
        return False
    if binding.startswith("mouse:"):
        try:
            button = int(binding[6:])
            return 1 <= button <= len(mouse_buttons) and bool(mouse_buttons[button - 1])
        except (ValueError, TypeError):
            return False
    if not binding.startswith("key:"):
        return False
    name = binding[4:]
    if sys.platform == "win32":
        vk = KEY_NAME_TO_VK.get(name)
        if vk is None and len(name) == 1 and name.isalnum():
            vk = ord(name.upper())
        if vk is not None and physical_key_down(vk):
            return True
    try:
        key_code = pygame.key.key_code(name)
        return 0 <= key_code < len(key_state) and bool(key_state[key_code])
    except (ValueError, IndexError, TypeError):
        return False


def key_action_pressed(bindings, action, key_state, mouse_buttons):
    return any(
        key_binding_pressed(binding, key_state, mouse_buttons)
        for binding in bindings.get(action, (None, None))
    )


def key_binding_dialog_rects(view_width, view_height):
    panel = pygame.Rect(view_width // 2 - 320, view_height // 2 - 240, 640, 480)
    slots = {}
    row_top = panel.y + 112
    for index, action in enumerate(KEY_ACTIONS):
        y = row_top + index * 48
        slots[(action, 0)] = pygame.Rect(panel.x + 205, y, 160, 36)
        slots[(action, 1)] = pygame.Rect(panel.x + 385, y, 160, 36)
    back_button = pygame.Rect(view_width // 2 - 78, panel.bottom - 54, 156, 36)
    return panel, slots, back_button


def resolution_dropdown_layout(anchor_button, view_height, option_count, scroll_index):
    """Return a five-row maximum dropdown viewport that stays within the window."""
    visible_count = min(5, max(0, int(option_count)))
    menu_height = visible_count * 34 + max(0, visible_count - 1) * 3
    menu_y = anchor_button.bottom + 3
    if menu_y + menu_height > view_height - 8:
        menu_y = max(8, anchor_button.top - menu_height - 3)
    scroll_index = max(0, min(int(scroll_index), max(0, int(option_count) - 5)))
    dropdown = pygame.Rect(anchor_button.x, menu_y, anchor_button.width, menu_height)
    rows = [
        pygame.Rect(anchor_button.x, menu_y + index * 37, anchor_button.width, 34)
        for index in range(visible_count)
    ]
    return dropdown, rows, scroll_index


def pace_frame(fps_limit, next_deadline, spin_margin=0.0012):
    """Pace frame starts with a monotonic deadline; a limited frame never starts early."""
    now = time.perf_counter()
    try:
        target_fps = int(fps_limit)
    except (TypeError, ValueError):
        target_fps = 0
    if target_fps <= 0:
        return now, now

    period = 1.0 / max(1, target_fps)
    deadline = max(float(next_deadline or 0.0), now)
    remaining = deadline - now
    if remaining > spin_margin:
        time.sleep(remaining - spin_margin)

    while True:
        now = time.perf_counter()
        if now >= deadline:
            break
    # Anchor the next deadline to the actual start time. This also accounts for
    # scheduler oversleep and avoids compensating with an accidentally fast frame.
    return now, now + period


def fps_from_sample(frame_count, elapsed_seconds):
    """Measure completed-frame intervals; avoids one-frame boundary overcounting."""
    if frame_count <= 1 or elapsed_seconds <= 0:
        return 0
    return int((int(frame_count) - 1) / float(elapsed_seconds))


def unsaved_settings_dialog_rects(view_width, view_height):
    """Compact two-button confirmation for leaving settings with unapplied edits."""
    center_x, center_y = view_width // 2, view_height // 2
    panel = pygame.Rect(center_x - 180, center_y - 78, 360, 156)
    save_button = pygame.Rect(center_x - 138, panel.bottom - 52, 120, 36)
    leave_button = pygame.Rect(center_x + 18, panel.bottom - 52, 120, 36)
    return panel, save_button, leave_button


def draw_unsaved_settings_dialog(target_screen, view_width, view_height, font, small, mouse_pos):
    """Draw only the requested title and Save/Leave buttons."""
    overlay = pygame.Surface((view_width, view_height), pygame.SRCALPHA)
    overlay.fill((0, 0, 0, 140))
    target_screen.blit(overlay, (0, 0))

    panel, save_button, leave_button = unsaved_settings_dialog_rects(
        view_width, view_height
    )
    pygame.draw.rect(target_screen, (25, 31, 44), panel, border_radius=12)
    pygame.draw.rect(target_screen, (105, 130, 165), panel, 1, border_radius=12)

    title = font.render("設定尚未儲存", True, WHITE)
    target_screen.blit(title, title.get_rect(center=(panel.centerx, panel.y + 42)))

    save_hover = save_button.collidepoint(mouse_pos)
    leave_hover = leave_button.collidepoint(mouse_pos)
    pygame.draw.rect(
        target_screen, (48, 135, 94) if save_hover else (39, 108, 76),
        save_button, border_radius=7
    )
    pygame.draw.rect(
        target_screen, (165, 67, 78) if leave_hover else (130, 52, 62),
        leave_button, border_radius=7
    )
    save_text = small.render("儲存", True, WHITE)
    leave_text = small.render("離開", True, WHITE)
    target_screen.blit(save_text, save_text.get_rect(center=save_button.center))
    target_screen.blit(leave_text, leave_text.get_rect(center=leave_button.center))
    return save_button, leave_button


CLIENT_BUILD = "dev"
BG = (20, 24, 34)
GRID = (34, 41, 55)
WHITE = (238, 242, 248)
MUTED = (155, 166, 184)
GREEN = (75, 210, 130)
RED = (235, 85, 95)
YELLOW = (250, 205, 85)
PLAYER_COLORS = [(80, 170, 255), (255, 105, 115), (90, 220, 155), (205, 135, 255)]
WORLD_WIDTH, WORLD_HEIGHT = 2560, 1440
GRID_SIZE = 50
PLAYER_RADIUS = 30
POWERUP_RADIUS = 14
POWERUP_ORDER = (
    "double_bullets", "bullet_speed", "ricochet",
    "double_damage", "large_bullets", "move_speed",
)
POWERUP_VISUALS = {
    "double_bullets": ((70, 190, 255), "雙發子彈"),
    "bullet_speed": ((70, 185, 255), "子彈加速"),
    "ricochet": ((175, 105, 255), "子彈反彈"),
    "double_damage": ((255, 90, 80), "傷害加倍"),
    "large_bullets": ((190, 105, 255), "巨大子彈"),
    "move_speed": ((75, 220, 155), "移動加速"),
}
POWERUP_ICON_ATLAS_FILE = os.path.join("assets", "powerups", "powerup_atlas.png")
POWERUP_ICON_CELLS = {
    "double_bullets": (0, 0),
    "bullet_speed": (1, 0),
    "double_damage": (2, 0),
    "large_bullets": (0, 1),
    "move_speed": (1, 1),
    "ricochet": (2, 1),
}
BUFF_DURATION_SECONDS = 10.0

DISPLAY_MODES = ["視窗化", "全螢幕"]
DEFAULT_WINDOW_RESOLUTION = (1280, 720)
DISPLAY_PREVIEW_SECONDS = 10
STANDARD_DISPLAY_RESOLUTIONS = (
    (640, 480), (800, 600), (1024, 768), (1280, 720), (1280, 800),
    (1280, 1024), (1366, 768), (1440, 900), (1600, 900), (1680, 1050),
    (1920, 1080), (1920, 1200), (1920, 1440), (2560, 1080),
    (2560, 1440), (2560, 1600), (3440, 1440), (3840, 2160),
)


def current_display_index():
    """Return the display currently containing the Pygame window, falling back to display 0."""
    try:
        from pygame._sdl2.video import Window
        return max(0, int(Window.from_display_module().display_index))
    except Exception:
        return 0


def aspect_ratio_label(size):
    """Return a familiar monitor ratio, approximating common modes like 1366x768 as 16:9."""
    width, height = (int(size[0]), int(size[1]))
    if width <= 0 or height <= 0:
        return "?"
    ratio = width / height
    common_ratios = (
        (16, 9), (16, 10), (4, 3), (5, 4), (21, 9),
        (32, 9), (3, 2), (4, 5), (3, 4), (9, 16), (1, 1),
    )
    for ratio_width, ratio_height in common_ratios:
        target_ratio = ratio_width / ratio_height
        if abs(ratio - target_ratio) / target_ratio <= 0.025:
            return f"{ratio_width}:{ratio_height}"
    divisor = math.gcd(width, height)
    return f"{width // divisor}:{height // divisor}"


def resolution_label(size):
    width, height = int(size[0]), int(size[1])
    return f"{width} × {height} ({aspect_ratio_label((width, height))})"


def available_resolutions(mode, display_index=None):
    """Detect supported display modes; windowed choices are limited to sizes that fit the desktop."""
    if display_index is None:
        display_index = current_display_index()

    try:
        desktop_sizes = pygame.display.get_desktop_sizes()
        desktop_size = desktop_sizes[display_index] if 0 <= display_index < len(desktop_sizes) else None
    except Exception:
        desktop_size = None

    try:
        modes = pygame.display.list_modes(0, pygame.FULLSCREEN, display_index)
    except Exception:
        modes = []

    if modes == -1:
        candidates = list(STANDARD_DISPLAY_RESOLUTIONS)
        if desktop_size:
            candidates.append(tuple(desktop_size))
            candidates = [
                size for size in candidates
                if size[0] <= desktop_size[0] and size[1] <= desktop_size[1]
            ]
    elif modes:
        candidates = [tuple(size) for size in modes]
        if desktop_size:
            candidates.append(tuple(desktop_size))
    elif desktop_size:
        candidates = [tuple(desktop_size)]
    else:
        candidates = [DEFAULT_WINDOW_RESOLUTION]

    clean = {
        (int(width), int(height))
        for width, height in candidates
        if int(width) > 0 and int(height) > 0
    }
    if mode == "視窗化" and desktop_size:
        max_width = max(640, int(desktop_size[0]) - 32)
        max_height = max(480, int(desktop_size[1]) - 80)
        fitting = {
            size for size in clean
            if size[0] <= max_width and size[1] <= max_height
        }
        if fitting:
            clean = fitting
        else:
            safe_width = max(320, int(desktop_size[0]) - 32)
            safe_height = max(240, int(desktop_size[1]) - 80)
            scale = min(1.0, safe_width / 1280.0, safe_height / 720.0)
            clean = {(max(320, int(1280 * scale)), max(240, int(720 * scale)))}
    if not clean:
        clean = {tuple(desktop_size)} if desktop_size else {DEFAULT_WINDOW_RESOLUTION}
    return sorted(clean, key=lambda size: (size[0] * size[1], size[0], size[1]), reverse=True)


def best_matching_resolution(options, preferred):
    if not options:
        return DEFAULT_WINDOW_RESOLUTION
    return min(
        options,
        key=lambda size: (
            abs(size[0] - preferred[0]) + abs(size[1] - preferred[1]),
            abs(size[0] * size[1] - preferred[0] * preferred[1]),
        ),
    )


def display_preview_dialog_rects(view_width, view_height):
    """Compact confirmation dialog and compact action buttons."""
    center_x, center_y = view_width // 2, view_height // 2
    panel = pygame.Rect(center_x - 190, center_y - 90, 380, 180)
    keep_button = pygame.Rect(center_x - 156, panel.bottom - 50, 140, 36)
    restore_button = pygame.Rect(center_x + 16, panel.bottom - 50, 140, 36)
    return panel, keep_button, restore_button


def draw_display_preview_dialog(
    target_screen, view_width, view_height, mode, resolution,
    seconds_left, font, small, mouse_pos
):
    """Draw a small 10-second keep-or-restore prompt over the display preview."""
    overlay = pygame.Surface((view_width, view_height), pygame.SRCALPHA)
    overlay.fill((0, 0, 0, 115))
    target_screen.blit(overlay, (0, 0))

    panel, keep_button, restore_button = display_preview_dialog_rects(view_width, view_height)
    pygame.draw.rect(target_screen, (25, 31, 44), panel, border_radius=12)
    pygame.draw.rect(target_screen, (105, 130, 165), panel, 1, border_radius=12)

    title = font.render("確認顯示設定", True, WHITE)
    target_screen.blit(title, title.get_rect(center=(panel.centerx, panel.y + 28)))
    detail = small.render(
        f"預覽：{mode}　{resolution_label(resolution)}", True, WHITE
    )
    target_screen.blit(detail, detail.get_rect(center=(panel.centerx, panel.y + 66)))
    countdown = small.render(f"{seconds_left} 秒後自動還原", True, MUTED)
    target_screen.blit(countdown, countdown.get_rect(center=(panel.centerx, panel.y + 94)))

    keep_hovered = keep_button.collidepoint(mouse_pos)
    restore_hovered = restore_button.collidepoint(mouse_pos)
    pygame.draw.rect(
        target_screen, (48, 125, 88) if keep_hovered else (39, 103, 73),
        keep_button, border_radius=7
    )
    pygame.draw.rect(
        target_screen, (80, 96, 119) if restore_hovered else (58, 72, 92),
        restore_button, border_radius=7
    )
    keep_text = small.render("保留變更", True, WHITE)
    restore_text = small.render("還原設定", True, WHITE)
    target_screen.blit(keep_text, keep_text.get_rect(center=keep_button.center))
    target_screen.blit(restore_text, restore_text.get_rect(center=restore_button.center))
    return keep_button, restore_button


def fps_settings_path():
    """Store this computer's local display, FPS, and key preferences."""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "UDP Arena", "client_settings.json")


def load_client_settings():
    defaults = {
        "display_mode": "視窗化",
        "resolution": list(DEFAULT_WINDOW_RESOLUTION),
        "fps_limit": FPS,
        "key_bindings": normalize_key_bindings(DEFAULT_KEY_BINDINGS),
    }
    try:
        with open(fps_settings_path(), "r", encoding="utf-8") as handle:
            saved = json.load(handle)
        if not isinstance(saved, dict):
            return defaults
        mode = saved.get("display_mode")
        if mode in DISPLAY_MODES:
            defaults["display_mode"] = mode
        size = saved.get("resolution")
        if isinstance(size, (list, tuple)) and len(size) == 2:
            try:
                width, height = int(size[0]), int(size[1])
                if width > 0 and height > 0:
                    defaults["resolution"] = [width, height]
            except (TypeError, ValueError):
                pass
        try:
            value = int(saved.get("fps_limit", FPS))
            defaults["fps_limit"] = 0 if value == 0 else max(15, min(1000, value))
        except (TypeError, ValueError):
            pass
        defaults["key_bindings"] = normalize_key_bindings(saved.get("key_bindings"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    return defaults


def save_client_settings(display_mode, resolution, fps_limit, key_bindings):
    try:
        path = fps_settings_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {
            "display_mode": str(display_mode),
            "resolution": [int(resolution[0]), int(resolution[1])],
            "fps_limit": int(fps_limit),
            "key_bindings": normalize_key_bindings(key_bindings),
        }
        temp_path = path + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(temp_path, path)
        return True
    except (OSError, TypeError, ValueError) as exc:
        print(f"無法保存遊戲設定：{exc}")
        return False


def load_fps_limit():
    return load_client_settings()["fps_limit"]


def save_fps_limit(value):
    current = load_client_settings()
    save_client_settings(
        current["display_mode"], current["resolution"], value,
        current["key_bindings"]
    )


def valid_custom_fps(value):
    """Return a valid custom render-FPS limit, or None when outside 15–1000."""
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if 15 <= number <= 1000 else None


def is_local_bullet(bullet, player_id):
    """Compare shooter IDs consistently, while treating missing owners as remote."""
    owner = bullet.get("owner")
    return owner is not None and player_id is not None and str(owner) == str(player_id)


def apply_display_settings(mode, resolution, display_index=0):
    """Apply a supported display mode on the selected monitor and sync the viewport."""
    global VIEW_WIDTH, VIEW_HEIGHT
    flags = 0 if mode == "視窗化" else pygame.FULLSCREEN
    surface = pygame.display.set_mode(
        resolution, flags, display=display_index, vsync=0
    )
    VIEW_WIDTH, VIEW_HEIGHT = surface.get_size()
    return surface


def send(sock, server, payload):
    try:
        sock.sendto(json.dumps(payload, separators=(",", ":")).encode("utf-8"), server)
    except OSError:
        pass


def is_loopback_host(host):
    """Loopback addresses (127/8, ::1, localhost) must never enter shared saved-server lists."""
    value = str(host or "").strip().lower().rstrip(".")
    if value in {"localhost", "ip6-localhost"}:
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def request_launcher_return():
    """Ask the still-running parent Launcher to show its server-selection window."""
    host = os.environ.get("UDP_ARENA_RETURN_HOST", "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int(os.environ.get("UDP_ARENA_RETURN_PORT", "0"))
    except ValueError:
        port = 0
    token = os.environ.get("UDP_ARENA_RETURN_TOKEN", "")
    if not (1 <= port <= 65535 and token):
        return False
    packet = json.dumps({"action": "return_to_server_menu", "token": token}).encode("utf-8")
    try:
        with socket.create_connection((host, port), timeout=1.0) as connection:
            connection.sendall(packet)
        return True
    except OSError as exc:
        print(f"無法返回 UDP Arena 伺服器選單：{exc}")
        return False


def save_successful_server(record_json, host, port, server_name=""):
    """Persist the advertised server address, not a temporary loopback connection alias."""
    try:
        record = json.loads(record_json) if record_json else {}
        if not isinstance(record, dict):
            record = {}
    except (json.JSONDecodeError, TypeError):
        record = {}
    forget_password = bool(record.pop("forget_password", False))
    # A locally created server is joined through its Tailscale/LAN IP; the address
    # stored in pending metadata is the one friends can actually use. The runtime
    # connection address remains a fallback only for manual joins.
    saved_host = str(record.get("host") or host).strip()
    if is_loopback_host(saved_host):
        saved_host = str(host).strip()
    if is_loopback_host(saved_host):
        return
    record.update({
        "host": saved_host,
        "port": int(port),
        "name": str(record.get("name") or server_name or host)[:32],
        "last_joined": int(time.time()),
    })
    app_root = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "UDP Arena")
    os.makedirs(app_root, exist_ok=True)
    path = os.path.join(app_root, "servers.json")
    try:
        current = json.loads(open(path, "r", encoding="utf-8").read()) if os.path.isfile(path) else []
        if not isinstance(current, list):
            current = []
    except (OSError, json.JSONDecodeError):
        current = []
    key = (record["host"].lower(), record["port"])
    replaced = False
    for index, existing in enumerate(current):
        if isinstance(existing, dict) and (str(existing.get("host", "")).lower(), int(existing.get("port", 5000))) == key:
            # Keep an existing remembered password unless the user explicitly chose not to remember it.
            if not forget_password and not record.get("password_dpapi") and existing.get("password_dpapi"):
                record["password_dpapi"] = existing["password_dpapi"]
            current[index] = record
            replaced = True
            break
    if not replaced:
        current.insert(0, record)
    current = current[:50]
    try:
        with open(path, "w", encoding="utf-8") as stream:
            json.dump(current, stream, ensure_ascii=False, indent=2)
    except OSError as exc:
        print(f"無法保存伺服器清單：{exc}")


def world_to_screen(x, y, world_width=None, world_height=None):
    """Map the complete 16:9 arena onto the complete 16:9 viewport."""
    ww = world_width or WORLD_WIDTH
    wh = world_height or WORLD_HEIGHT
    return (int(round(x * VIEW_WIDTH / ww)),
            int(round(y * VIEW_HEIGHT / wh)))


def bundled_asset_path(relative_path):
    """Resolve an asset from source mode or a PyInstaller one-directory build."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, relative_path)


def load_powerup_icons(size=56):
    """Split one transparent 3x2 atlas into six distinct 3D-style powerup sprites."""
    try:
        atlas = pygame.image.load(bundled_asset_path(POWERUP_ICON_ATLAS_FILE)).convert_alpha()
    except (pygame.error, OSError) as exc:
        print(f"道具圖集載入失敗：{exc}")
        return {}

    cell_w = atlas.get_width() // 3
    cell_h = atlas.get_height() // 2
    if cell_w <= 0 or cell_h <= 0 or atlas.get_width() % 3 or atlas.get_height() % 2:
        print("道具圖集尺寸錯誤：必須是 3 欄 × 2 列。")
        return {}

    icons = {}
    for kind, (column, row) in POWERUP_ICON_CELLS.items():
        cell = atlas.subsurface(pygame.Rect(column * cell_w, row * cell_h, cell_w, cell_h)).copy()
        icons[kind] = pygame.transform.smoothscale(cell, (size, size))
    return icons


def draw_powerup_buff_status(screen, rect, color, label, icon, progress, label_font, ui_scale):
    """Draw only the buff name and a slim, translucent duration bar."""
    x, y, width, height = rect

    # No card panel: a small icon, name and slim bar keep the arena visible.
    title_surface = label_font.render(label, True, (244, 247, 252))
    title_shadow = label_font.render(label, True, (10, 13, 20))
    icon_size = max(18, int(round(22 * ui_scale)))
    icon_x = x + int(round(2 * ui_scale))
    icon_y = y + (height - icon_size) // 2
    if icon is not None:
        icon_display = pygame.transform.smoothscale(icon, (icon_size, icon_size))
        screen.blit(icon_display, (icon_x, icon_y))
    content_x = icon_x + icon_size + int(round(5 * ui_scale))
    title_rect = title_surface.get_rect(midleft=(content_x, y + int(round(9 * ui_scale))))
    screen.blit(title_shadow, title_rect.move(1, 1))
    screen.blit(title_surface, title_rect)

    track_w = max(30, width - (content_x - x) - int(round(5 * ui_scale)))
    track_h = max(4, int(round(5 * ui_scale)))
    track_rect = pygame.Rect(0, 0, track_w, track_h)
    track_rect.center = (content_x + track_w // 2, y + height - int(round(6 * ui_scale)))

    track_layer = pygame.Surface(track_rect.size, pygame.SRCALPHA)
    pygame.draw.rect(track_layer, (12, 18, 28, 125), track_layer.get_rect(),
                     border_radius=track_h // 2 + 1)
    pygame.draw.rect(track_layer, (225, 234, 246, 55), track_layer.get_rect(), 1,
                     border_radius=track_h // 2 + 1)
    screen.blit(track_layer, track_rect)

    ratio = max(0.0, min(1.0, float(progress)))
    fill_w = max(0, int(round((track_w - 2) * ratio)))
    if fill_w:
        fill_rect = pygame.Rect(track_rect.x + 1, track_rect.y + 1,
                                fill_w, max(2, track_h - 2))
        fill_color = tuple(min(255, int(channel * 0.82 + 255 * 0.18)) for channel in color)
        pygame.draw.rect(screen, fill_color, fill_rect,
                         border_radius=max(1, track_h // 2))


def main():
    global VIEW_WIDTH, VIEW_HEIGHT
    parser = argparse.ArgumentParser(description="UDP Arena Battle client")
    parser.add_argument("server_ip")
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--name", default="")
    args = parser.parse_args()

    server = (args.server_ip, args.port)
    join_password = os.environ.pop("UDP_ARENA_JOIN_PASSWORD", "")
    pending_server_record = os.environ.pop("UDP_ARENA_PENDING_SERVER", "")

    pygame.init()
    saved_config = load_client_settings()
    display_mode = saved_config["display_mode"]
    display_index = 0
    display_resolutions = {
        mode: available_resolutions(mode, display_index) for mode in DISPLAY_MODES
    }
    saved_resolution = tuple(saved_config["resolution"])
    selected_resolution = (
        saved_resolution
        if saved_resolution in display_resolutions[display_mode]
        else best_matching_resolution(display_resolutions[display_mode], saved_resolution)
    )
    resolution_index = display_resolutions[display_mode].index(selected_resolution)
    screen = apply_display_settings(display_mode, selected_resolution, display_index)
    # Ruined industrial arena background (decorative only; no collision).
    background_path = bundled_asset_path("ruins_background.png")
    try:
        background_source = pygame.image.load(background_path).convert()
        background_surface = pygame.transform.smoothscale(
            background_source, (WORLD_WIDTH, WORLD_HEIGHT)
        )
    except (pygame.error, OSError) as exc:
        print(f"背景圖片載入失敗，改用純色背景：{exc}")
        background_source = None
        background_surface = None
    pygame.display.set_caption("UDP Arena Battle - 輸入玩家名稱")
    _window_handle = pygame.display.get_wm_info().get("window")
    window_handle = _window_handle
    display_index = current_display_index()
    display_resolutions = {
        mode: available_resolutions(mode, display_index) for mode in DISPLAY_MODES
    }
    if selected_resolution not in display_resolutions[display_mode]:
        selected_resolution = best_matching_resolution(
            display_resolutions[display_mode], DEFAULT_WINDOW_RESOLUTION
        )
        resolution_index = display_resolutions[display_mode].index(selected_resolution)
        screen = apply_display_settings(display_mode, selected_resolution, display_index)
        _window_handle = pygame.display.get_wm_info().get("window")
        window_handle = _window_handle
    clock = pygame.time.Clock()
    fps_limit = saved_config["fps_limit"]
    key_bindings = normalize_key_bindings(saved_config["key_bindings"])
    fps_sample_started = time.perf_counter()
    fps_sample_frames = 0
    fps_display_value = 0
    fps_custom_buffer = ""
    fps_custom_caret_index = 0
    fps_custom_editing = False
    fps_custom_error = ""
    server_build = ""
    server_version_warning = ""
    powerup_icons = load_powerup_icons()
    # Local monotonic expiries let the HUD progress bars drain smoothly between
    # the server's 30 Hz state packets, without showing numeric countdowns.
    buff_local_expiries = {}
    # Preserve pickup order so each newly collected buff joins the existing row.
    buff_order = []
    # Load a Chinese font directly from Windows Fonts.
    # Avoid pygame.font.match_font here because some Pygame/Windows
    # combinations can fail while enumerating installed fonts.
    font_candidates = [
        r"C:\Windows\Fonts\msjh.ttc",   # Microsoft JhengHei
        r"C:\Windows\Fonts\msjh.ttf",
        r"C:\Windows\Fonts\msyhl.ttc",  # Microsoft YaHei
        r"C:\Windows\Fonts\mingliu.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
    ]
    chinese_font = next((p for p in font_candidates if os.path.isfile(p)), None)
    if chinese_font:
        font = pygame.font.Font(chinese_font, 22)
        small = pygame.font.Font(chinese_font, 16)
        big = pygame.font.Font(chinese_font, 34)
        name_font = pygame.font.Font(chinese_font, 32)
    else:
        # Keep the game launchable if no known Chinese font file is present.
        font = pygame.font.Font(None, 22)
        small = pygame.font.Font(None, 16)
        big = pygame.font.Font(None, 34)
        name_font = pygame.font.Font(None, 32)
        print("警告：找不到 Windows 中文字型，中文可能無法正常顯示。")

    display_preview_pending = False
    display_preview_original = None
    display_preview_deadline = 0.0

    def sync_display_window_handles():
        nonlocal _window_handle, window_handle
        try:
            handle = pygame.display.get_wm_info().get("window")
        except pygame.error:
            handle = None
        _window_handle = handle
        window_handle = handle

    def begin_display_mode_preview(target_mode, target_resolution=None):
        nonlocal display_mode, selected_resolution, resolution_index
        nonlocal screen, display_preview_pending, display_preview_original
        nonlocal display_preview_deadline
        if display_preview_pending or target_mode == display_mode:
            return False
        if target_mode not in DISPLAY_MODES:
            return False

        previous_state = (display_mode, selected_resolution, display_index)
        options = display_resolutions[target_mode]
        if target_resolution is None:
            target_resolution = selected_resolution
        if target_resolution not in options:
            target_resolution = best_matching_resolution(options, target_resolution)
        try:
            new_screen = apply_display_settings(
                target_mode, target_resolution, display_index
            )
        except (pygame.error, OSError, TypeError, ValueError) as exc:
            print(f"顯示模式切換失敗，保留原設定：{exc}")
            try:
                screen = apply_display_settings(
                    previous_state[0], previous_state[1], previous_state[2]
                )
                sync_display_window_handles()
            except Exception as restore_exc:
                print(f"恢復原顯示模式也失敗：{restore_exc}")
            return False

        display_mode = target_mode
        selected_resolution = target_resolution
        resolution_index = options.index(target_resolution)
        screen = new_screen
        display_preview_original = previous_state
        display_preview_deadline = time.monotonic() + DISPLAY_PREVIEW_SECONDS
        display_preview_pending = True
        sync_display_window_handles()
        return True

    def keep_display_mode_preview():
        nonlocal display_preview_pending, display_preview_original
        display_preview_pending = False
        display_preview_original = None
        save_client_settings(display_mode, selected_resolution, fps_limit, key_bindings)
        finish_pending_settings_exit()

    def restore_display_mode_preview():
        nonlocal display_mode, selected_resolution, resolution_index, display_index
        nonlocal display_resolutions, screen, display_preview_pending, display_preview_original
        if not display_preview_pending or display_preview_original is None:
            return

        previous_mode, previous_resolution, previous_display = display_preview_original
        try:
            screen = apply_display_settings(
                previous_mode, previous_resolution, previous_display
            )
            display_mode = previous_mode
            selected_resolution = previous_resolution
            display_index = previous_display
        except Exception as exc:
            print(f"無法恢復原顯示模式，改用安全視窗模式：{exc}")
            display_index = current_display_index()
            display_resolutions = {
                mode: available_resolutions(mode, display_index) for mode in DISPLAY_MODES
            }
            display_mode = "視窗化"
            selected_resolution = best_matching_resolution(
                display_resolutions[display_mode], DEFAULT_WINDOW_RESOLUTION
            )
            screen = apply_display_settings(
                display_mode, selected_resolution, display_index
            )

        resolution_options = display_resolutions[display_mode]
        if selected_resolution not in resolution_options:
            selected_resolution = best_matching_resolution(
                resolution_options, DEFAULT_WINDOW_RESOLUTION
            )
        resolution_index = resolution_options.index(selected_resolution)
        display_preview_pending = False
        display_preview_original = None
        sync_display_window_handles()
        # The user already saved FPS and key preferences; only display settings roll back.
        save_client_settings(display_mode, selected_resolution, fps_limit, key_bindings)
        finish_pending_settings_exit()

    def update_display_preview_timeout():
        if display_preview_pending and time.monotonic() >= display_preview_deadline:
            restore_display_mode_preview()

    def apply_resolution_immediately(target_resolution):
        nonlocal selected_resolution, resolution_index, screen
        if display_preview_pending:
            return False
        try:
            new_screen = apply_display_settings(
                display_mode, target_resolution, display_index
            )
        except (pygame.error, OSError, TypeError, ValueError) as exc:
            print(f"解析度切換失敗，保留原設定：{exc}")
            return False
        selected_resolution = target_resolution
        options = display_resolutions[display_mode]
        resolution_index = options.index(target_resolution)
        screen = new_screen
        sync_display_window_handles()
        return True

    settings_open = False
    key_controls_open = False
    key_capture_target = None
    key_capture_ignore_mouse_up = False
    unsaved_prompt_open = False
    pending_settings_exit_action = None
    settings_error = ""
    game_dropdown_open = None
    pending_display_mode = display_mode
    pending_resolution = selected_resolution
    pending_fps_limit = fps_limit
    pending_key_bindings = normalize_key_bindings(key_bindings)
    resolution_scroll_index = 0
    key_save_conflicts = set()

    def settings_have_unsaved_changes():
        if not settings_open:
            return False
        candidate_fps = pending_fps_limit
        if fps_custom_editing:
            parsed_fps = valid_custom_fps(fps_custom_buffer)
            if parsed_fps is None:
                if fps_custom_buffer.strip():
                    return True
            else:
                candidate_fps = parsed_fps
        return (
            pending_display_mode != display_mode
            or tuple(pending_resolution) != tuple(selected_resolution)
            or int(candidate_fps) != int(fps_limit)
            or normalize_key_bindings(pending_key_bindings)
               != normalize_key_bindings(key_bindings)
        )

    def perform_settings_exit(action):
        nonlocal running, return_to_launcher_requested
        if action == "change_server":
            send(net, server, {"type": "leave", "id": my_id})
            return_to_launcher_requested = True
            running = False
        elif action == "quit":
            send(net, server, {"type": "leave", "id": my_id})
            running = False

    def finish_pending_settings_exit():
        nonlocal pending_settings_exit_action
        action = pending_settings_exit_action
        pending_settings_exit_action = None
        if action is not None:
            perform_settings_exit(action)

    def request_settings_exit(action):
        nonlocal unsaved_prompt_open, pending_settings_exit_action, game_dropdown_open
        nonlocal key_capture_target, key_capture_ignore_mouse_up
        if settings_open and settings_have_unsaved_changes():
            pending_settings_exit_action = action
            unsaved_prompt_open = True
            key_capture_target = None
            key_capture_ignore_mouse_up = False
            game_dropdown_open = None
            return
        cancel_settings_edit()
        perform_settings_exit(action)

    def discard_settings_and_exit():
        nonlocal unsaved_prompt_open, pending_settings_exit_action
        action = pending_settings_exit_action
        unsaved_prompt_open = False
        pending_settings_exit_action = None
        cancel_settings_edit()
        if action is not None:
            perform_settings_exit(action)

    def save_settings_and_exit():
        nonlocal unsaved_prompt_open, pending_settings_exit_action
        action = pending_settings_exit_action
        unsaved_prompt_open = False
        if not save_settings_edit():
            pending_settings_exit_action = None
            return
        if display_preview_pending:
            # Complete the exit only after the 10-second display preview is kept or reverted.
            pending_settings_exit_action = action
        else:
            pending_settings_exit_action = None
            if action is not None:
                perform_settings_exit(action)

    def begin_settings_edit():
        nonlocal settings_open, key_controls_open, key_capture_target, settings_error
        nonlocal pending_display_mode, pending_resolution, pending_fps_limit
        nonlocal pending_key_bindings, resolution_scroll_index, game_dropdown_open
        pending_display_mode = display_mode
        pending_resolution = selected_resolution
        pending_fps_limit = fps_limit
        pending_key_bindings = normalize_key_bindings(key_bindings)
        key_controls_open = False
        key_capture_target = None
        settings_error = ""
        selected_index = display_resolutions[pending_display_mode].index(pending_resolution)
        resolution_scroll_index = max(
            0, min(selected_index, max(0, len(display_resolutions[pending_display_mode]) - 5))
        )
        game_dropdown_open = None
        settings_open = True

    def cancel_settings_edit():
        nonlocal settings_open, key_controls_open, key_capture_target
        nonlocal settings_error, game_dropdown_open, fps_custom_editing
        key_controls_open = False
        key_capture_target = None
        fps_custom_editing = False
        settings_error = ""
        game_dropdown_open = None
        settings_open = False
        pygame.key.stop_text_input()

    def save_settings_edit():
        nonlocal display_mode, selected_resolution, resolution_index, fps_limit
        nonlocal key_bindings, settings_open, key_controls_open, key_capture_target
        nonlocal settings_error, game_dropdown_open, display_preview_pending
        nonlocal fps_custom_editing, pending_fps_limit
        conflicts = keybinding_conflicts(pending_key_bindings)
        if conflicts:
            settings_error = "按鍵有衝突，請修正紅色欄位後再儲存。"
            return False
        if fps_custom_editing:
            chosen_fps = valid_custom_fps(fps_custom_buffer)
            if chosen_fps is None:
                fps_custom_error = "請輸入 15–1000 FPS"
                settings_error = fps_custom_error
                return False
            pending_fps_limit = chosen_fps
            fps_custom_editing = False
            pygame.key.stop_text_input()

        mode_changed = pending_display_mode != display_mode
        resolution_changed = tuple(pending_resolution) != tuple(selected_resolution)
        if mode_changed:
            if not begin_display_mode_preview(pending_display_mode, pending_resolution):
                settings_error = "顯示模式切換失敗，原設定未變更。"
                return False
        elif resolution_changed:
            if not apply_resolution_immediately(pending_resolution):
                settings_error = "解析度套用失敗，原設定未變更。"
                return False

        fps_limit = int(pending_fps_limit)
        key_bindings = normalize_key_bindings(pending_key_bindings)
        # Do not persist the previewed display mode until the user accepts it.
        persist_mode = display_mode
        persist_resolution = selected_resolution
        if display_preview_pending and display_preview_original is not None:
            persist_mode = display_preview_original[0]
            persist_resolution = display_preview_original[1]
        saved = save_client_settings(
            persist_mode, persist_resolution, fps_limit, key_bindings
        )
        settings_open = False
        key_controls_open = False
        key_capture_target = None
        settings_error = "" if saved else "設定已套用，但無法寫入設定檔。"
        game_dropdown_open = None
        pygame.key.stop_text_input()
        return True

    def refresh_display_resolutions(new_display_index=None):
        nonlocal display_index, display_resolutions, selected_resolution
        nonlocal resolution_index, screen, pending_resolution, resolution_scroll_index
        if display_preview_pending:
            restore_display_mode_preview()
        try:
            target_index = (
                current_display_index()
                if new_display_index is None
                else max(0, int(new_display_index))
            )
        except (TypeError, ValueError):
            target_index = current_display_index()
        if target_index == display_index:
            return
        display_index = target_index
        display_resolutions = {
            mode: available_resolutions(mode, display_index) for mode in DISPLAY_MODES
        }
        options = display_resolutions[display_mode]
        if selected_resolution not in options:
            selected_resolution = best_matching_resolution(
                options, selected_resolution
            )
            resolution_index = options.index(selected_resolution)
            try:
                screen = apply_display_settings(
                    display_mode, selected_resolution, display_index
                )
                sync_display_window_handles()
            except (pygame.error, OSError, TypeError, ValueError) as exc:
                print(f"切換螢幕後無法套用解析度：{exc}")
        if settings_open:
            staged_options = display_resolutions[pending_display_mode]
            if pending_resolution not in staged_options:
                pending_resolution = best_matching_resolution(
                    staged_options, pending_resolution
                )
            staged_index = staged_options.index(pending_resolution)
            resolution_scroll_index = max(
                0, min(staged_index, max(0, len(staged_options) - 5))
            )

    # Name-entry screen with caret and Windows IME composition support.
    name_input = args.name[:16]
    caret_index = len(name_input)
    ime_composition = ""
    ime_cursor_start = 0
    ime_cursor_length = 0
    input_active = True
    start_button = pygame.Rect(VIEW_WIDTH // 2 - 90, 405, 180, 52)
    input_box = pygame.Rect(VIEW_WIDTH // 2 - 180, 315, 360, 54)
    entering_name = False  # Names are now edited inside the room after joining.
    button_pressed = False
    name_settings_open = False
    name_settings_panel = pygame.Rect(VIEW_WIDTH // 2 - 230, VIEW_HEIGHT // 2 - 205, 460, 410)
    name_mode_button = pygame.Rect(VIEW_WIDTH // 2 - 190, VIEW_HEIGHT // 2 - 105, 380, 46)
    name_resolution_button = pygame.Rect(VIEW_WIDTH // 2 - 190, VIEW_HEIGHT // 2 - 35, 380, 46)
    name_resume_button = pygame.Rect(VIEW_WIDTH // 2 - 240, VIEW_HEIGHT // 2 + 173, 220, 54)
    name_change_server_button = pygame.Rect(VIEW_WIDTH // 2 - 190, VIEW_HEIGHT // 2 + 79, 380, 52)
    name_quit_button = pygame.Rect(VIEW_WIDTH // 2 + 20, VIEW_HEIGHT // 2 + 173, 220, 54)
    name_dropdown_open = None
    pygame.key.start_text_input()
    pygame.key.set_text_input_rect(
        pygame.Rect(input_box.x + 12, input_box.y + 8, input_box.width - 24, input_box.height - 16)
    )

    while entering_name:
        clock.tick(120)
        update_display_preview_timeout()
        # Rebuild all name-screen and settings rectangles from the current
        # viewport. This is essential after switching to borderless/fullscreen.
        input_box = pygame.Rect(VIEW_WIDTH // 2 - 180, VIEW_HEIGHT // 2 - 45, 360, 54)
        start_button = pygame.Rect(VIEW_WIDTH // 2 - 90, VIEW_HEIGHT // 2 + 45, 180, 52)
        name_settings_panel = pygame.Rect(VIEW_WIDTH // 2 - 340, VIEW_HEIGHT // 2 - 235, 680, 470)
        name_mode_button = pygame.Rect(VIEW_WIDTH // 2 + 45, VIEW_HEIGHT // 2 - 124, 245, 48)
        name_resolution_button = pygame.Rect(VIEW_WIDTH // 2 + 45, VIEW_HEIGHT // 2 - 44, 245, 48)
        name_change_server_button = pygame.Rect(VIEW_WIDTH // 2 - 190, VIEW_HEIGHT // 2 + 79, 380, 52)
        name_resume_button = pygame.Rect(VIEW_WIDTH // 2 - 240, VIEW_HEIGHT // 2 + 173, 220, 54)
        name_quit_button = pygame.Rect(VIEW_WIDTH // 2 + 20, VIEW_HEIGHT // 2 + 173, 220, 54)
        name_mode_options = [pygame.Rect(name_mode_button.x, name_mode_button.bottom + 3 + i * 38, name_mode_button.width, 36) for i in range(len(DISPLAY_MODES))]
        name_resolution_options = [pygame.Rect(name_resolution_button.x, name_resolution_button.bottom + 3 + i * 34, name_resolution_button.width, 32) for i in range(len(display_resolutions[display_mode]))]
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                pygame.key.stop_text_input()
                pygame.quit()
                return
            elif getattr(pygame, "WINDOWDISPLAYCHANGED", None) is not None and event.type == pygame.WINDOWDISPLAYCHANGED:
                refresh_display_resolutions(getattr(event, "display_index", None))
            elif event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
                if name_settings_open:
                    input_active = False
                    button_pressed = False
                else:
                    input_active = input_box.collidepoint(event.pos)
                    button_pressed = start_button.collidepoint(event.pos)
                if input_active:
                    pygame.key.start_text_input()
                    pygame.key.set_text_input_rect(
                        pygame.Rect(input_box.x + 12, input_box.y + 8, input_box.width - 24, input_box.height - 16)
                    )
                else:
                    ime_composition = ""
            elif event.type == pygame.MOUSEBUTTONUP and event.button == 1:
                if display_preview_pending:
                    _, keep_button, restore_button = display_preview_dialog_rects(
                        VIEW_WIDTH, VIEW_HEIGHT
                    )
                    if keep_button.collidepoint(event.pos):
                        keep_display_mode_preview()
                    elif restore_button.collidepoint(event.pos):
                        restore_display_mode_preview()
                elif name_settings_open:
                    if name_dropdown_open == "mode" and any(r.collidepoint(event.pos) for r in name_mode_options):
                        chosen = next(i for i, r in enumerate(name_mode_options) if r.collidepoint(event.pos))
                        target_mode = DISPLAY_MODES[chosen]
                        name_dropdown_open = None
                        begin_display_mode_preview(target_mode)
                    elif name_dropdown_open == "resolution" and any(r.collidepoint(event.pos) for r in name_resolution_options):
                        chosen = next(i for i, r in enumerate(name_resolution_options) if r.collidepoint(event.pos))
                        allowed = display_resolutions[display_mode]
                        apply_resolution_immediately(allowed[chosen])
                        name_dropdown_open = None
                    elif name_mode_button.collidepoint(event.pos):
                        name_dropdown_open = None if name_dropdown_open == "mode" else "mode"
                    elif name_resolution_button.collidepoint(event.pos):
                        name_dropdown_open = None if name_dropdown_open == "resolution" else "resolution"
                    elif name_resume_button.collidepoint(event.pos):
                        name_settings_open = False
                        name_dropdown_open = None
                        input_active = False
                    elif name_change_server_button.collidepoint(event.pos):
                        pygame.key.stop_text_input()
                        if not request_launcher_return():
                            print("無法通知目前的 Launcher 返回伺服器選單。")
                        pygame.quit()
                        return
                    elif name_quit_button.collidepoint(event.pos):
                        pygame.key.stop_text_input()
                        pygame.quit()
                        return
                    else:
                        name_dropdown_open = None
                elif button_pressed and start_button.collidepoint(event.pos):
                    # Commit unconfirmed Chinese IME text before entering the game.
                    commit_windows_ime(_window_handle)
                    pygame.event.pump()
                    for pending_event in pygame.event.get([pygame.TEXTINPUT]):
                        if len(name_input) + len(pending_event.text) <= 16:
                            name_input = (
                                name_input[:caret_index]
                                + pending_event.text
                                + name_input[caret_index:]
                            )
                            caret_index += len(pending_event.text)
                    ime_composition = ""
                    entering_name = False
                button_pressed = False
            elif event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
                if display_preview_pending:
                    restore_display_mode_preview()
                    continue
                name_settings_open = not name_settings_open
                name_dropdown_open = None
                button_pressed = False
                ime_composition = ""
                if name_settings_open:
                    input_active = False
                    pygame.key.stop_text_input()
                else:
                    input_active = input_box.collidepoint(pygame.mouse.get_pos())
                    if input_active:
                        pygame.key.start_text_input()
                        pygame.key.set_text_input_rect(
                            pygame.Rect(input_box.x + 12, input_box.y + 8, input_box.width - 24, input_box.height - 16)
                        )
            elif event.type == pygame.KEYDOWN and input_active and not name_settings_open:
                if event.key == pygame.K_RETURN:
                    commit_windows_ime(_window_handle)
                    pygame.event.pump()
                    for pending_event in pygame.event.get([pygame.TEXTINPUT]):
                        if len(name_input) + len(pending_event.text) <= 16:
                            name_input = (
                                name_input[:caret_index]
                                + pending_event.text
                                + name_input[caret_index:]
                            )
                            caret_index += len(pending_event.text)
                    ime_composition = ""
                    entering_name = False
                elif event.key == pygame.K_LEFT and not ime_composition:
                    caret_index = max(0, caret_index - 1)
                elif event.key == pygame.K_RIGHT and not ime_composition:
                    caret_index = min(len(name_input), caret_index + 1)
                elif event.key == pygame.K_HOME and not ime_composition:
                    caret_index = 0
                elif event.key == pygame.K_END and not ime_composition:
                    caret_index = len(name_input)
                elif event.key == pygame.K_BACKSPACE and not ime_composition:
                    if caret_index > 0:
                        name_input = name_input[:caret_index - 1] + name_input[caret_index:]
                        caret_index -= 1
                elif event.key == pygame.K_DELETE and not ime_composition:
                    if caret_index < len(name_input):
                        name_input = name_input[:caret_index] + name_input[caret_index + 1:]
            elif event.type == pygame.TEXTEDITING and input_active and not name_settings_open:
                ime_composition = event.text
                # SDL reports the active selection/cursor range inside the
                # IME composition string. Track it so the visible caret and
                # native candidate window follow the IME arrow-key movement.
                ime_cursor_start = max(0, min(len(ime_composition), getattr(event, "start", 0)))
                ime_cursor_length = max(
                    0,
                    min(len(ime_composition) - ime_cursor_start, getattr(event, "length", 0))
                )
            elif event.type == pygame.TEXTINPUT and input_active and not name_settings_open:
                if len(name_input) + len(event.text) <= 16:
                    name_input = (
                        name_input[:caret_index] + event.text + name_input[caret_index:]
                    )
                    caret_index += len(event.text)
                ime_composition = ""
                ime_cursor_start = 0
                ime_cursor_length = 0

        screen.fill(BG)
        title = big.render("UDP ARENA BATTLE", True, WHITE)
        screen.blit(title, title.get_rect(center=(VIEW_WIDTH // 2, VIEW_HEIGHT // 2 - 155)))
        subtitle = font.render("請輸入你的玩家名稱", True, MUTED)
        screen.blit(subtitle, subtitle.get_rect(center=(VIEW_WIDTH // 2, VIEW_HEIGHT // 2 - 95)))

        pygame.draw.rect(screen, (13, 16, 24), input_box, border_radius=9)
        pygame.draw.rect(
            screen, GREEN if input_active else (75, 85, 105),
            input_box, 2, border_radius=9
        )

        text_x = input_box.x + 16
        text_y = input_box.y + 10
        committed_surface = name_font.render(name_input, True, WHITE)
        screen.blit(committed_surface, (text_x, text_y))
        prefix_surface = name_font.render(name_input[:caret_index], True, WHITE)
        suffix_surface = name_font.render(name_input[caret_index:], True, WHITE)
        caret_base_x = text_x + prefix_surface.get_width()
        composition_surface = name_font.render(ime_composition, True, YELLOW)
        composition_x = caret_base_x
        screen.blit(composition_surface, (composition_x, text_y))

        # Visually mark the IME's current selection/caret inside the yellow
        # composing text, rather than always placing the caret at its end.
        comp_prefix = ime_composition[:ime_cursor_start]
        comp_selected = ime_composition[
            ime_cursor_start:ime_cursor_start + ime_cursor_length
        ]
        comp_prefix_width = name_font.size(comp_prefix)[0]
        comp_selected_width = name_font.size(comp_selected)[0]

        # Prefer the native Windows IME cursor position. SDL's TEXTEDITING.start
        # can remain stale because the IME consumes arrow keys before Pygame sees them.
        win_ime_cursor = (
            windows_ime_cursor_position(_window_handle)
            if input_active and ime_composition else None
        )
        if win_ime_cursor is not None:
            win_ime_cursor = max(0, min(len(ime_composition), win_ime_cursor))
            ime_caret_x = composition_x + name_font.size(
                ime_composition[:win_ime_cursor]
            )[0]
        else:
            ime_caret_x = composition_x + comp_prefix_width

        blink_on = (pygame.time.get_ticks() // 450) % 2 == 0

        # Draw a blinking vertical insertion bar at the active text position.
        # During IME composition, follow the cursor reported by SDL.
        caret_x = ime_caret_x if ime_composition else caret_base_x
        if input_active and blink_on:
            pygame.draw.line(
                screen, WHITE,
                (caret_x, text_y + 2),
                (caret_x, text_y + name_font.get_height() - 2), 2
            )

        # Keep the native Windows IME candidate window anchored to the
        # current insertion point. The visible indicator is an underline.
        if input_active:
            pygame.key.set_text_input_rect(
                pygame.Rect(
                    max(input_box.x + 8, min(caret_x, input_box.right - 8)),
                    text_y,
                    2,
                    name_font.get_height()
                )
            )

        mouse_over = start_button.collidepoint(pygame.mouse.get_pos())
        button_color = (55, 155, 105) if mouse_over else (40, 120, 85)
        button_rect = start_button.copy()
        if button_pressed:
            button_rect.inflate_ip(-8, -6)
            button_color = (30, 100, 72)
        elif mouse_over:
            button_rect.inflate_ip(4, 3)
        pygame.draw.rect(screen, button_color, button_rect, border_radius=10)
        button_text = font.render("開始遊戲", True, WHITE)
        screen.blit(button_text, button_text.get_rect(center=button_rect.center))

        if name_settings_open:
            # Use the same ESC settings menu as the in-game screen.
            dim = pygame.Surface((VIEW_WIDTH, VIEW_HEIGHT), pygame.SRCALPHA)
            dim.fill((0, 0, 0, 165))
            screen.blit(dim, (0, 0))
            pygame.draw.rect(screen, (25, 31, 44), name_settings_panel, border_radius=16)
            pygame.draw.rect(screen, (85, 105, 135), name_settings_panel, 2, border_radius=16)
            menu_title = big.render("設定", True, WHITE)
            screen.blit(menu_title, menu_title.get_rect(center=(VIEW_WIDTH // 2, name_settings_panel.y + 55)))

            mouse_pos = pygame.mouse.get_pos()
            # Left-side captions are plain text; only the current values are boxed.
            mode_caption = font.render("顯示模式", True, WHITE)
            resolution_caption = font.render("解析度", True, WHITE)
            screen.blit(mode_caption, mode_caption.get_rect(midleft=(name_settings_panel.x + 65, name_mode_button.centery)))
            screen.blit(resolution_caption, resolution_caption.get_rect(midleft=(name_settings_panel.x + 65, name_resolution_button.centery)))
            mode_value = display_mode
            resolution_value = resolution_label(selected_resolution)
            for rect, label in ((name_mode_button, mode_value), (name_resolution_button, resolution_value)):
                hovered = rect.collidepoint(mouse_pos)
                pygame.draw.rect(screen, (65, 85, 115) if hovered else (43, 53, 72), rect, border_radius=8)
                pygame.draw.rect(screen, (125, 145, 175), rect, 1, border_radius=8)
                txt = font.render(label, True, WHITE)
                screen.blit(txt, txt.get_rect(center=rect.center))
            resume_color = (65, 125, 185) if name_resume_button.collidepoint(mouse_pos) else (48, 95, 145)
            change_color = (75, 115, 155) if name_change_server_button.collidepoint(mouse_pos) else (53, 83, 116)
            quit_color = (175, 65, 75) if name_quit_button.collidepoint(mouse_pos) else (135, 50, 60)
            pygame.draw.rect(screen, resume_color, name_resume_button, border_radius=10)
            pygame.draw.rect(screen, change_color, name_change_server_button, border_radius=10)
            pygame.draw.rect(screen, quit_color, name_quit_button, border_radius=10)
            resume_text = small.render("繼續遊戲", True, WHITE)
            change_text = small.render("更改伺服器", True, WHITE)
            quit_text = small.render("離開遊戲", True, WHITE)
            screen.blit(resume_text, resume_text.get_rect(center=name_resume_button.center))
            screen.blit(change_text, change_text.get_rect(center=name_change_server_button.center))
            screen.blit(quit_text, quit_text.get_rect(center=name_quit_button.center))
            # Draw expanded dropdown choices last so they stay above other controls.
            if name_dropdown_open == "mode":
                for i, rect in enumerate(name_mode_options):
                    option_color = (245, 205, 75) if rect.collidepoint(mouse_pos) else (67, 82, 106)
                    pygame.draw.rect(screen, option_color, rect, border_radius=6)
                    txt = small.render(DISPLAY_MODES[i], True, (25, 29, 38) if rect.collidepoint(mouse_pos) else WHITE)
                    screen.blit(txt, txt.get_rect(center=rect.center))
            elif name_dropdown_open == "resolution":
                for i, rect in enumerate(name_resolution_options):
                    option_color = (245, 205, 75) if rect.collidepoint(mouse_pos) else (67, 82, 106)
                    pygame.draw.rect(screen, option_color, rect, border_radius=6)
                    w, h = display_resolutions[display_mode][i]
                    txt = small.render(resolution_label((w, h)), True, (25, 29, 38) if rect.collidepoint(mouse_pos) else WHITE)
                    screen.blit(txt, txt.get_rect(center=rect.center))

        if display_preview_pending:
            seconds_left = max(
                0, int(math.ceil(display_preview_deadline - time.monotonic()))
            )
            draw_display_preview_dialog(
                screen, VIEW_WIDTH, VIEW_HEIGHT, display_mode, selected_resolution,
                seconds_left, font, small, pygame.mouse.get_pos()
            )

        pygame.display.flip()

    pygame.key.stop_text_input()

    name = name_input.strip()[:16] or "Player"
    pygame.display.set_caption(f"UDP Arena Battle - {name}")
    window_handle = pygame.display.get_wm_info().get("window")

    net = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    net.setblocking(False)

    my_id = None
    players = []
    bullets = []
    powerups = []
    world_width, world_height = WORLD_WIDTH, WORLD_HEIGHT
    player_radius = PLAYER_RADIUS
    status = "正在連線伺服器..."
    last_join = 0.0
    join_auth_requested = False
    join_auth_payload = None
    join_blocked = False
    last_input = 0.0
    running = True
    return_to_launcher_requested = False
    room_state = "connecting"
    host_id = None
    room_settings = {"time_limit_min": None, "kill_limit": None}
    round_results = []
    remaining_seconds = None
    last_heartbeat = 0.0
    room_status_message = ""
    room_status_until = 0.0
    name_editing = False
    name_buffer = "Player"
    room_name_caret_index = 0
    room_ime_composition = ""
    room_ime_cursor_start = 0
    room_ime_cursor_length = 0
    context_target_id = None
    context_menu_pos = (0, 0)
    room_player_cards = {}
    room_name_rect = pygame.Rect(820, 410, 350, 44)
    room_time_buttons = []
    room_kill_buttons = []
    room_start_button = pygame.Rect(820, 570, 360, 58)
    result_next_button = pygame.Rect(VIEW_WIDTH // 2 - 170, VIEW_HEIGHT - 70, 340, 50)

    def insert_room_text(text):
        nonlocal name_buffer, room_name_caret_index
        if not text:
            return
        available = max(0, 16 - len(name_buffer))
        text = text[:available]
        if not text:
            return
        name_buffer = (
            name_buffer[:room_name_caret_index]
            + text
            + name_buffer[room_name_caret_index:]
        )
        room_name_caret_index += len(text)

    def flush_room_ime_composition():
        """Commit any in-progress Windows IME composition before leaving the field."""
        nonlocal room_ime_composition, room_ime_cursor_start, room_ime_cursor_length
        if room_ime_composition:
            commit_windows_ime(window_handle)
            pygame.event.pump()
            for pending_event in pygame.event.get([pygame.TEXTINPUT]):
                insert_room_text(pending_event.text)
        room_ime_composition = ""
        room_ime_cursor_start = 0
        room_ime_cursor_length = 0

    def room_name_default_value(player):
        if not player:
            return "Player"
        slot = int(player.get("slot", 0))
        return f"Player{slot + 1}"

    def activate_room_name_edit(mouse_x=None):
        nonlocal name_editing, name_buffer, room_name_caret_index
        nonlocal room_ime_composition, room_ime_cursor_start, room_ime_cursor_length
        current_player = next((p for p in players if p.get("id") == my_id), None)
        current_name = str(current_player.get("name", "") if current_player else name)
        default_name = room_name_default_value(current_player)
        # The default Player1/Player2 label remains on the player card. The
        # editor starts blank so its placeholder disappears and the caret is
        # visibly at the beginning as soon as the field receives focus.
        name_buffer = "" if current_name == default_name else current_name[:16]
        room_name_caret_index = 0
        room_ime_composition = ""
        room_ime_cursor_start = 0
        room_ime_cursor_length = 0
        name_editing = True
        pygame.key.start_text_input()
        text_x = room_name_rect.x + 12
        text_y = room_name_rect.y + 8
        pygame.key.set_text_input_rect(pygame.Rect(text_x, text_y, 2, room_name_rect.height - 16))

    def position_room_name_caret(mouse_x):
        nonlocal room_name_caret_index
        if not name_buffer:
            room_name_caret_index = 0
            return
        text_x = room_name_rect.x + 12
        relative_x = max(0, mouse_x - text_x)
        room_name_caret_index = len(name_buffer)
        for index in range(len(name_buffer) + 1):
            width = font.size(name_buffer[:index])[0]
            next_width = font.size(name_buffer[:index + 1])[0] if index < len(name_buffer) else width
            if relative_x < (width + next_width) / 2:
                room_name_caret_index = index
                break

    def commit_room_name():
        nonlocal name_buffer, name_editing
        flush_room_ime_composition()
        value = " ".join(name_buffer.split())[:16]
        current_player = next((p for p in players if p.get("id") == my_id), None)
        fallback_name = str(current_player.get("name", "Player") if current_player else "Player")
        if value and my_id:
            send(net, server, {"type": "name_update", "id": my_id, "name": value})
            name_buffer = value
        else:
            # Empty input means keep the current default/custom server name.
            name_buffer = fallback_name
        name_editing = False
        pygame.key.stop_text_input()

    next_frame_deadline = 0.0
    fps_pacing_limit = fps_limit
    frame_started_at = time.perf_counter()
    fps_sample_started = time.perf_counter()
    fps_sample_first_frame_at = None
    fps_sample_frames = 0
    while running:
        if fps_limit != fps_pacing_limit:
            fps_pacing_limit = fps_limit
            next_frame_deadline = (
                frame_started_at + 1.0 / fps_limit if fps_limit > 0 else 0.0
            )
            fps_sample_started = time.perf_counter()
            fps_sample_first_frame_at = None
            fps_sample_frames = 0
            fps_display_value = 0
        frame_started_at, next_frame_deadline = pace_frame(
            fps_limit, next_frame_deadline
        )
        if fps_sample_frames == 0:
            fps_sample_first_frame_at = frame_started_at
        fps_sample_frames += 1
        fps_sample_elapsed = frame_started_at - fps_sample_started
        if fps_sample_elapsed >= 0.5:
            fps_interval_elapsed = (
                frame_started_at - fps_sample_first_frame_at
                if fps_sample_first_frame_at is not None else 0.0
            )
            fps_display_value = fps_from_sample(
                fps_sample_frames, fps_interval_elapsed
            )
            fps_sample_frames = 0
            fps_sample_first_frame_at = None
            fps_sample_started = frame_started_at
        now = time.monotonic()
        update_display_preview_timeout()
        room_own_snapshot = next((q for q in players if q.get("id") == my_id), None)
        late_join_waiting = bool(
            room_state in ("playing", "results")
            and room_own_snapshot is not None
            and not room_own_snapshot.get("in_game", True)
        )
        room_screen_active = room_state == "lobby" or late_join_waiting
        if my_id is None and not join_blocked and now - last_join > 0.7:
            if join_auth_payload is not None:
                send(net, server, join_auth_payload)
            elif join_auth_requested:
                send(net, server, {"type": "auth_start", "name": name})
            else:
                send(net, server, {"type": "join", "name": name})
            last_join = now

        # Settings controls use staged values until the player presses Save.
        settings_panel = pygame.Rect(VIEW_WIDTH // 2 - 340, VIEW_HEIGHT // 2 - 280, 680, 560)
        mode_button = pygame.Rect(VIEW_WIDTH // 2 + 45, VIEW_HEIGHT // 2 - 185, 245, 48)
        resolution_button = pygame.Rect(VIEW_WIDTH // 2 + 45, VIEW_HEIGHT // 2 - 110, 245, 48)
        fps_button = pygame.Rect(VIEW_WIDTH // 2 + 45, VIEW_HEIGHT // 2 - 35, 245, 48)
        key_controls_button = pygame.Rect(VIEW_WIDTH // 2 + 45, VIEW_HEIGHT // 2 + 62, 245, 42)
        change_server_button = pygame.Rect(VIEW_WIDTH // 2 - 190, VIEW_HEIGHT // 2 + 142, 380, 40)
        save_button = pygame.Rect(VIEW_WIDTH // 2 - 235, VIEW_HEIGHT // 2 + 230, 144, 40)
        cancel_button = pygame.Rect(VIEW_WIDTH // 2 - 72, VIEW_HEIGHT // 2 + 230, 144, 40)
        quit_button = pygame.Rect(VIEW_WIDTH // 2 + 91, VIEW_HEIGHT // 2 + 230, 144, 40)
        game_mode_options = [
            pygame.Rect(mode_button.x, mode_button.bottom + 3 + i * 38,
                        mode_button.width, 36)
            for i in range(len(DISPLAY_MODES))
        ]
        pending_resolutions = display_resolutions[pending_display_mode]
        resolution_scroll_index = max(
            0, min(resolution_scroll_index, max(0, len(pending_resolutions) - 5))
        )
        resolution_dropdown_rect, game_resolution_options, resolution_scroll_index = (
            resolution_dropdown_layout(
                resolution_button, VIEW_HEIGHT, len(pending_resolutions),
                resolution_scroll_index
            )
        )
        game_fps_options = [
            pygame.Rect(fps_button.x, fps_button.bottom + 3 + i * 34,
                        fps_button.width, 32)
            for i in range(len(FPS_DROPDOWN_OPTIONS))
        ]

        # The room uses a wide 16:9 layout: four player slots on the left,
        # and host-controlled match rules on the right.
        room_left_panel = pygame.Rect(18, 82, int(VIEW_WIDTH * 0.53), VIEW_HEIGHT - 104)
        room_right_panel = pygame.Rect(room_left_panel.right + 14, 82,
                                       VIEW_WIDTH - room_left_panel.right - 32, VIEW_HEIGHT - 104)
        card_gap_x, card_gap_y = 16, 16
        card_w = (room_left_panel.width - 36 - card_gap_x) // 2
        card_h = (room_left_panel.height - 54 - card_gap_y) // 2
        room_player_cards = {}
        for slot in range(4):
            col, row = slot % 2, slot // 2
            room_player_cards[slot] = pygame.Rect(
                room_left_panel.x + 12 + col * (card_w + card_gap_x),
                room_left_panel.y + 40 + row * (card_h + card_gap_y), card_w, card_h
            )
        # Keep each section label clearly above its option row. The name
        # section is placed lower to balance the tall right-hand panel.
        room_time_buttons = [pygame.Rect(room_right_panel.x + 18 + i * ((room_right_panel.width - 48) // 3),
                                         room_right_panel.y + 98, (room_right_panel.width - 60) // 3, 46)
                             for i in range(3)]
        room_kill_buttons = [pygame.Rect(room_right_panel.x + 18 + i * ((room_right_panel.width - 48) // 3),
                                         room_right_panel.y + 202, (room_right_panel.width - 60) // 3, 46)
                             for i in range(3)]
        room_name_rect = pygame.Rect(room_right_panel.x + 18, room_right_panel.y + 352,
                                     room_right_panel.width - 36, 46)
        room_start_button = pygame.Rect(room_right_panel.x + 18, room_right_panel.bottom - 82,
                                        room_right_panel.width - 36, 58)
        context_transfer_rect = pygame.Rect(0, 0, 180, 36)
        context_kick_rect = pygame.Rect(0, 0, 180, 36)
        if context_target_id:
            menu_x = min(max(8, context_menu_pos[0]), VIEW_WIDTH - 190)
            menu_y = min(max(8, context_menu_pos[1]), VIEW_HEIGHT - 84)
            context_transfer_rect = pygame.Rect(menu_x, menu_y, 180, 36)
            context_kick_rect = pygame.Rect(menu_x, menu_y + 38, 180, 36)

        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                if settings_open and settings_have_unsaved_changes():
                    request_settings_exit("quit")
                else:
                    cancel_settings_edit()
                    perform_settings_exit("quit")
            elif getattr(pygame, "WINDOWDISPLAYCHANGED", None) is not None and event.type == pygame.WINDOWDISPLAYCHANGED:
                refresh_display_resolutions(getattr(event, "display_index", None))
            elif (event.type == pygame.MOUSEWHEEL and settings_open and not unsaved_prompt_open
                  and not key_controls_open and game_dropdown_open == "resolution"
                  and resolution_dropdown_rect.collidepoint(pygame.mouse.get_pos())):
                max_scroll = max(0, len(display_resolutions[pending_display_mode]) - 5)
                resolution_scroll_index = max(
                    0, min(max_scroll, resolution_scroll_index - int(event.y))
                )
            elif key_capture_target is not None and event.type == pygame.KEYDOWN:
                if event.key == pygame.K_ESCAPE:
                    key_capture_target = None
                else:
                    key_name = pygame.key.name(event.key).strip().lower()
                    if key_name and key_name != "unknown":
                        action, slot = key_capture_target
                        pending_key_bindings[action][slot] = "key:" + key_name
                        key_capture_target = None
                        settings_error = ""
            elif (event.type == pygame.MOUSEBUTTONDOWN and event.button == 3
                  and key_controls_open and not unsaved_prompt_open
                  and key_capture_target is None):
                _, key_slots, _ = key_binding_dialog_rects(VIEW_WIDTH, VIEW_HEIGHT)
                clicked_slot = next(
                    (slot_key for slot_key, rect in key_slots.items()
                     if rect.collidepoint(event.pos)),
                    None
                )
                if clicked_slot is not None:
                    action, slot = clicked_slot
                    pending_key_bindings[action][slot] = None
                    key_capture_ignore_mouse_up = True
                    settings_error = ""
            elif key_capture_target is not None and event.type == pygame.MOUSEBUTTONDOWN:
                if event.button in (1, 2, 3):
                    action, slot = key_capture_target
                    pending_key_bindings[action][slot] = f"mouse:{event.button}"
                    key_capture_target = None
                    key_capture_ignore_mouse_up = True
                    settings_error = ""
            elif event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
                if unsaved_prompt_open:
                    # ESC on the two-button prompt is equivalent to choosing Leave.
                    discard_settings_and_exit()
                elif display_preview_pending:
                    restore_display_mode_preview()
                elif key_controls_open:
                    key_controls_open = False
                    key_capture_target = None
                    key_capture_ignore_mouse_up = False
                    settings_error = ""
                elif fps_custom_editing:
                    fps_custom_editing = False
                    pygame.key.stop_text_input()
                elif name_editing:
                    commit_room_name()
                elif settings_open:
                    request_settings_exit("close")
                else:
                    begin_settings_edit()
                    context_target_id = None
            elif event.type == pygame.TEXTINPUT and fps_custom_editing and settings_open and not unsaved_prompt_open:
                digits = "".join(ch for ch in event.text if ch.isdigit())
                if digits:
                    candidate = (
                        fps_custom_buffer[:fps_custom_caret_index]
                        + digits
                        + fps_custom_buffer[fps_custom_caret_index:]
                    )
                    if len(candidate) <= 4:
                        fps_custom_buffer = candidate
                        fps_custom_caret_index += len(digits)
                        fps_custom_error = ""
                        settings_error = ""
            elif event.type == pygame.KEYDOWN and fps_custom_editing and settings_open and not unsaved_prompt_open:
                if event.key == pygame.K_BACKSPACE and fps_custom_caret_index > 0:
                    fps_custom_buffer = (
                        fps_custom_buffer[:fps_custom_caret_index - 1]
                        + fps_custom_buffer[fps_custom_caret_index:]
                    )
                    fps_custom_caret_index -= 1
                    fps_custom_error = ""
                elif event.key == pygame.K_DELETE and fps_custom_caret_index < len(fps_custom_buffer):
                    fps_custom_buffer = (
                        fps_custom_buffer[:fps_custom_caret_index]
                        + fps_custom_buffer[fps_custom_caret_index + 1:]
                    )
                    fps_custom_error = ""
                elif event.key == pygame.K_LEFT:
                    fps_custom_caret_index = max(0, fps_custom_caret_index - 1)
                elif event.key == pygame.K_RIGHT:
                    fps_custom_caret_index = min(len(fps_custom_buffer), fps_custom_caret_index + 1)
                elif event.key == pygame.K_HOME:
                    fps_custom_caret_index = 0
                elif event.key == pygame.K_END:
                    fps_custom_caret_index = len(fps_custom_buffer)
                elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
                    chosen_fps = valid_custom_fps(fps_custom_buffer)
                    if chosen_fps is None:
                        fps_custom_error = "請輸入 15–1000 FPS"
                    else:
                        pending_fps_limit = chosen_fps
                        fps_custom_editing = False
                        fps_custom_error = ""
                        pygame.key.stop_text_input()
            elif event.type == pygame.TEXTEDITING and name_editing and room_screen_active:
                # Keep the IME composition and its active cursor/selection in
                # sync so Windows Zhuyin shows its native candidate dropdown.
                room_ime_composition = event.text
                room_ime_cursor_start = max(
                    0, min(len(room_ime_composition), getattr(event, "start", 0))
                )
                room_ime_cursor_length = max(
                    0,
                    min(
                        len(room_ime_composition) - room_ime_cursor_start,
                        getattr(event, "length", 0),
                    ),
                )
            elif event.type == pygame.TEXTINPUT and name_editing and room_screen_active:
                insert_room_text(event.text)
                room_ime_composition = ""
                room_ime_cursor_start = 0
                room_ime_cursor_length = 0
            elif event.type == pygame.KEYDOWN and name_editing and room_screen_active:
                if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
                    commit_room_name()
                elif not room_ime_composition:
                    if event.key == pygame.K_LEFT:
                        room_name_caret_index = max(0, room_name_caret_index - 1)
                    elif event.key == pygame.K_RIGHT:
                        room_name_caret_index = min(len(name_buffer), room_name_caret_index + 1)
                    elif event.key == pygame.K_HOME:
                        room_name_caret_index = 0
                    elif event.key == pygame.K_END:
                        room_name_caret_index = len(name_buffer)
                    elif event.key == pygame.K_BACKSPACE and room_name_caret_index > 0:
                        name_buffer = (
                            name_buffer[:room_name_caret_index - 1]
                            + name_buffer[room_name_caret_index:]
                        )
                        room_name_caret_index -= 1
                    elif event.key == pygame.K_DELETE and room_name_caret_index < len(name_buffer):
                        name_buffer = (
                            name_buffer[:room_name_caret_index]
                            + name_buffer[room_name_caret_index + 1:]
                        )
            elif event.type == pygame.MOUSEBUTTONDOWN and event.button == 3 and room_state == "lobby" and my_id == host_id and not settings_open:
                context_target_id = None
                for slot, rect in room_player_cards.items():
                    if rect.collidepoint(event.pos):
                        target = next((q for q in players if int(q.get("slot", 0)) == slot), None)
                        if target and target.get("id") != my_id:
                            context_target_id = target.get("id")
                            context_menu_pos = event.pos
                        break
            elif event.type == pygame.MOUSEBUTTONUP and event.button == 1 and unsaved_prompt_open:
                _, save_button_dialog, leave_button_dialog = unsaved_settings_dialog_rects(
                    VIEW_WIDTH, VIEW_HEIGHT
                )
                if save_button_dialog.collidepoint(event.pos):
                    save_settings_and_exit()
                elif leave_button_dialog.collidepoint(event.pos):
                    discard_settings_and_exit()
            elif event.type == pygame.MOUSEBUTTONUP and event.button == 1 and display_preview_pending:
                _, keep_button, restore_button = display_preview_dialog_rects(
                    VIEW_WIDTH, VIEW_HEIGHT
                )
                if keep_button.collidepoint(event.pos):
                    keep_display_mode_preview()
                elif restore_button.collidepoint(event.pos):
                    restore_display_mode_preview()
            elif event.type == pygame.MOUSEBUTTONUP and event.button in (1, 2, 3) and key_controls_open:
                if key_capture_ignore_mouse_up:
                    key_capture_ignore_mouse_up = False
                    continue
                _, key_slots, key_back_button = key_binding_dialog_rects(VIEW_WIDTH, VIEW_HEIGHT)
                if event.button != 1:
                    continue
                if key_back_button.collidepoint(event.pos):
                    key_controls_open = False
                    key_capture_target = None
                else:
                    clicked_slot = next(
                        (slot_key for slot_key, rect in key_slots.items()
                         if rect.collidepoint(event.pos)),
                        None
                    )
                    if clicked_slot is not None:
                        key_capture_target = clicked_slot
                        settings_error = ""
            elif event.type == pygame.MOUSEBUTTONUP and event.button == 1 and settings_open:
                if fps_custom_editing and fps_button.collidepoint(event.pos):
                    click_x = event.pos[0] - (fps_button.x + 12)
                    widths = [font.size(fps_custom_buffer[:i])[0] for i in range(len(fps_custom_buffer) + 1)]
                    fps_custom_caret_index = min(
                        range(len(widths)), key=lambda i: abs(widths[i] - click_x)
                    )
                else:
                    if fps_custom_editing:
                        fps_custom_editing = False
                        fps_custom_error = ""
                        pygame.key.stop_text_input()

                    if game_dropdown_open == "mode" and any(r.collidepoint(event.pos) for r in game_mode_options):
                        chosen = next(i for i, r in enumerate(game_mode_options) if r.collidepoint(event.pos))
                        new_mode = DISPLAY_MODES[chosen]
                        pending_display_mode = new_mode
                        mode_resolutions = display_resolutions[pending_display_mode]
                        if pending_resolution not in mode_resolutions:
                            pending_resolution = best_matching_resolution(
                                mode_resolutions, pending_resolution
                            )
                        selected_index = mode_resolutions.index(pending_resolution)
                        resolution_scroll_index = max(
                            0, min(selected_index, max(0, len(mode_resolutions) - 5))
                        )
                        game_dropdown_open = None
                    elif game_dropdown_open == "resolution" and any(r.collidepoint(event.pos) for r in game_resolution_options):
                        chosen = next(i for i, r in enumerate(game_resolution_options) if r.collidepoint(event.pos))
                        actual_index = resolution_scroll_index + chosen
                        allowed = display_resolutions[pending_display_mode]
                        if 0 <= actual_index < len(allowed):
                            pending_resolution = allowed[actual_index]
                        game_dropdown_open = None
                    elif game_dropdown_open == "fps" and any(r.collidepoint(event.pos) for r in game_fps_options):
                        chosen = next(i for i, r in enumerate(game_fps_options) if r.collidepoint(event.pos))
                        option_label, option_value = FPS_DROPDOWN_OPTIONS[chosen]
                        game_dropdown_open = None
                        fps_custom_error = ""
                        settings_error = ""
                        if option_value is None:
                            fps_custom_buffer = ""
                            fps_custom_caret_index = 0
                            fps_custom_editing = True
                            pygame.key.start_text_input()
                            pygame.key.set_text_input_rect(
                                pygame.Rect(fps_button.x + 12, fps_button.y + 8,
                                            fps_button.width - 24, fps_button.height - 16)
                            )
                        else:
                            pending_fps_limit = option_value
                            fps_custom_editing = False
                            pygame.key.stop_text_input()
                    elif mode_button.collidepoint(event.pos):
                        game_dropdown_open = None if game_dropdown_open == "mode" else "mode"
                    elif resolution_button.collidepoint(event.pos):
                        if game_dropdown_open == "resolution":
                            game_dropdown_open = None
                        else:
                            game_dropdown_open = "resolution"
                            allowed = display_resolutions[pending_display_mode]
                            selected_index = allowed.index(pending_resolution)
                            resolution_scroll_index = max(
                                0, min(selected_index, max(0, len(allowed) - 5))
                            )
                    elif fps_button.collidepoint(event.pos):
                        game_dropdown_open = None if game_dropdown_open == "fps" else "fps"
                    elif key_controls_button.collidepoint(event.pos):
                        key_controls_open = True
                        game_dropdown_open = None
                        key_capture_target = None
                    elif save_button.collidepoint(event.pos):
                        save_settings_edit()
                    elif cancel_button.collidepoint(event.pos):
                        request_settings_exit("close")
                    elif change_server_button.collidepoint(event.pos):
                        request_settings_exit("change_server")
                    elif quit_button.collidepoint(event.pos):
                        request_settings_exit("quit")
                    else:
                        game_dropdown_open = None
            elif event.type == pygame.MOUSEBUTTONUP and event.button == 1 and not settings_open:
                if room_screen_active:
                    if context_target_id and context_transfer_rect.collidepoint(event.pos):
                        send(net, server, {"type": "set_host", "id": my_id,
                                           "target_id": context_target_id})
                        context_target_id = None
                    elif context_target_id and context_kick_rect.collidepoint(event.pos):
                        send(net, server, {"type": "kick_player", "id": my_id,
                                           "target_id": context_target_id})
                        context_target_id = None
                    elif context_target_id:
                        context_target_id = None
                    elif room_name_rect.collidepoint(event.pos):
                        if not name_editing:
                            activate_room_name_edit(event.pos[0])
                        else:
                            # Clicking again inside the field moves the caret
                            # to the nearest character boundary.
                            flush_room_ime_composition()
                            position_room_name_caret(event.pos[0])
                        text_x = room_name_rect.x + 12
                        text_y = room_name_rect.y + 8
                        prefix_width = font.size(name_buffer[:room_name_caret_index])[0]
                        pygame.key.set_text_input_rect(
                            pygame.Rect(text_x + prefix_width, text_y, 2, room_name_rect.height - 16)
                        )
                    elif (room_state == "playing" and late_join_waiting
                          and room_start_button.collidepoint(event.pos)):
                        if name_editing:
                            commit_room_name()
                        send(net, server, {"type": "join_game", "id": my_id,
                                                  "name": name_buffer.strip()[:16]})
                    elif (room_state == "results" and late_join_waiting
                          and room_start_button.collidepoint(event.pos)):
                        room_status_message = "本局已結束，請等待下一局開始。"
                        room_status_until = now + 2.5
                    elif name_editing:
                        commit_room_name()
                    elif room_state == "lobby" and my_id == host_id:
                        time_values = [1, 3, 5]
                        kill_values = [3, 5, 10]
                        time_hit = next((i for i, r in enumerate(room_time_buttons) if r.collidepoint(event.pos)), None)
                        kill_hit = next((i for i, r in enumerate(room_kill_buttons) if r.collidepoint(event.pos)), None)
                        if time_hit is not None:
                            selected = time_values[time_hit]
                            new_value = None if room_settings.get("time_limit_min") == selected else selected
                            send(net, server, {"type": "set_settings", "id": my_id,
                                               "time_limit_min": new_value,
                                               "kill_limit": room_settings.get("kill_limit")})
                        elif kill_hit is not None:
                            selected = kill_values[kill_hit]
                            new_value = None if room_settings.get("kill_limit") == selected else selected
                            send(net, server, {"type": "set_settings", "id": my_id,
                                               "time_limit_min": room_settings.get("time_limit_min"),
                                               "kill_limit": new_value})
                        elif room_start_button.collidepoint(event.pos):
                            if (room_settings.get("time_limit_min") is not None
                                    or room_settings.get("kill_limit") is not None):
                                send(net, server, {"type": "start_game", "id": my_id})
                            else:
                                room_status_message = "請至少選擇一個遊戲結束條件。"
                                room_status_until = now + 3.0
                    # Non-host players can edit their own name, but only host can edit rules/start.
                    elif room_state == "lobby" and room_start_button.collidepoint(event.pos):
                        room_status_message = "等待房主設定並開始遊戲。"
                        room_status_until = now + 2.5
                elif room_state == "results" and my_id == host_id and result_next_button.collidepoint(event.pos):
                    send(net, server, {"type": "next_round", "id": my_id})

        while True:
            try:
                raw, addr = net.recvfrom(65535)
            except BlockingIOError:
                break
            except ConnectionResetError:
                continue
            if addr[0] != server[0] or addr[1] != server[1]:
                continue
            try:
                packet = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            packet_type = packet.get("type")
            if packet_type == "password_required":
                join_auth_requested = True
                if not join_password:
                    join_blocked = True
                    status = "這個伺服器需要密碼，請返回伺服器列表重新加入。"
            elif packet_type == "auth_challenge":
                if not join_password:
                    join_blocked = True
                    status = "這個伺服器需要密碼。"
                else:
                    try:
                        salt = bytes.fromhex(packet.get("salt", ""))
                        nonce = str(packet.get("nonce", ""))
                        iterations = int(packet.get("iterations", 200000))
                        if len(salt) < 16 or len(nonce) < 32 or not 10000 <= iterations <= 1000000:
                            raise ValueError("伺服器驗證資料格式錯誤")
                        key = hashlib.pbkdf2_hmac("sha256", join_password.encode("utf-8"), salt,
                                                  iterations, dklen=32)
                        proof = hmac.new(key, nonce.encode("ascii"), hashlib.sha256).hexdigest()
                        join_auth_payload = {"type": "join_auth", "name": name, "proof": proof}
                        send(net, server, join_auth_payload)
                        last_join = now
                        status = "正在驗證伺服器密碼..."
                    except (ValueError, UnicodeEncodeError) as exc:
                        join_blocked = True
                        status = f"密碼驗證失敗：{exc}"
            elif packet_type == "welcome":
                server_build = str(packet.get("server_build") or "")
                if server_build == CLIENT_BUILD:
                    server_version_warning = ""
                else:
                    server_version_warning = (
                        f"伺服器版本 {server_build or '未知'}，客戶端版本 {CLIENT_BUILD}；"
                        "請關閉舊伺服器並啟動最新版伺服器。"
                    )
                my_id = packet.get("id")
                name = str(packet.get("name", name))
                name_buffer = name
                world_width = int(packet.get("width", WORLD_WIDTH))
                world_height = int(packet.get("height", WORLD_HEIGHT))
                player_radius = int(packet.get("player_radius", PLAYER_RADIUS))
                if background_source is not None and background_surface.get_size() != (world_width, world_height):
                    background_surface = pygame.transform.smoothscale(
                        background_source, (world_width, world_height)
                    )
                status = f"已連線：{packet.get('name')}（{my_id}）"
                save_successful_server(pending_server_record, args.server_ip, args.port,
                                       packet.get("server_name", ""))
                pending_server_record = ""
            elif packet_type == "error":
                status = packet.get("message", "連線錯誤")
                room_status_message = status
                room_status_until = now + 3.0
                if packet.get("code") in ("wrong_password", "room_full", "round_running"):
                    join_blocked = True
            elif packet_type == "kicked":
                room_status_message = packet.get("message", "你已被移出房間。")
                return_to_launcher_requested = True
                running = False
            elif packet_type == "state":
                players = packet.get("players", [])
                bullets = packet.get("bullets", [])
                powerups = packet.get("powerups", [])
                room_state = packet.get("room_state", room_state)
                host_id = packet.get("host_id")
                room_settings = packet.get("settings", room_settings) or room_settings
                round_results = packet.get("results", round_results) or []
                remaining_seconds = packet.get("remaining_seconds")
                own_state = next((q for q in players if q.get("id") == my_id), None)
                if own_state and not name_editing:
                    name = str(own_state.get("name", name))
                    name_buffer = name
                # Synchronize local buff expiries from the authoritative server
                # and interpolate the bars smoothly on every rendered frame.
                incoming_buffs = own_state.get("buffs", {}) if own_state else {}
                received_at = time.monotonic()
                for active_kind in list(buff_local_expiries):
                    if active_kind not in incoming_buffs:
                        buff_local_expiries.pop(active_kind, None)
                        if active_kind in buff_order:
                            buff_order.remove(active_kind)
                for active_kind, remaining in incoming_buffs.items():
                    if active_kind in POWERUP_VISUALS:
                        try:
                            remaining_seconds = max(0.0, float(remaining))
                            if active_kind not in buff_local_expiries:
                                buff_order.append(active_kind)
                            buff_local_expiries[active_kind] = received_at + remaining_seconds
                        except (TypeError, ValueError):
                            buff_local_expiries.pop(active_kind, None)
                            if active_kind in buff_order:
                                buff_order.remove(active_kind)

        own = next((p for p in players if p.get("id") == my_id), None)
        late_join_waiting = bool(
            room_state in ("playing", "results")
            and own is not None
            and not own.get("in_game", True)
        )
        room_screen_active = room_state == "lobby" or late_join_waiting
        active_in_game = bool(own and own.get("in_game", True))
        # The entire arena is visible at once; each player has an independent
        # position on the same fixed 16:9 battlefield.
        mouse_x, mouse_y = pygame.mouse.get_pos()
        if own is not None:
            own_sx, own_sy = world_to_screen(own["x"], own["y"], world_width, world_height)
        else:
            own_sx, own_sy = VIEW_WIDTH / 2, VIEW_HEIGHT / 2
        aim = math.atan2(mouse_y - own_sy, mouse_x - own_sx)
        has_focus = (room_state == "playing" and active_in_game
                     and this_window_is_foreground(window_handle)
                     and not settings_open and not display_preview_pending)
        key_state = pygame.key.get_pressed()
        try:
            mouse_buttons = pygame.mouse.get_pressed(5)
        except TypeError:
            mouse_buttons = pygame.mouse.get_pressed()
        move_up = has_focus and key_action_pressed(key_bindings, "up", key_state, mouse_buttons)
        move_down = has_focus and key_action_pressed(key_bindings, "down", key_state, mouse_buttons)
        move_left = has_focus and key_action_pressed(key_bindings, "left", key_state, mouse_buttons)
        move_right = has_focus and key_action_pressed(key_bindings, "right", key_state, mouse_buttons)
        shoot_pressed = has_focus and key_action_pressed(key_bindings, "shoot", key_state, mouse_buttons)

        if my_id and room_state == "playing" and active_in_game and now - last_input > 1.0 / 30.0:
            send(net, server, {
                "type": "input", "id": my_id,
                "keys": {"up": move_up, "down": move_down, "left": move_left,
                         "right": move_right, "shoot": shoot_pressed},
                "aim": aim
            })
            last_input = now
        elif my_id and (room_state != "playing" or not active_in_game) and now - last_heartbeat > 0.8:
            send(net, server, {"type": "heartbeat", "id": my_id})
            last_heartbeat = now

        screen.fill(BG)
        if room_screen_active:
            # Wide waiting room: active players stay in the match while late
            # joiners can rename themselves here before joining the battlefield.
            screen.fill((17, 22, 32))
            pygame.draw.rect(screen, (38, 47, 63), (0, 0, VIEW_WIDTH, 66))
            room_title = big.render("房間", True, WHITE)
            screen.blit(room_title, room_title.get_rect(midleft=(34, 34)))

            panel = pygame.Surface(room_left_panel.size, pygame.SRCALPHA)
            pygame.draw.rect(panel, (32, 41, 56, 225), panel.get_rect(), border_radius=14)
            pygame.draw.rect(panel, (91, 112, 145, 220), panel.get_rect(), 2, border_radius=14)
            screen.blit(panel, room_left_panel)
            panel = pygame.Surface(room_right_panel.size, pygame.SRCALPHA)
            pygame.draw.rect(panel, (32, 41, 56, 238), panel.get_rect(), border_radius=14)
            pygame.draw.rect(panel, (91, 112, 145, 220), panel.get_rect(), 2, border_radius=14)
            screen.blit(panel, room_right_panel)

            players_by_slot = {int(q.get("slot", 0)): q for q in players}
            for slot, rect in room_player_cards.items():
                player = players_by_slot.get(slot)
                fill = (47, 60, 80) if player else (27, 34, 47)
                border = (105, 133, 170) if player else (65, 76, 94)
                pygame.draw.rect(screen, fill, rect, border_radius=12)
                pygame.draw.rect(screen, border, rect, 2, border_radius=12)
                if player:
                    is_room_host = player.get("id") == host_id
                    color = PLAYER_COLORS[slot % len(PLAYER_COLORS)]
                    avatar_y = rect.y + 75
                    pygame.draw.circle(screen, color, (rect.centerx, avatar_y), 29)
                    pygame.draw.circle(screen, WHITE, (rect.centerx, avatar_y), 29, 2)
                    if is_room_host:
                        host_label = small.render("房主", True, YELLOW)
                        screen.blit(host_label, host_label.get_rect(center=(rect.centerx, avatar_y + 45)))
                    name_surface = font.render(str(player.get("name", f"Player{slot+1}")), True, WHITE)
                    screen.blit(name_surface, name_surface.get_rect(center=(rect.centerx, avatar_y + 72)))
                    if player.get("id") == my_id:
                        own_label = small.render("（你）", True, GREEN)
                        screen.blit(own_label, own_label.get_rect(center=(rect.centerx, avatar_y + 98)))
                    if room_state == "playing":
                        state_label = "遊戲中" if player.get("in_game", True) else "等待加入"
                    elif room_state == "results":
                        state_label = "本局結束" if player.get("in_game", True) else "等待下一局"
                    else:
                        state_label = "等待開始"
                    state_color = GREEN if player.get("in_game", True) and room_state == "playing" else MUTED
                    state_surface = small.render(state_label, True, state_color)
                    screen.blit(state_surface, state_surface.get_rect(center=(rect.centerx, avatar_y + 126)))
                    if my_id == host_id and player.get("id") != my_id:
                        hint = small.render("右鍵：房主管理", True, MUTED)
                        screen.blit(hint, hint.get_rect(center=(rect.centerx, rect.bottom - 20)))
                else:
                    empty = small.render("等待加入", True, MUTED)
                    screen.blit(empty, empty.get_rect(center=rect.center))

            title = font.render("遊戲設定", True, WHITE)
            screen.blit(title, (room_right_panel.x + 20, room_right_panel.y + 16))

            # Time section: no explanatory note under the title, with enough
            # vertical separation so the label cannot overlap its buttons.
            label = font.render("時間", True, WHITE)
            screen.blit(label, (room_right_panel.x + 20, room_right_panel.y + 64))
            for i, (rect, value) in enumerate(zip(room_time_buttons, [1, 3, 5])):
                selected = room_settings.get("time_limit_min") == value
                hovered = rect.collidepoint(pygame.mouse.get_pos()) and my_id == host_id
                color = (54, 105, 157) if selected else ((59, 73, 95) if hovered else (43, 53, 70))
                if my_id != host_id and not selected:
                    color = (37, 45, 59)
                pygame.draw.rect(screen, color, rect, border_radius=8)
                pygame.draw.rect(screen, (116, 154, 194) if selected else (85, 101, 125), rect, 2 if selected else 1, border_radius=8)
                text = small.render(f"{value} 分鐘", True, WHITE if (my_id == host_id or selected) else MUTED)
                screen.blit(text, text.get_rect(center=rect.center))

            label = font.render("擊殺次數", True, WHITE)
            screen.blit(label, (room_right_panel.x + 20, room_right_panel.y + 166))
            for i, (rect, value) in enumerate(zip(room_kill_buttons, [3, 5, 10])):
                selected = room_settings.get("kill_limit") == value
                hovered = rect.collidepoint(pygame.mouse.get_pos()) and my_id == host_id
                color = (54, 105, 157) if selected else ((59, 73, 95) if hovered else (43, 53, 70))
                if my_id != host_id and not selected:
                    color = (37, 45, 59)
                pygame.draw.rect(screen, color, rect, border_radius=8)
                pygame.draw.rect(screen, (116, 154, 194) if selected else (85, 101, 125), rect, 2 if selected else 1, border_radius=8)
                text = small.render(f"{value} 次", True, WHITE if (my_id == host_id or selected) else MUTED)
                screen.blit(text, text.get_rect(center=rect.center))

            divider_y = room_right_panel.y + 264
            pygame.draw.line(screen, (76, 91, 113),
                             (room_right_panel.x + 18, divider_y),
                             (room_right_panel.right - 18, divider_y), 1)
            name_title = font.render("玩家名稱", True, WHITE)
            screen.blit(name_title, (room_right_panel.x + 20, room_right_panel.y + 302))
            pygame.draw.rect(screen, (42, 53, 72), room_name_rect, border_radius=8)
            pygame.draw.rect(screen, (110, 145, 185) if name_editing else (91, 108, 132), room_name_rect, 2 if name_editing else 1, border_radius=8)

            own_default_name = room_name_default_value(own)
            own_current_name = str(own.get("name", name) if own else name)
            if name_editing:
                # Never draw the placeholder while editing: the first click
                # leaves a clean field with its insertion caret at the front.
                committed_name = name_buffer
            elif own_current_name == own_default_name:
                committed_name = ""
            else:
                committed_name = own_current_name

            text_x = room_name_rect.x + 12
            text_y = room_name_rect.y + (room_name_rect.height - font.get_height()) // 2
            if not name_editing and not committed_name:
                placeholder_surface = font.render("輸入名稱", True, MUTED)
                screen.blit(placeholder_surface, (text_x, text_y))

            prefix_text = committed_name[:room_name_caret_index] if name_editing else committed_name
            suffix_text = committed_name[room_name_caret_index:] if name_editing else ""
            prefix_surface = font.render(prefix_text, True, WHITE)
            suffix_surface = font.render(suffix_text, True, WHITE)
            screen.blit(prefix_surface, (text_x, text_y))
            caret_base_x = text_x + prefix_surface.get_width()

            composition_surface = font.render(room_ime_composition, True, YELLOW)
            if name_editing and room_ime_composition:
                screen.blit(composition_surface, (caret_base_x, text_y))
                # Underline the active composition, matching the native IME
                # pre-edit indication while its candidate list is displayed.
                if composition_surface.get_width() > 0:
                    pygame.draw.line(
                        screen, YELLOW,
                        (caret_base_x, text_y + font.get_height() - 2),
                        (caret_base_x + composition_surface.get_width(), text_y + font.get_height() - 2),
                        1,
                    )
                screen.blit(
                    suffix_surface,
                    (caret_base_x + composition_surface.get_width(), text_y),
                )
                win_ime_cursor = windows_ime_cursor_position(window_handle)
                if win_ime_cursor is not None:
                    win_ime_cursor = max(0, min(len(room_ime_composition), win_ime_cursor))
                    composition_caret_x = caret_base_x + font.size(
                        room_ime_composition[:win_ime_cursor]
                    )[0]
                else:
                    composition_caret_x = caret_base_x + font.size(
                        room_ime_composition[:room_ime_cursor_start]
                    )[0]
                caret_x = composition_caret_x
            else:
                if name_editing:
                    screen.blit(suffix_surface, (caret_base_x, text_y))
                caret_x = caret_base_x

            if name_editing:
                if int(now * 2) % 2 == 0:
                    pygame.draw.line(
                        screen, WHITE,
                        (caret_x, room_name_rect.y + 8),
                        (caret_x, room_name_rect.bottom - 8),
                        2,
                    )
                # Anchor the Windows Zhuyin/IME candidate dropdown at the
                # live insertion point rather than at the whole text box.
                pygame.key.set_text_input_rect(
                    pygame.Rect(
                        max(room_name_rect.x + 8, min(caret_x, room_name_rect.right - 8)),
                        text_y,
                        2,
                        font.get_height(),
                    )
                )

            # Summarize the selected end conditions in plain language. When both
            # are selected, either one can finish the round.
            selected_time = room_settings.get("time_limit_min")
            selected_kills = room_settings.get("kill_limit")
            if selected_time is not None and selected_kills is not None:
                target_text = (f"{selected_time} 分鐘時間到，或有人先達成 "
                               f"{selected_kills} 次擊殺時結束")
            elif selected_time is not None:
                target_text = f"時間到（{selected_time} 分鐘）時結束"
            elif selected_kills is not None:
                target_text = f"有人先達成 {selected_kills} 次擊殺時結束"
            else:
                target_text = "尚未選擇結束條件"

            target_title = font.render("目標", True, WHITE)
            screen.blit(target_title, (room_right_panel.x + 20, room_right_panel.y + 416))
            target_rect = pygame.Rect(room_right_panel.x + 18, room_right_panel.y + 450,
                                      room_right_panel.width - 36, 54)
            pygame.draw.rect(screen, (27, 34, 47), target_rect, border_radius=8)
            pygame.draw.rect(screen, (76, 91, 113), target_rect, 1, border_radius=8)
            target_surface = small.render(target_text, True, MUTED if not (selected_time or selected_kills) else WHITE)
            if target_surface.get_width() <= target_rect.width - 24:
                screen.blit(target_surface, target_surface.get_rect(midleft=(target_rect.x + 12, target_rect.centery)))
            else:
                # Wrap safely for narrower window sizes or longer translations.
                words = target_text.split("，")
                first_line = small.render(words[0] + ("，" if len(words) > 1 else ""), True, WHITE)
                second_line = small.render("，".join(words[1:]), True, WHITE)
                screen.blit(first_line, (target_rect.x + 12, target_rect.y + 7))
                if len(words) > 1:
                    screen.blit(second_line, (target_rect.x + 12, target_rect.y + 29))

            host_can_start = room_state == "lobby" and my_id == host_id and bool(players)
            has_rule = (room_settings.get("time_limit_min") is not None
                        or room_settings.get("kill_limit") is not None)
            can_join_live_match = room_state == "playing" and late_join_waiting
            waiting_for_next_round = room_state == "results" and late_join_waiting
            start_hover = room_start_button.collidepoint(pygame.mouse.get_pos())
            start_enabled = (host_can_start and has_rule) or can_join_live_match
            start_color = (48, 105, 160) if start_enabled else (54, 61, 73)
            if start_enabled and start_hover:
                start_color = (62, 128, 185)
            pygame.draw.rect(screen, start_color, room_start_button, border_radius=10)
            pygame.draw.rect(screen, (122, 151, 184), room_start_button, 1, border_radius=10)
            if can_join_live_match:
                start_label = "加入遊戲"
            elif waiting_for_next_round:
                start_label = "等待下一局"
            elif host_can_start and has_rule:
                start_label = "開始遊戲"
            elif my_id == host_id:
                start_label = "請先選擇結束條件"
            else:
                start_label = "等待房主開始遊戲"
            start_surface = font.render(start_label, True, WHITE if start_enabled else MUTED)
            screen.blit(start_surface, start_surface.get_rect(center=room_start_button.center))

            if room_status_message and now < room_status_until:
                msg = small.render(room_status_message, True, YELLOW)
                screen.blit(msg, msg.get_rect(center=(room_right_panel.centerx, room_start_button.y - 18)))

            if context_target_id:
                menu_surface = pygame.Surface((180, 78), pygame.SRCALPHA)
                pygame.draw.rect(menu_surface, (20, 25, 35, 245), menu_surface.get_rect(), border_radius=8)
                pygame.draw.rect(menu_surface, (125, 145, 175), menu_surface.get_rect(), 1, border_radius=8)
                screen.blit(menu_surface, context_transfer_rect.topleft)
                for rect, text_value in ((context_transfer_rect, "更改房主"), (context_kick_rect, "踢出隊伍")):
                    if rect == context_kick_rect:
                        pygame.draw.rect(screen, (20, 25, 35), rect, border_radius=6)
                    label_surface = small.render(text_value, True, WHITE if rect == context_transfer_rect else RED)
                    screen.blit(label_surface, label_surface.get_rect(center=rect.center))

        elif room_state == "results":
            screen.fill((16, 20, 29))
            title = big.render("比賽結算", True, WHITE)
            screen.blit(title, title.get_rect(center=(VIEW_WIDTH // 2, 58)))
            subtitle = small.render("MATCH RESULTS", True, MUTED)
            screen.blit(subtitle, subtitle.get_rect(center=(VIEW_WIDTH // 2, 96)))
            podium_specs = [
                (0, pygame.Rect(VIEW_WIDTH // 2 - 150, 245, 300, 310), (190, 145, 50)),
                (1, pygame.Rect(VIEW_WIDTH // 2 - 475, 340, 280, 215), (125, 139, 158)),
                (2, pygame.Rect(VIEW_WIDTH // 2 + 195, 385, 280, 170), (160, 105, 74)),
            ]
            for rank_index, rect, color in podium_specs:
                if rank_index >= len(round_results):
                    continue
                result = round_results[rank_index]
                pygame.draw.rect(screen, color, rect, border_radius=12)
                pygame.draw.rect(screen, WHITE, rect, 2, border_radius=12)
                medal = big.render(str(rank_index + 1), True, (25, 29, 38))
                screen.blit(medal, medal.get_rect(center=(rect.centerx, rect.y + 48)))
                player_name = font.render(str(result.get("name", "Player")), True, (20, 24, 32))
                screen.blit(player_name, player_name.get_rect(center=(rect.centerx, rect.y + 100)))
                stats = small.render(f"{result.get('kills', 0)} K  /  {result.get('deaths', 0)} D", True, (20, 24, 32))
                screen.blit(stats, stats.get_rect(center=(rect.centerx, rect.y + 136)))
            if len(round_results) >= 4:
                fourth = round_results[3]
                ground_rect = pygame.Rect(VIEW_WIDTH // 2 - 180, 580, 360, 48)
                pygame.draw.rect(screen, (64, 70, 82), ground_rect, border_radius=8)
                fourth_text = small.render(f"第 4 名　{fourth.get('name', 'Player')}　{fourth.get('kills', 0)} K", True, WHITE)
                screen.blit(fourth_text, fourth_text.get_rect(center=ground_rect.center))
            if my_id == host_id:
                pygame.draw.rect(screen, (48, 105, 160), result_next_button, border_radius=10)
                btn_text = font.render("返回房間設定下一局", True, WHITE)
                screen.blit(btn_text, btn_text.get_rect(center=result_next_button.center))
            else:
                wait_text = font.render("等待房主設定下一局…", True, MUTED)
                screen.blit(wait_text, wait_text.get_rect(center=result_next_button.center))

        elif room_state == "connecting":
            screen.fill(BG)
            overlay = big.render("正在連線伺服器...", True, WHITE)
            screen.blit(overlay, overlay.get_rect(center=(VIEW_WIDTH // 2, VIEW_HEIGHT // 2 - 24)))
            if room_status_message:
                detail = small.render(room_status_message, True, YELLOW)
                screen.blit(detail, detail.get_rect(center=(VIEW_WIDTH // 2, VIEW_HEIGHT // 2 + 28)))

        else:
            # Stretch the complete 16:9 map to the viewport; no crop and no letterbox.
            if background_surface is not None:
                if background_surface.get_size() != (VIEW_WIDTH, VIEW_HEIGHT):
                    screen.blit(pygame.transform.smoothscale(background_surface, (VIEW_WIDTH, VIEW_HEIGHT)), (0, 0))
                else:
                    screen.blit(background_surface, (0, 0))
            else:
                screen.fill(BG)
            pygame.draw.rect(screen, (110, 125, 150), (0, 0, VIEW_WIDTH - 1, VIEW_HEIGHT - 1), max(2, VIEW_WIDTH // 640))
            scale = min(VIEW_WIDTH / world_width, VIEW_HEIGHT / world_height)
            player_r = max(5, int(round(player_radius * scale)))
            for item in powerups:
                sx, sy = world_to_screen(item["x"], item["y"], world_width, world_height)
                kind = item.get("kind")
                visual = POWERUP_VISUALS.get(kind)
                item_size = max(54, int(round(62 * min(1.15, VIEW_WIDTH / 1280.0))))
                item_r = item_size // 2
                if -item_r <= sx <= VIEW_WIDTH + item_r and -item_r <= sy <= VIEW_HEIGHT + item_r:
                    color = visual[0] if visual else (150, 190, 230)
                    icon = powerup_icons.get(kind)
                    if icon is not None:
                        # A faint ground shadow gives the illustrated 3D sprite depth
                        # without drawing a filled sphere behind it.
                        shadow = pygame.Surface((item_size + 12, max(10, item_size // 3)), pygame.SRCALPHA)
                        pygame.draw.ellipse(shadow, (0, 0, 0, 92), shadow.get_rect())
                        screen.blit(shadow, shadow.get_rect(center=(sx, sy + item_size // 3)))
                        icon_display = pygame.transform.smoothscale(icon, (item_size, item_size))
                        screen.blit(icon_display, icon_display.get_rect(center=(sx, sy)))
                    elif visual:
                        # Asset-missing fallback is a faceted crystal, never a plain ball.
                        pulse = 1 + int(2 * (0.5 + 0.5 * math.sin(time.monotonic() * 4.0)))
                        points = [
                            (sx, sy - item_r - pulse),
                            (sx + int(item_r * 0.72), sy - int(item_r * 0.20)),
                            (sx + int(item_r * 0.48), sy + int(item_r * 0.72)),
                            (sx, sy + item_r),
                            (sx - int(item_r * 0.48), sy + int(item_r * 0.72)),
                            (sx - int(item_r * 0.72), sy - int(item_r * 0.20)),
                        ]
                        pygame.draw.polygon(screen, color, points)
                        pygame.draw.polygon(screen, (245, 250, 255), points, max(1, int(2 * scale)))
                        pygame.draw.line(screen, (255, 255, 255), (sx, sy - item_r // 2),
                                         (sx, sy + item_r // 2), max(1, int(scale)))

            for b in bullets:
                sx, sy = world_to_screen(b["x"], b["y"], world_width, world_height)
                bullet_r = max(2, int(round(float(b.get("radius", 5)) * scale)))
                if -bullet_r <= sx <= VIEW_WIDTH + bullet_r and -bullet_r <= sy <= VIEW_HEIGHT + bullet_r:
                    bullet_color = RED if is_local_bullet(b, my_id) else YELLOW
                    pygame.draw.circle(screen, bullet_color, (sx, sy), bullet_r)

            for index, p in enumerate(players):
                if not p.get("in_game", True):
                    continue
                sx, sy = world_to_screen(p["x"], p["y"], world_width, world_height)
                if sx < -player_r * 3 or sx > VIEW_WIDTH + player_r * 3 or sy < -player_r * 3 or sy > VIEW_HEIGHT + player_r * 3:
                    continue
                color = PLAYER_COLORS[p.get("slot", index) % len(PLAYER_COLORS)]
                if not p.get("alive", True):
                    pygame.draw.circle(screen, (90, 90, 100), (sx, sy), player_r, max(1, int(2 * scale)))
                    continue
                if p.get("invulnerable", False):
                    # Draw the player body on an alpha surface during respawn protection.
                    pad = max(3, int(3 * scale))
                    diameter = player_r * 2 + pad * 2 + 2
                    player_layer = pygame.Surface((diameter, diameter), pygame.SRCALPHA)
                    center = (diameter // 2, diameter // 2)
                    pygame.draw.circle(player_layer, (*color, 105), center, player_r)
                    pygame.draw.circle(player_layer, (*WHITE, 165), center, player_r,
                                       max(1, int(2 * scale)))
                    if p["id"] == my_id:
                        pygame.draw.circle(player_layer, (*WHITE, 145), center,
                                           int(player_r * 1.28), max(1, int(2 * scale)))
                    screen.blit(player_layer, (sx - diameter // 2, sy - diameter // 2))
                else:
                    pygame.draw.circle(screen, color, (sx, sy), player_r)
                    pygame.draw.circle(screen, WHITE, (sx, sy), player_r, max(1, int(2 * scale)))
                    if p["id"] == my_id:
                        pygame.draw.circle(screen, WHITE, (sx, sy), int(player_r * 1.28), max(1, int(2 * scale)))
                bar_w, bar_h = max(16, int(44 * scale)), max(3, int(6 * scale))
                bar_y = sy - player_r - max(8, int(10 * scale))
                pygame.draw.rect(screen, (55, 60, 72), (sx - bar_w // 2, bar_y, bar_w, bar_h), border_radius=3)
                hp_width = max(0, int(bar_w * p["hp"] / 100))
                pygame.draw.rect(screen, GREEN if p["hp"] > 35 else RED,
                                 (sx - bar_w // 2, bar_y, hp_width, bar_h), border_radius=3)
                label = small.render(p["name"], True, WHITE)
                screen.blit(label, label.get_rect(center=(sx, sy + player_r + max(10, int(12 * scale)))))

            # Top-left HUD: measured render FPS on the first row, health directly below.
            hud_x, hud_y = 18, 18
            hud_w, hud_h = min(360, VIEW_WIDTH - 36), 108
            hud_layer = pygame.Surface((hud_w, hud_h), pygame.SRCALPHA)
            pygame.draw.rect(hud_layer, (8, 12, 19, 125), (0, 0, hud_w, hud_h), border_radius=10)
            screen.blit(hud_layer, (hud_x, hud_y))
            fps_label = f"FPS: {fps_display_value}" if fps_display_value > 0 else "FPS: --"
            screen.blit(small.render(fps_label, True, (170, 235, 190)), (hud_x + 14, hud_y + 7))
            screen.blit(font.render("血量", True, WHITE), (hud_x + 14, hud_y + 39))
            current_hp = max(0, int(own.get("hp", 0))) if own else 0
            maximum_hp = max(1, int(own.get("max_hp", 100))) if own else 100
            hp_ratio = max(0.0, min(1.0, current_hp / maximum_hp))
            hp_bar_x, hp_bar_y = hud_x + 82, hud_y + 45
            hp_bar_w, hp_bar_h = max(90, hud_w - 190), 22
            pygame.draw.rect(screen, (220, 225, 232), (hp_bar_x, hp_bar_y, hp_bar_w, hp_bar_h), 2, border_radius=3)
            fill_w = max(0, int((hp_bar_w - 4) * hp_ratio))
            if fill_w:
                hp_color = GREEN if hp_ratio > 0.35 else RED
                pygame.draw.rect(screen, hp_color,
                                 (hp_bar_x + 2, hp_bar_y + 2, fill_w, hp_bar_h - 4), border_radius=2)
            # Thin vertical marks give the bar the line/segment appearance from the sketch.
            for tick in range(1, 10):
                tx = hp_bar_x + int(hp_bar_w * tick / 10)
                pygame.draw.line(screen, (235, 239, 245), (tx, hp_bar_y + 3),
                                 (tx, hp_bar_y + hp_bar_h - 3), 1)
            hp_text = small.render(f"{current_hp}/{maximum_hp}", True, WHITE)
            screen.blit(hp_text, (hp_bar_x + hp_bar_w + 10, hp_bar_y + 2))
            # Active buffs form one acquisition-ordered row, centered at the bottom.
            # The whole group recenters whenever a buff is collected or expires.
            buff_items = []
            buff_now = time.monotonic()
            for kind in list(buff_order):
                expiry = buff_local_expiries.get(kind)
                if expiry is None:
                    buff_order.remove(kind)
                    continue
                seconds_left = max(0.0, expiry - buff_now)
                if seconds_left > 0.0:
                    buff_items.append((kind, seconds_left))
                else:
                    buff_local_expiries.pop(kind, None)
                    buff_order.remove(kind)

            # Recover gracefully if a state packet contains an active buff that
            # was not present in the local order list (for example after reconnect).
            for kind in POWERUP_ORDER:
                if kind in buff_local_expiries and kind not in buff_order:
                    buff_order.append(kind)
                    expiry = buff_local_expiries[kind]
                    seconds_left = max(0.0, expiry - buff_now)
                    if seconds_left > 0.0:
                        buff_items.append((kind, seconds_left))

            if buff_items:
                # A compact, transparent row: names and thin bars only.
                # Its small footprint keeps players visible when they move along the bottom edge.
                ui_scale = max(0.90, min(1.20, VIEW_WIDTH / 1280.0))
                item_w = int(round(130 * ui_scale))
                item_h = int(round(34 * ui_scale))
                item_gap = int(round(16 * ui_scale))
                total_w = len(buff_items) * item_w + (len(buff_items) - 1) * item_gap
                start_x = (VIEW_WIDTH - total_w) // 2
                item_y = VIEW_HEIGHT - item_h - int(round(10 * ui_scale))
                label_font = pygame.font.Font(
                    chinese_font, max(12, int(round(14 * ui_scale)))
                )
                for buff_index, (kind, seconds_left) in enumerate(buff_items):
                    color, label = POWERUP_VISUALS[kind]
                    item_x = start_x + buff_index * (item_w + item_gap)
                    icon = powerup_icons.get(kind)
                    ratio = max(0.0, min(1.0, seconds_left / BUFF_DURATION_SECONDS))
                    draw_powerup_buff_status(
                        screen,
                        (item_x, item_y, item_w, item_h),
                        color,
                        label,
                        icon,
                        ratio,
                        label_font,
                        ui_scale,
                    )
            # Connection status and focus hints are intentionally omitted from the HUD.

            # Top-right leaderboard, ordered by kills (then fewer deaths).
            ranked = sorted(players, key=lambda p: (-p.get("kills", 0), p.get("deaths", 0), p.get("name", "").casefold()))
            board_w = min(280, VIEW_WIDTH - 36)
            board_h = 64 + max(1, len(ranked)) * 25 + 30
            board_x, board_y = VIEW_WIDTH - board_w - 18, 18
            board_layer = pygame.Surface((board_w, board_h), pygame.SRCALPHA)
            pygame.draw.rect(board_layer, (8, 12, 19, 145), (0, 0, board_w, board_h), border_radius=10)
            screen.blit(board_layer, (board_x, board_y))
            screen.blit(font.render("排行榜", True, WHITE), (board_x + 14, board_y + 9))
            for i, p in enumerate(ranked[:4]):
                line_y = board_y + 42 + i * 25
                line_color = YELLOW if p.get("id") == my_id else WHITE
                # Keep a clear gap between the rank number and the player name.
                rank_surface = small.render(f"{i + 1}.", True, line_color)
                name_surface = small.render(str(p.get("name", "Player")), True, line_color)
                stats_surface = small.render(
                    f'{p.get("kills", 0)}K/{p.get("deaths", 0)}D', True, line_color
                )
                screen.blit(rank_surface, (board_x + 14, line_y))
                name_x = board_x + 43
                screen.blit(name_surface, (name_x, line_y))
                stats_x = name_x + name_surface.get_width() + 12
                if stats_x + stats_surface.get_width() > board_x + board_w - 10:
                    stats_x = board_x + board_w - stats_surface.get_width() - 10
                screen.blit(stats_surface, (stats_x, line_y))
            own_rank = next((i + 1 for i, p in enumerate(ranked) if p.get("id") == my_id), None)
            rank_text = f"目前排名：第 {own_rank} 名" if own_rank is not None else "目前排名：--"
            pygame.draw.line(screen, (170, 180, 195), (board_x + 12, board_y + board_h - 35),
                             (board_x + board_w - 12, board_y + board_h - 35), 1)
            screen.blit(small.render(rank_text, True, YELLOW), (board_x + 14, board_y + board_h - 27))

            if not has_focus and my_id and not settings_open:
                # Dim the arena while this window is not active, then show the
                # click-to-focus instruction prominently in the screen center.
                focus_dim = pygame.Surface((VIEW_WIDTH, VIEW_HEIGHT), pygame.SRCALPHA)
                focus_dim.fill((0, 0, 0, 125))
                screen.blit(focus_dim, (0, 0))
                prompt_text = font.render("點擊視窗取得控制權", True, WHITE)
                prompt_rect = prompt_text.get_rect(center=(VIEW_WIDTH // 2, VIEW_HEIGHT // 2))
                prompt_panel = prompt_rect.inflate(56, 34)
                prompt_layer = pygame.Surface(prompt_panel.size, pygame.SRCALPHA)
                pygame.draw.rect(prompt_layer, (8, 12, 19, 205),
                                 prompt_layer.get_rect(), border_radius=12)
                pygame.draw.rect(prompt_layer, (190, 200, 215, 150),
                                 prompt_layer.get_rect(), 1, border_radius=12)
                screen.blit(prompt_layer, prompt_panel)
                screen.blit(prompt_text, prompt_rect)

            if not my_id:
                overlay = big.render("CONNECTING...", True, WHITE)
                screen.blit(overlay, overlay.get_rect(center=(VIEW_WIDTH // 2, VIEW_HEIGHT // 2)))
            elif own is None:
                hint = small.render("正在同步玩家位置...", True, YELLOW)
                screen.blit(hint, hint.get_rect(center=(VIEW_WIDTH // 2, VIEW_HEIGHT - 28)))

        if settings_open:
            # Pause/settings panel: values below are staged and do not take effect until Save.
            dim = pygame.Surface((VIEW_WIDTH, VIEW_HEIGHT), pygame.SRCALPHA)
            dim.fill((0, 0, 0, 165))
            screen.blit(dim, (0, 0))
            pygame.draw.rect(screen, (25, 31, 44), settings_panel, border_radius=16)
            pygame.draw.rect(screen, (85, 105, 135), settings_panel, 2, border_radius=16)
            title = big.render("設定", True, WHITE)
            screen.blit(title, title.get_rect(center=(VIEW_WIDTH // 2, settings_panel.y + 43)))

            mouse_pos = pygame.mouse.get_pos()
            mode_caption = font.render("顯示模式", True, WHITE)
            resolution_caption = font.render("解析度", True, WHITE)
            fps_caption = font.render("FPS 上限", True, WHITE)
            screen.blit(mode_caption, mode_caption.get_rect(midleft=(settings_panel.x + 65, mode_button.centery)))
            screen.blit(resolution_caption, resolution_caption.get_rect(midleft=(settings_panel.x + 65, resolution_button.centery)))
            screen.blit(fps_caption, fps_caption.get_rect(midleft=(settings_panel.x + 65, fps_button.centery)))

            mode_value = pending_display_mode
            resolution_value = resolution_label(pending_resolution)
            for rect, label in ((mode_button, mode_value), (resolution_button, resolution_value)):
                hovered = rect.collidepoint(mouse_pos)
                pygame.draw.rect(screen, (65, 85, 115) if hovered else (43, 53, 72), rect, border_radius=8)
                pygame.draw.rect(screen, (125, 145, 175), rect, 1, border_radius=8)
                txt = font.render(label, True, WHITE)
                screen.blit(txt, txt.get_rect(center=rect.center))

            fps_hovered = fps_button.collidepoint(mouse_pos)
            pygame.draw.rect(
                screen,
                (65, 85, 115) if fps_hovered and not fps_custom_editing else (43, 53, 72),
                fps_button, border_radius=8
            )
            pygame.draw.rect(
                screen, (245, 205, 75) if fps_custom_editing else (125, 145, 175),
                fps_button, 2 if fps_custom_editing else 1, border_radius=8
            )
            if fps_custom_editing:
                if fps_custom_buffer:
                    custom_text = font.render(fps_custom_buffer, True, WHITE)
                    screen.blit(
                        custom_text,
                        (fps_button.x + 12, fps_button.centery - custom_text.get_height() // 2)
                    )
                caret_x = fps_button.x + 12 + font.size(
                    fps_custom_buffer[:fps_custom_caret_index]
                )[0]
                if (pygame.time.get_ticks() // 450) % 2 == 0:
                    pygame.draw.line(
                        screen, WHITE, (caret_x, fps_button.y + 10),
                        (caret_x, fps_button.bottom - 10), 2
                    )
                pygame.key.set_text_input_rect(
                    pygame.Rect(caret_x, fps_button.y + 8, 2, fps_button.height - 16)
                )
            else:
                fps_value = "無限制" if pending_fps_limit == 0 else f"{pending_fps_limit} FPS"
                fps_text = font.render(fps_value, True, WHITE)
                screen.blit(fps_text, fps_text.get_rect(center=fps_button.center))

            fps_hint = None
            if fps_custom_error:
                fps_hint = small.render(fps_custom_error, True, (255, 125, 125))
            elif fps_custom_editing:
                fps_hint = small.render("輸入 15–1000，按 Enter 套用，Esc 取消", True, MUTED)
            if fps_hint is not None:
                screen.blit(
                    fps_hint,
                    fps_hint.get_rect(center=(VIEW_WIDTH // 2, fps_button.bottom + 16))
                )

            key_hovered = key_controls_button.collidepoint(mouse_pos)
            pygame.draw.rect(
                screen, (65, 85, 115) if key_hovered else (43, 53, 72),
                key_controls_button, border_radius=8
            )
            pygame.draw.rect(screen, (125, 145, 175), key_controls_button, 1, border_radius=8)
            key_controls_text = small.render("按鍵控制", True, WHITE)
            screen.blit(key_controls_text, key_controls_text.get_rect(center=key_controls_button.center))

            change_color = (75, 115, 155) if change_server_button.collidepoint(mouse_pos) else (53, 83, 116)
            pygame.draw.rect(screen, change_color, change_server_button, border_radius=9)
            change_text = small.render("更改伺服器", True, WHITE)
            screen.blit(change_text, change_text.get_rect(center=change_server_button.center))

            conflicts = keybinding_conflicts(pending_key_bindings)
            save_hovered = save_button.collidepoint(mouse_pos)
            save_color = (
                (68, 74, 84) if conflicts
                else ((65, 145, 100) if save_hovered else (45, 112, 77))
            )
            cancel_color = (65, 125, 185) if cancel_button.collidepoint(mouse_pos) else (48, 95, 145)
            quit_color = (175, 65, 75) if quit_button.collidepoint(mouse_pos) else (135, 50, 60)
            pygame.draw.rect(screen, save_color, save_button, border_radius=9)
            pygame.draw.rect(screen, cancel_color, cancel_button, border_radius=9)
            pygame.draw.rect(screen, quit_color, quit_button, border_radius=9)
            save_text = small.render("儲存設定", True, WHITE)
            cancel_text = small.render("取消", True, WHITE)
            quit_text = small.render("離開遊戲", True, WHITE)
            screen.blit(save_text, save_text.get_rect(center=save_button.center))
            screen.blit(cancel_text, cancel_text.get_rect(center=cancel_button.center))
            screen.blit(quit_text, quit_text.get_rect(center=quit_button.center))

            if settings_error or conflicts:
                error_message = settings_error or "按鍵設定有衝突，請進入按鍵控制修正紅色欄位。"
                error_text = small.render(error_message, True, (255, 125, 125))
                screen.blit(
                    error_text,
                    error_text.get_rect(center=(VIEW_WIDTH // 2, save_button.top - 12))
                )

            # Dropdown options are drawn last; resolution list is restricted to five visible rows.
            if game_dropdown_open == "mode":
                for i, rect in enumerate(game_mode_options):
                    selected = DISPLAY_MODES[i] == pending_display_mode
                    hovered = rect.collidepoint(mouse_pos)
                    option_color = (
                        (245, 205, 75) if hovered
                        else ((57, 78, 103) if selected else (67, 82, 106))
                    )
                    pygame.draw.rect(screen, option_color, rect, border_radius=6)
                    txt = small.render(
                        DISPLAY_MODES[i], True,
                        (25, 29, 38) if hovered else WHITE
                    )
                    screen.blit(txt, txt.get_rect(center=rect.center))
            elif game_dropdown_open == "resolution":
                visible_resolutions = display_resolutions[pending_display_mode]
                for visible_index, rect in enumerate(game_resolution_options):
                    actual_index = resolution_scroll_index + visible_index
                    if actual_index >= len(visible_resolutions):
                        continue
                    size = visible_resolutions[actual_index]
                    selected = tuple(size) == tuple(pending_resolution)
                    hovered = rect.collidepoint(mouse_pos)
                    option_color = (
                        (245, 205, 75) if hovered
                        else ((57, 78, 103) if selected else (67, 82, 106))
                    )
                    pygame.draw.rect(screen, option_color, rect, border_radius=6)
                    txt = small.render(
                        resolution_label(size), True,
                        (25, 29, 38) if hovered else WHITE
                    )
                    screen.blit(txt, txt.get_rect(center=rect.center))
                if len(visible_resolutions) > 5:
                    scroll_label = small.render(
                        "滑鼠滾輪瀏覽　"
                        f"{resolution_scroll_index + 1}–{min(len(visible_resolutions), resolution_scroll_index + 5)} / {len(visible_resolutions)}",
                        True, MUTED
                    )
                    screen.blit(
                        scroll_label,
                        scroll_label.get_rect(midtop=(resolution_dropdown_rect.centerx, resolution_dropdown_rect.bottom + 4))
                    )
            elif game_dropdown_open == "fps":
                for i, rect in enumerate(game_fps_options):
                    label, option_value = FPS_DROPDOWN_OPTIONS[i]
                    hovered = rect.collidepoint(mouse_pos)
                    selected = (
                        pending_fps_limit not in FPS_PRESETS
                        if option_value is None else option_value == pending_fps_limit
                    )
                    option_color = (
                        (245, 205, 75) if hovered
                        else ((57, 78, 103) if selected else (67, 82, 106))
                    )
                    pygame.draw.rect(screen, option_color, rect, border_radius=6)
                    txt = small.render(label, True, (25, 29, 38) if hovered else WHITE)
                    screen.blit(txt, txt.get_rect(center=rect.center))

        if key_controls_open:
            overlay = pygame.Surface((VIEW_WIDTH, VIEW_HEIGHT), pygame.SRCALPHA)
            overlay.fill((0, 0, 0, 135))
            screen.blit(overlay, (0, 0))
            key_panel, key_slots, key_back_button = key_binding_dialog_rects(
                VIEW_WIDTH, VIEW_HEIGHT
            )
            pygame.draw.rect(screen, (25, 31, 44), key_panel, border_radius=14)
            pygame.draw.rect(screen, (95, 120, 155), key_panel, 1, border_radius=14)
            key_title = big.render("按鍵控制", True, WHITE)
            screen.blit(key_title, key_title.get_rect(center=(key_panel.centerx, key_panel.y + 42)))
            screen.blit(
                small.render("操作", True, MUTED),
                (key_panel.x + 35, key_panel.y + 82)
            )
            screen.blit(
                small.render("按鍵 1", True, MUTED),
                (key_panel.x + 245, key_panel.y + 82)
            )
            screen.blit(
                small.render("按鍵 2", True, MUTED),
                (key_panel.x + 425, key_panel.y + 82)
            )

            key_conflicts = keybinding_conflicts(pending_key_bindings)
            for action in KEY_ACTIONS:
                first_rect = key_slots[(action, 0)]
                action_label = font.render(KEY_ACTION_LABELS[action], True, WHITE)
                screen.blit(
                    action_label,
                    action_label.get_rect(midleft=(key_panel.x + 35, first_rect.centery))
                )
                for slot in range(2):
                    rect = key_slots[(action, slot)]
                    hovered = rect.collidepoint(mouse_pos)
                    is_capturing = key_capture_target == (action, slot)
                    in_conflict = (action, slot) in key_conflicts
                    if in_conflict:
                        fill_color = (145, 48, 58) if not hovered else (175, 58, 68)
                    elif is_capturing:
                        fill_color = (67, 91, 125)
                    else:
                        fill_color = (57, 70, 91) if hovered else (43, 53, 72)
                    pygame.draw.rect(screen, fill_color, rect, border_radius=7)
                    border_color = (255, 105, 115) if in_conflict else (125, 145, 175)
                    pygame.draw.rect(screen, border_color, rect, 1, border_radius=7)
                    binding = pending_key_bindings[action][slot]
                    label = "請輸入按鍵或滑鼠" if is_capturing else key_binding_label(binding)
                    text_color = WHITE
                    label_surface = small.render(label, True, text_color)
                    screen.blit(label_surface, label_surface.get_rect(center=rect.center))

            if key_conflicts:
                conflict_text = small.render(
                    "紅色欄位代表按鍵衝突；修正後才能儲存。",
                    True, (255, 135, 145)
                )
            else:
                conflict_text = small.render(
                    "左鍵點選欄位設定；右鍵點擊欄位移除按鍵。",
                    True, MUTED
                )
            screen.blit(
                conflict_text,
                conflict_text.get_rect(center=(key_panel.centerx, key_panel.bottom - 90))
            )
            back_hovered = key_back_button.collidepoint(mouse_pos)
            pygame.draw.rect(
                screen, (65, 125, 185) if back_hovered else (48, 95, 145),
                key_back_button, border_radius=8
            )
            back_text = small.render("返回設定", True, WHITE)
            screen.blit(back_text, back_text.get_rect(center=key_back_button.center))

        if display_preview_pending:
            seconds_left = max(
                0, int(math.ceil(display_preview_deadline - time.monotonic()))
            )
            draw_display_preview_dialog(
                screen, VIEW_WIDTH, VIEW_HEIGHT, display_mode, selected_resolution,
                seconds_left, font, small, pygame.mouse.get_pos()
            )

        if server_version_warning:
            warning_surface = small.render(server_version_warning, True, (255, 225, 165))
            warning_rect = warning_surface.get_rect(midtop=(VIEW_WIDTH // 2, 12)).inflate(20, 10)
            pygame.draw.rect(screen, (43, 31, 20), warning_rect, border_radius=8)
            pygame.draw.rect(screen, (190, 135, 65), warning_rect, 1, border_radius=8)
            screen.blit(warning_surface, warning_surface.get_rect(center=warning_rect.center))

        if unsaved_prompt_open:
            draw_unsaved_settings_dialog(
                screen, VIEW_WIDTH, VIEW_HEIGHT, font, small, pygame.mouse.get_pos()
            )

        pygame.display.flip()

    try:
        send(net, server, {"type": "leave", "id": my_id})
        time.sleep(0.03)
    except Exception:
        pass
    net.close()
    pygame.quit()
    if return_to_launcher_requested:
        if not request_launcher_return():
            print("無法通知目前的 Launcher 返回伺服器選單。")


if __name__ == "__main__":
    main()
