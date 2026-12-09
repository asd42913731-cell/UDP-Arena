import argparse
import hashlib
import hmac
import json
import math
import os
import random
import secrets
import socket
import time
import uuid

# World coordinates are independent from the client window size.
WORLD_WIDTH, WORLD_HEIGHT = 2560, 1440
MAX_PLAYERS = 4
SERVER_NAME = "UDP Arena Server"
SERVER_PASSWORD_SALT = b""
SERVER_PASSWORD_HASH = b""
SERVER_PORT = 5000
AUTH_ITERATIONS = 200_000
pending_auth = {}
TICK_RATE = 30

# Room / round state. The first player to join becomes the host.
room_state = "lobby"  # lobby, playing, results
host_id = None
room_settings = {"time_limit_min": None, "kill_limit": None}
round_started_at = 0.0
round_ends_at = 0.0
last_results = []
join_sequence = 0
PLAYER_SPEED = 260.0
PLAYER_RADIUS = 18
BULLET_SPEED = 560.0
BULLET_RADIUS = 5
BULLET_DAMAGE = 25
PLAYER_MAX_HP = 100
RESPAWN_SECONDS = 2.0
RESPAWN_INVULNERABILITY_SECONDS = 3.0
CLIENT_TIMEOUT = 12.0
MIN_SPAWN_DISTANCE = 170.0
VIEW_WIDTH, VIEW_HEIGHT = 2560, 1440

players = {}
bullets = []
sock = None


def send_packet(address, data):
    try:
        sock.sendto(json.dumps(data, separators=(",", ":")).encode("utf-8"), address)
    except (OSError, TypeError):
        pass


def clamp(value, low, high):
    return max(low, min(high, value))


def random_spawn(exclude_id=None):
    """Choose a fresh random world position, separated from other living players."""
    others = [p for pid, p in players.items()
              if pid != exclude_id and p["hp"] > 0 and p.get("in_game", True)]
    for _ in range(2000):
        x = random.uniform(PLAYER_RADIUS + 35, WORLD_WIDTH - PLAYER_RADIUS - 35)
        y = random.uniform(PLAYER_RADIUS + 35, WORLD_HEIGHT - PLAYER_RADIUS - 35)
        separated = True
        for p in others:
            dx, dy = abs(p["x"] - x), abs(p["y"] - y)
            # All players share one visible arena, so only enforce a modest
            # spawn separation rather than hiding players outside a camera view.
            if math.hypot(dx, dy) < MIN_SPAWN_DISTANCE:
                separated = False
                break
        if separated:
            return x, y
    # Fallback still remains inside the world if the map becomes crowded.
    return (random.uniform(PLAYER_RADIUS + 35, WORLD_WIDTH - PLAYER_RADIUS - 35),
            random.uniform(PLAYER_RADIUS + 35, WORLD_HEIGHT - PLAYER_RADIUS - 35))


def server_info():
    return {
        "type": "server_info",
        "server_name": SERVER_NAME,
        "players": len(players),
        "max_players": MAX_PLAYERS,
        "password_required": bool(SERVER_PASSWORD_HASH),
        "port": SERVER_PORT,
        "room_state": room_state,
        "host_present": bool(host_id and host_id in players),
    }


def send_welcome(address, pid):
    p = players[pid]
    send_packet(address, {
        "type": "welcome", "id": pid, "name": p["name"],
        "slot": p["slot"], "host_id": host_id,
        "width": WORLD_WIDTH, "height": WORLD_HEIGHT,
        "server_name": SERVER_NAME,
    })


def add_player(_requested_name, address, now):
    global host_id, join_sequence, room_state, room_settings, last_results, bullets
    if not players:
        # A newly created empty room always starts from the waiting room.
        room_state = "lobby"
        room_settings = {"time_limit_min": None, "kill_limit": None}
        last_results = []
        bullets = []
    if len(players) >= MAX_PLAYERS:
        send_packet(address, {"type": "error", "code": "room_full",
                              "message": f"房間已滿（最多 {MAX_PLAYERS} 人）"})
        return
    # A player name is based on join order until that player edits it in the room.
    used_slots = {q.get("slot") for q in players.values()}
    slot = next((i for i in range(MAX_PLAYERS) if i not in used_slots), 0)
    x, y = random_spawn()
    pid = uuid.uuid4().hex[:8]
    join_sequence += 1
    players[pid] = {
        "id": pid, "name": f"Player{slot + 1}", "address": address,
        "slot": slot, "join_sequence": join_sequence,
        "in_game": False,
        "x": float(x), "y": float(y), "hp": PLAYER_MAX_HP,
        "kills": 0, "deaths": 0, "last_seen": now,
        "respawn_at": 0.0,
        # Give late joiners the same brief spawn protection as a respawn.
        "invulnerable_until": (
            now + RESPAWN_INVULNERABILITY_SECONDS if room_state == "playing" else 0.0
        ),
        "input": {"up": False, "down": False, "left": False, "right": False,
                  "shoot": False, "aim": 0.0},
        "last_shot": 0.0,
    }
    if host_id is None or host_id not in players:
        host_id = pid
    print(f"[JOIN] {players[pid]['name']} ({pid}) at ({x:.0f}, {y:.0f}) from {address}; players={len(players)}")
    send_welcome(address, pid)


def transfer_host_if_needed():
    global host_id
    if host_id and host_id in players:
        return
    if players:
        next_host = min(players.values(), key=lambda p: p.get("join_sequence", 0))
        host_id = next_host["id"]
        print(f"[HOST] {next_host['name']} is now the room host")
    else:
        host_id = None


def remove_player(pid, reason="left"):
    global bullets, room_state, room_settings, last_results, round_ends_at
    p = players.pop(pid, None)
    if not p:
        return
    bullets = [b for b in bullets if b.get("owner") != pid]
    print(f"[LEAVE] {p['name']} ({pid}) {reason}; players={len(players)}")
    transfer_host_if_needed()
    if not players:
        # A room with no participants is available for a fresh host/session.
        room_state = "lobby"
        room_settings = {"time_limit_min": None, "kill_limit": None}
        last_results = []
        round_ends_at = 0.0
        bullets = []


def finish_round(now):
    global room_state, last_results, round_ends_at, bullets
    if room_state != "playing":
        return
    ranked = sorted(
        (p for p in players.values() if p.get("in_game", True)),
        key=lambda p: (-int(p.get("kills", 0)), int(p.get("deaths", 0)), p.get("join_sequence", 0))
    )
    last_results = [
        {"id": p["id"], "name": p["name"], "slot": p["slot"],
         "kills": int(p.get("kills", 0)), "deaths": int(p.get("deaths", 0))}
        for p in ranked
    ]
    room_state = "results"
    round_ends_at = now
    bullets = []
    for p in players.values():
        p["input"] = {"up": False, "down": False, "left": False, "right": False,
                       "shoot": False, "aim": 0.0}
    print("[ROUND] Finished: " + ", ".join(f"{i+1}.{p['name']}({p['kills']}K)" for i, p in enumerate(last_results)))


def snapshot(now=None):
    if now is None:
        now = time.monotonic()
    remaining = None
    if room_state == "playing" and room_settings.get("time_limit_min"):
        remaining = max(0.0, round_ends_at - now)
    return {
        "type": "state",
        "room_state": room_state,
        "host_id": host_id,
        "settings": dict(room_settings),
        "remaining_seconds": remaining,
        "results": list(last_results),
        "players": [
            {"id": p["id"], "name": p["name"], "x": round(p["x"], 1),
             "y": round(p["y"], 1), "hp": p["hp"], "kills": p["kills"],
             "deaths": p["deaths"], "max_hp": PLAYER_MAX_HP,
             "alive": p["hp"] > 0, "slot": p.get("slot", 0),
             "invulnerable": time.monotonic() < p.get("invulnerable_until", 0.0),
             "in_game": p.get("in_game", True),
             "join_sequence": p.get("join_sequence", 0)}
            for p in players.values()
        ],
        "bullets": ([{"x": round(b["x"], 1), "y": round(b["y"], 1)} for b in bullets]
                    if room_state == "playing" else []),
    }

def make_auth_challenge(address, name, now):
    pending = pending_auth.get(address)
    if pending and pending["expires"] > now:
        nonce = pending["nonce"]
    else:
        nonce = secrets.token_hex(32)
        pending_auth[address] = {"nonce": nonce, "expires": now + 30.0,
                                 "name": name}
    send_packet(address, {
        "type": "auth_challenge",
        "nonce": nonce,
        "salt": SERVER_PASSWORD_SALT.hex(),
        "iterations": AUTH_ITERATIONS,
        "server_name": SERVER_NAME,
    })


def verify_auth_proof(address, proof, now):
    pending = pending_auth.pop(address, None)
    if not pending or pending["expires"] < now or not SERVER_PASSWORD_HASH:
        return None
    expected = hmac.new(SERVER_PASSWORD_HASH, pending["nonce"].encode("ascii"),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(str(proof), expected):
        return None
    return pending["name"]


def handle_packet(data, address, now):
    global players, bullets, host_id, room_state, room_settings, round_started_at, round_ends_at, last_results
    kind = data.get("type")

    if kind == "query":
        send_packet(address, server_info())
        return

    if kind == "join":
        # UDP clients retry JOIN until WELCOME arrives; never create duplicate seats
        # for repeated packets from the same source endpoint.
        for pid, p in players.items():
            if p["address"] == address:
                p["last_seen"] = now
                send_welcome(address, pid)
                return
        if SERVER_PASSWORD_HASH:
            send_packet(address, {"type": "password_required", "message": "這個伺服器需要密碼。"})
            return
        add_player("", address, now)
        return

    if kind == "auth_start":
        # Password verification remains available even after a round has started.
        if not SERVER_PASSWORD_HASH:
            send_packet(address, {"type": "auth_not_required"})
            return
        make_auth_challenge(address, str(data.get("name", ""))[:16], now)
        return

    if kind in ("auth_check", "join_auth"):
        for pid, p in players.items():
            if p["address"] == address:
                if kind == "join_auth":
                    p["last_seen"] = now
                    send_welcome(address, pid)
                else:
                    send_packet(address, {"type": "auth_ok"})
                return
        requested_name = verify_auth_proof(address, data.get("proof", ""), now)
        if requested_name is None:
            send_packet(address, {"type": "error", "code": "wrong_password",
                                  "message": "伺服器密碼錯誤，或驗證已逾時。"})
            return
        if kind == "auth_check":
            send_packet(address, {"type": "auth_ok"})
        else:
            # Joining is allowed in the lobby, during a live round, and on the
            # results screen. A live-round joiner starts with zero kills/deaths
            # and joins the existing timer/rules without restarting the round.
            add_player(requested_name, address, now)
        return

    pid = data.get("id")
    p = players.get(pid)
    if not p or p["address"] != address:
        return
    p["last_seen"] = now

    if kind in ("heartbeat", "room_ping"):
        return

    if kind == "leave":
        remove_player(pid, "left")
        return

    if kind == "name_update":
        value = " ".join(str(data.get("name", "")).split())[:16]
        if value:
            p["name"] = value
        return

    if kind == "join_game":
        # A late entrant confirms from the room before becoming part of this
        # round. Do not restart the timer or reset anybody else's score.
        if room_state != "playing" or p.get("in_game", True):
            return
        requested_name = " ".join(str(data.get("name", "")).split())[:16]
        if requested_name:
            p["name"] = requested_name
        p["in_game"] = True
        p["hp"] = PLAYER_MAX_HP
        p["kills"] = 0
        p["deaths"] = 0
        p["respawn_at"] = 0.0
        p["invulnerable_until"] = now + RESPAWN_INVULNERABILITY_SECONDS
        p["x"], p["y"] = random_spawn(exclude_id=pid)
        p["input"] = {"up": False, "down": False, "left": False, "right": False,
                      "shoot": False, "aim": 0.0}
        p["last_shot"] = 0.0
        print(f"[JOIN-GAME] {p['name']} entered the active match")
        return

    if kind == "set_settings":
        if pid != host_id or room_state not in ("lobby", "results"):
            return
        time_value = data.get("time_limit_min")
        kill_value = data.get("kill_limit")
        if time_value not in (None, 1, 3, 5):
            return
        if kill_value not in (None, 3, 5, 10):
            return
        room_settings = {"time_limit_min": time_value, "kill_limit": kill_value}
        return

    if kind == "start_game":
        if pid != host_id or room_state != "lobby" or not players:
            return
        time_limit = room_settings.get("time_limit_min")
        kill_limit = room_settings.get("kill_limit")
        if time_limit is None and kill_limit is None:
            send_packet(address, {"type": "error", "code": "missing_round_rule",
                                  "message": "請至少選擇一個時間或擊殺結束條件。"})
            return
        room_state = "playing"
        round_started_at = now
        round_ends_at = now + (int(time_limit) * 60 if time_limit else 0)
        bullets = []
        last_results = []
        for player in players.values():
            player["in_game"] = True
            player["hp"] = PLAYER_MAX_HP
            player["kills"] = 0
            player["deaths"] = 0
            player["respawn_at"] = 0.0
            player["invulnerable_until"] = 0.0
            player["x"], player["y"] = random_spawn(exclude_id=player["id"])
            player["input"] = {"up": False, "down": False, "left": False, "right": False,
                                "shoot": False, "aim": 0.0}
        print(f"[ROUND] Started by {p['name']}; time={time_limit}, kills={kill_limit}")
        return

    if kind == "next_round":
        if pid == host_id and room_state == "results":
            room_state = "lobby"
            bullets = []
        return

    if kind == "set_host":
        if pid != host_id or room_state not in ("lobby", "results"):
            return
        target_id = str(data.get("target_id", ""))
        if target_id in players and target_id != pid:
            host_id = target_id
            print(f"[HOST] {players[target_id]['name']} is now the room host")
        return

    if kind == "kick_player":
        if pid != host_id or room_state not in ("lobby", "results"):
            return
        target_id = str(data.get("target_id", ""))
        target = players.get(target_id)
        if target and target_id != host_id:
            send_packet(target["address"], {"type": "kicked", "message": "你已被房主移出房間。"})
            remove_player(target_id, "was kicked")
        return

    if kind == "input" and room_state == "playing" and p.get("in_game", True):
        inp = data.get("keys", {})
        p["input"] = {
            "up": bool(inp.get("up")), "down": bool(inp.get("down")),
            "left": bool(inp.get("left")), "right": bool(inp.get("right")),
            "shoot": bool(inp.get("shoot")),
            "aim": float(data.get("aim", 0.0))
        }


def update_game(dt, now):
    global bullets
    if room_state != "playing":
        return

    for pid, p in list(players.items()):
        if not p.get("in_game", True):
            continue
        if p["hp"] <= 0:
            if now >= p["respawn_at"]:
                p["hp"] = PLAYER_MAX_HP
                p["x"], p["y"] = random_spawn(exclude_id=pid)
                p["invulnerable_until"] = now + RESPAWN_INVULNERABILITY_SECONDS
            continue

        inp = p["input"]
        dx = float(inp["right"]) - float(inp["left"])
        dy = float(inp["down"]) - float(inp["up"])
        length = math.hypot(dx, dy)
        if length:
            dx, dy = dx / length, dy / length
            p["x"] = clamp(p["x"] + dx * PLAYER_SPEED * dt, PLAYER_RADIUS,
                           WORLD_WIDTH - PLAYER_RADIUS)
            p["y"] = clamp(p["y"] + dy * PLAYER_SPEED * dt, PLAYER_RADIUS,
                           WORLD_HEIGHT - PLAYER_RADIUS)

        if inp["shoot"] and now - p["last_shot"] >= 0.28:
            angle = inp["aim"]
            bullets.append({
                "x": p["x"] + math.cos(angle) * 25,
                "y": p["y"] + math.sin(angle) * 25,
                "vx": math.cos(angle) * BULLET_SPEED,
                "vy": math.sin(angle) * BULLET_SPEED,
                "owner": pid
            })
            p["last_shot"] = now

    alive_bullets = []
    for b in bullets:
        b["x"] += b["vx"] * dt
        b["y"] += b["vy"] * dt
        if (b["x"] < 0 or b["x"] > WORLD_WIDTH
                or b["y"] < 0 or b["y"] > WORLD_HEIGHT):
            continue
        hit = False
        for pid, p in players.items():
            if pid == b["owner"] or p["hp"] <= 0 or not p.get("in_game", True):
                continue
            if math.hypot(p["x"] - b["x"], p["y"] - b["y"]) <= PLAYER_RADIUS + BULLET_RADIUS:
                if now < p.get("invulnerable_until", 0.0):
                    hit = True
                    break
                p["hp"] = max(0, p["hp"] - BULLET_DAMAGE)
                hit = True
                if p["hp"] == 0:
                    p["deaths"] += 1
                    killer = players.get(b["owner"])
                    if killer:
                        killer["kills"] += 1
                    p["respawn_at"] = now + RESPAWN_SECONDS
                    print(f"[KO] {p['name']} was eliminated")
                break
        if not hit:
            alive_bullets.append(b)
    bullets = alive_bullets

    kill_limit = room_settings.get("kill_limit")
    if kill_limit and any(
        int(p.get("kills", 0)) >= int(kill_limit)
        for p in players.values() if p.get("in_game", True)
    ):
        finish_round(now)
        return
    time_limit = room_settings.get("time_limit_min")
    if time_limit and now >= round_ends_at:
        finish_round(now)


def main():
    global sock, MAX_PLAYERS, SERVER_NAME, SERVER_PASSWORD_SALT, SERVER_PASSWORD_HASH, SERVER_PORT
    global room_state, host_id, room_settings, round_started_at, round_ends_at, last_results
    parser = argparse.ArgumentParser(description="UDP Arena Battle server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--name", default=os.environ.get("UDP_ARENA_SERVER_NAME", "UDP Arena Server"))
    parser.add_argument("--max-players", type=int,
                        default=int(os.environ.get("UDP_ARENA_MAX_PLAYERS", "4")))
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if not 2 <= args.max_players <= 4:
        parser.error("--max-players must be between 2 and 4")

    SERVER_PORT = args.port
    MAX_PLAYERS = args.max_players
    SERVER_NAME = (str(args.name).strip()[:32] or "UDP Arena Server")
    password = os.environ.get("UDP_ARENA_SERVER_PASSWORD", "")
    if password:
        SERVER_PASSWORD_SALT = secrets.token_bytes(16)
        SERVER_PASSWORD_HASH = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), SERVER_PASSWORD_SALT,
            AUTH_ITERATIONS, dklen=32
        )
        password_state = "Password protected"
    else:
        SERVER_PASSWORD_SALT = b""
        SERVER_PASSWORD_HASH = b""
        password_state = "Open server (no password)"

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind((args.host, args.port))
    except OSError as exc:
        print(f"Unable to bind UDP {args.host}:{args.port}: {exc}")
        raise
    sock.setblocking(False)
    print("=" * 54)
    print(f"UDP Arena server: {SERVER_NAME}")
    print(f"Listening on {args.host}:{args.port} (UDP)")
    print(f"World size: {WORLD_WIDTH} x {WORLD_HEIGHT} | Max players: {MAX_PLAYERS}")
    print(password_state)
    print("Press Ctrl+C to stop.")
    print("=" * 54)

    tick = 1.0 / TICK_RATE
    previous = time.monotonic()
    accumulator = 0.0
    try:
        while True:
            now = time.monotonic()
            dt = min(now - previous, 0.1)
            previous = now
            accumulator += dt
            while True:
                try:
                    raw, address = sock.recvfrom(4096)
                except BlockingIOError:
                    break
                except ConnectionResetError:
                    continue
                try:
                    data = json.loads(raw.decode("utf-8"))
                    if isinstance(data, dict):
                        handle_packet(data, address, now)
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
                    continue
            for address, pending in list(pending_auth.items()):
                if now > pending["expires"]:
                    pending_auth.pop(address, None)
            for pid, p in list(players.items()):
                if now - p["last_seen"] > CLIENT_TIMEOUT:
                    remove_player(pid, "timed out")
            while accumulator >= tick:
                update_game(tick, now)
                accumulator -= tick
            if players:
                state = snapshot(now)
                for p in list(players.values()):
                    send_packet(p["address"], state)
            time.sleep(0.002)
    except KeyboardInterrupt:
        print("\nServer stopped.")
    finally:
        sock.close()


if __name__ == "__main__":
    main()
