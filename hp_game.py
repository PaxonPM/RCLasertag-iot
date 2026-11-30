"""Laser Battle Bots – User Stories 9 and 10 (2 Raspberry Pi + Sense HAT).

Player 1 is the host and owns the shared game state.
Player 2 connects to Player 1 over TCP. Both displays and joysticks work.

Player 1 (192.168.14.51):
    python3 hp_game.py --player 1
Player 2 (192.168.14.53):
    python3 hp_game.py --player 2 --peer 192.168.14.51

Send live HP to the website (only Player 1 talks to the API):
    python3 hp_game.py --player 1 --api http://<API-PC-IP>:5187/api

Any joystick press (middle / up / down / left / right):
    Lobby: READY (both must ready up)
    Playing: shoot other player (-1 HP on opponent)
    After WINNER/LOSER finishes scrolling: READY for the next match

Optional hardware diagnostic:
    python3 hp_game.py --joystick-test

The host sends countdown timing, so both clients show 3, 2, 1, GO
using an estimated clock offset (no synchronized wall clocks needed).
Requires sense_hat on the Raspberry Pi; pure game/network logic is testable on PCs.
"""

import argparse
import json
import math
import queue
import socket
import socketserver
import threading
import time
import urllib.error
import urllib.request
import uuid

MAX_HP = 10
PORT = 5005
ANNOUNCE_SECONDS = 5.0    # Allow each READY message to scroll fully before countdown
COUNTDOWN_SECONDS = 3.0
GO_DISPLAY_SECONDS = 0.9
RESULT_SECONDS = 3.2      # Enough time for WINNER/LOSER to scroll once
POLL_SECONDS = 0.20
DEBOUNCE_SECONDS = 0.30
API_HEARTBEAT_SECONDS = 1.0  # Resend unchanged state, so a new web match picks it up
API_TIMEOUT_SECONDS = 1.0

DIGITS = {
    "0": ("111", "101", "101", "101", "111"),
    "1": ("010", "110", "010", "010", "111"),
    "2": ("111", "001", "111", "100", "111"),
    "3": ("111", "001", "111", "001", "111"),
    "4": ("101", "101", "111", "001", "001"),
    "5": ("111", "100", "111", "001", "111"),
    "6": ("111", "100", "111", "101", "111"),
    "7": ("111", "001", "010", "010", "010"),
    "8": ("111", "101", "111", "101", "111"),
    "9": ("111", "101", "111", "001", "111"),
}

# Compact 3x5 font: custom, non-blocking scroll on the Sense HAT.
# This allows joystick presses and countdown transitions even while text scrolls.
FONT = {
    " ": ("000",) * 5,
    "A": ("010", "101", "111", "101", "101"),
    "B": ("110", "101", "110", "101", "110"),
    "C": ("011", "100", "100", "100", "011"),
    "D": ("110", "101", "101", "101", "110"),
    "E": ("111", "100", "110", "100", "111"),
    "F": ("111", "100", "110", "100", "100"),
    "G": ("011", "100", "101", "101", "011"),
    "H": ("101", "101", "111", "101", "101"),
    "I": ("111", "010", "010", "010", "111"),
    "J": ("001", "001", "001", "101", "010"),
    "K": ("101", "101", "110", "101", "101"),
    "L": ("100", "100", "100", "100", "111"),
    "M": ("101", "111", "111", "101", "101"),
    "N": ("101", "111", "111", "111", "101"),
    "O": ("010", "101", "101", "101", "010"),
    "P": ("110", "101", "110", "100", "100"),
    "Q": ("010", "101", "101", "011", "001"),
    "R": ("110", "101", "110", "101", "101"),
    "S": ("011", "100", "010", "001", "110"),
    "T": ("111", "010", "010", "010", "010"),
    "U": ("101", "101", "101", "101", "111"),
    "V": ("101", "101", "101", "101", "010"),
    "W": ("101", "101", "111", "111", "101"),
    "X": ("101", "101", "010", "101", "101"),
    "Y": ("101", "101", "010", "010", "010"),
    "Z": ("111", "001", "010", "100", "111"),
    "!": ("010", "010", "010", "000", "010"),
    ":": ("000", "010", "000", "010", "000"),
    "-": ("000", "000", "111", "000", "000"),
}
FONT.update(DIGITS)


class GameState:
    """Authoritative, thread-safe match: Player 1 owns this object."""

    def __init__(self, clock=None):
        self.clock = clock or time.monotonic
        self._lock = threading.Lock()
        self.round_id = 1
        self.phase = "LOBBY"      # LOBBY / COUNTDOWN / PLAYING / RESULT / REMATCH
        self.ready = {1: False, 2: False}
        self.hp = {1: MAX_HP, 2: MAX_HP}
        self.winner = None
        self.start_at = None   # host's monotonic clock, GO happens here
        self.play_started_at = None
        self.result_at = None
        self.seen_shots = set()

    def _advance(self, now):
        if self.phase == "COUNTDOWN" and now >= self.start_at:
            self.phase = "PLAYING"
            self.play_started_at = self.start_at
            print(f"GO! Round {self.round_id} has started.", flush=True)
        elif self.phase == "RESULT" and now >= self.result_at + RESULT_SECONDS:
            self.phase = "REMATCH"
            print("PRESS BUTTON TO PLAY AGAIN", flush=True)

    def _snapshot(self, now):
        return {
            "round": self.round_id,
            "phase": self.phase,
            "ready": {"1": self.ready[1], "2": self.ready[2]},
            "hp": {"1": self.hp[1], "2": self.hp[2]},
            "winner": self.winner,
            "start_at": self.start_at,
            "play_started_at": self.play_started_at,
            "result_at": self.result_at,
            "server_time": now,
        }

    def handle(self, request):
        """Atomically handle READY, HIT or STATUS; return one snapshot.

        Sending the same HIT id twice never deducts HP twice.
        A HIT can only be processed for the current round while PLAYING.
        """
        with self._lock:
            now = self.clock()
            self._advance(now)
            action = request.get("action")
            player = request.get("player")
            if type(player) is not int or player not in (1, 2):
                return self._snapshot(now)

            if action == "READY" and self.phase in ("LOBBY", "REMATCH"):
                if not self.ready[player]:
                    self.ready[player] = True
                    print(f"PLAYER {player} READY", flush=True)
                if self.ready[1] and self.ready[2]:
                    if self.phase == "REMATCH":
                        self.round_id += 1
                    self.phase = "COUNTDOWN"
                    self.hp = {1: MAX_HP, 2: MAX_HP}
                    self.winner = None
                    self.play_started_at = None
                    self.result_at = None
                    self.seen_shots.clear()
                    self.start_at = now + ANNOUNCE_SECONDS + COUNTDOWN_SECONDS
                    print("BOTH PLAYERS READY. Starting countdown...", flush=True)

            elif action == "HIT" and self.phase == "PLAYING":
                if request.get("round") == self.round_id:
                    shot_id = request.get("shot_id")
                    if isinstance(shot_id, str) and 0 < len(shot_id) <= 64:
                        key = (player, shot_id)
                        if key not in self.seen_shots:
                            self.seen_shots.add(key)
                            other = 3 - player
                            self.hp[other] = max(0, self.hp[other] - 1)
                            print(f"PLAYER {other} HIT! HP: {self.hp[other]}/{MAX_HP}", flush=True)
                            if self.hp[other] == 0:
                                self.phase = "RESULT"
                                self.result_at = now
                                self.winner = player
                                self.ready = {1: False, 2: False}
                                print(f"PLAYER {player}: WINNER. PLAYER {other}: LOSER.", flush=True)
            return self._snapshot(now)


class GameTCPHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(2)
        try:
            packet = self.rfile.readline(1025)
            if not packet or len(packet) > 1024:
                return
            request = json.loads(packet.decode("utf-8"))
            if not isinstance(request, dict):
                return
            response = self.server.game.handle(request)
            self.wfile.write((json.dumps(response) + "\n").encode("utf-8"))
            self.wfile.flush()
        except (OSError, ValueError, UnicodeError):
            return


class GameServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def request_host(host_ip, port, payload, timeout=1.2):
    """Call the host and estimate the host monotonic clock offset.

    (start + end)/2 corrects for roughly half the network travel time.
    Accurate on the same local LAN when network latency is small.
    """
    started = time.monotonic()
    with socket.create_connection((host_ip, port), timeout=timeout) as conn:
        conn.settimeout(timeout)
        conn.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        data = bytearray()
        while b"\n" not in data and len(data) < 4096:
            chunk = conn.recv(4096 - len(data))
            if not chunk:
                break
            data.extend(chunk)
    finished = time.monotonic()
    if b"\n" not in data:
        raise OSError("No complete response from host")
    state = json.loads(data.split(b"\n", 1)[0].decode("utf-8"))
    if not isinstance(state, dict) or "server_time" not in state:
        raise ValueError("Invalid host response")
    offset = state["server_time"] - (started + finished) / 2
    return state, offset, finished - started


class Link:
    """Network interface. No network round trips are needed for Player 1."""

    def __init__(self, game, player, peer=None, port=PORT):
        self.game = game
        self.player = player
        self.peer = peer
        self.port = port
        self.last_state = None
        self.offset = 0.0
        self.best_rtt = float("inf")
        self.last_contact = None
        self.last_error = None

    def send(self, action, shot_id=None, round_id=None):
        command = {"action": action, "player": self.player}
        if action == "HIT":
            command.update({"shot_id": shot_id, "round": round_id})

        if self.player == 1:
            state = self.game.handle(command)
            self.last_contact = time.monotonic()
            self.last_state = state
            return state

        # READY is idempotent and HIT is deduplicated with shot_id,
        # so a retry after an uncertain response cannot produce a second hit.
        for attempt in range(2 if action in ("READY", "HIT") else 1):
            try:
                state, offset, rtt = request_host(self.peer, self.port, command)
                if rtt <= self.best_rtt:
                    self.offset, self.best_rtt = offset, rtt
                self.last_state = state
                self.last_contact = time.monotonic()
                self.last_error = None
                return state
            except (OSError, ValueError, UnicodeError) as exc:
                self.last_error = str(exc)
                if attempt == 0 and action in ("READY", "HIT"):
                    time.sleep(0.10)
        return None

    def get_state(self):
        if self.player == 1:
            return self.send("STATUS")
        return self.send("STATUS")

    def host_time(self):
        return time.monotonic() + self.offset



class ApiReporter:
    """Sends the host's game state to RCLasertag-api (POST /matches/active/state).

    Runs on its own thread: a slow or offline API can never block the game.
    Only the newest state is kept, so the API never receives an old HP value
    after a newer one. Unchanged state is resent every API_HEARTBEAT_SECONDS.
    """

    def __init__(self, api_url, post=None):
        self.url = api_url.rstrip("/") + "/matches/active/state"
        self.post = post or self._post_json
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._latest = None
        self._last_sent = None
        self._next_heartbeat = 0.0
        self.online = None   # None = unknown, True/False = last result
        self._thread = threading.Thread(target=self._loop, daemon=True)

    @staticmethod
    def to_payload(state):
        return {
            "round": state["round"],
            "phase": state["phase"],
            "hp1": state["hp"]["1"],
            "hp2": state["hp"]["2"],
            "winner": state["winner"],
            "maxHp": MAX_HP,
        }

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout=API_TIMEOUT_SECONDS + 0.5)

    def update(self, state):
        payload = self.to_payload(state)
        with self._lock:
            self._latest = payload
        if payload != self._last_sent:
            self._wake.set()

    def _post_json(self, url, payload):
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=API_TIMEOUT_SECONDS) as resp:
                return resp.status
        except urllib.error.HTTPError as error:
            return error.code   # 404 = no active match on the website; that is fine

    def send_once(self, now=None):
        """Send the newest state if it changed or the heartbeat is due."""
        now = time.monotonic() if now is None else now
        with self._lock:
            payload = self._latest
        if payload is None:
            return False
        if payload == self._last_sent and now < self._next_heartbeat:
            return False
        try:
            self.post(self.url, payload)
            if self.online is not True:
                print("API CONNECTED - LIVE HP IS SENT TO THE WEBSITE.", flush=True)
            self.online = True
            self._last_sent = payload
        except (OSError, ValueError) as error:
            if self.online is not False:
                print(f"API NOT REACHABLE ({error}). THE GAME CONTINUES.", flush=True)
            self.online = False
        self._next_heartbeat = now + API_HEARTBEAT_SECONDS
        return True

    def _loop(self):
        while not self._stop.is_set():
            self.send_once()
            self._wake.wait(0.25)
            self._wake.clear()


def digit_pixels(number, color):
    """Render integer 0..10 in the same fixed 3x5 font as the original code."""
    pixels = [(0, 0, 0)] * 64
    digits = str(number)
    width = 4 * len(digits) - 1
    start_x = (8 - width) // 2
    for index, digit in enumerate(digits):
        for y, row in enumerate(DIGITS[digit]):
            for x, bit in enumerate(row):
                if bit == "1":
                    pixels[(y + 1) * 8 + start_x + index * 4 + x] = color
    return pixels


def text_columns(text):
    """8 blank columns + text glyph columns + 8 blank columns for scrolling."""
    cols = [[0] * 5 for _ in range(8)]
    for char in text.upper():
        glyph = FONT.get(char, FONT[" "])
        for x in range(3):
            cols.append([int(glyph[y][x]) for y in range(5)])
        cols.append([0] * 5)
    cols.extend([[0] * 5 for _ in range(8)])
    return cols


def text_pixels(text, color, position=0):
    """Display up to 2 glyphs or an arbitrary scrolling substring."""
    columns = text_columns(text)
    pixels = [(0, 0, 0)] * 64
    for x in range(8):
        idx = position + x
        if 0 <= idx < len(columns):
            for y, on in enumerate(columns[idx]):
                if on:
                    pixels[(y + 1) * 8 + x] = color
    return pixels


def centered_text_pixels(text, color):
    """A 2-character text fits in a 3x5 font (e.g. GO)."""
    pixels = [(0, 0, 0)] * 64
    start = (8 - (4 * len(text) - 1)) // 2
    for index, char in enumerate(text):
        glyph = FONT[char]
        for y, row in enumerate(glyph):
            for x, bit in enumerate(row):
                if bit == "1":
                    pixels[(y + 1) * 8 + start + index * 4 + x] = color
    return pixels


class MatrixDisplay:
    """Nonblocking LED matrix output: redraw only when its frame changes."""

    def __init__(self, sense):
        self.sense = sense
        self.last_frame = None
        self.text = None
        self.scroll_started = None

    def scroll(self, text, color, now, once=False):
        token = (text, color, once)
        if token != self.text:
            self.text = token
            self.scroll_started = now
        cols = text_columns(text)
        elapsed_frames = max(0, int((now - self.scroll_started) / 0.07))
        if once:
            position = min(elapsed_frames, len(cols) - 8)
        else:
            position = elapsed_frames % (len(cols) - 7)
        return text_pixels(text, color, position)

    def render(self, state, host_now, local_player):
        phase = state["phase"]
        ready = state["ready"]
        enemy = 3 - local_player
        my_ready = ready[str(local_player)]
        enemy_ready = ready[str(enemy)]
        now = time.monotonic()
        cyan = (0, 180, 255)
        green = (0, 255, 0)
        red = (255, 0, 0)

        if phase == "LOBBY":
            if my_ready:
                pixels = self.scroll(f"PLAYER {local_player} READY", green, now)
            else:
                pixels = self.scroll("NOT READY PRESS BUTTON TO READY UP", red, now)

        elif phase == "COUNTDOWN":
            remaining = state["start_at"] - host_now
            if remaining > COUNTDOWN_SECONDS:
                pixels = self.scroll("PLAYER 1 READY PLAYER 2 READY", green, now)
            else:
                self.text = None
                countdown = max(1, math.ceil(max(0.0, remaining)))
                pixels = digit_pixels(countdown, (255, 180, 0))

        elif phase == "PLAYING":
            self.text = None
            if host_now - state["play_started_at"] < GO_DISPLAY_SECONDS:
                pixels = centered_text_pixels("GO", green)
            else:
                hp = state["hp"][str(local_player)]
                colour = green if hp > 5 else (255, 160, 0) if hp > 2 else red
                pixels = digit_pixels(hp, colour)

        elif phase == "RESULT":
            result = "WINNER" if state["winner"] == local_player else "LOSER"
            colour = green if state["winner"] == local_player else red
            # Use server time so both Pi's show the full result phase,
            # but keep scrolling nonblocking so joystick events are processed.
            pixels = self.scroll(result, colour, now, once=True)

        elif phase == "REMATCH":
            if my_ready:
                pixels = self.scroll(f"PLAYER {local_player} READY", green, now)
            else:
                pixels = self.scroll("PRESS BUTTON TO PLAY AGAIN", (255, 180, 0), now)
        else:
            pixels = [(0, 0, 0)] * 64

        if pixels != self.last_frame:
            self.sense.set_pixels(pixels)
            self.last_frame = pixels


class EventPrinter:
    """Print changes only; no continuous terminal spam during status polling."""

    def __init__(self):
        self.last = None

    def update(self, state, local_player):
        sample = (state["round"], state["phase"],
                  state["ready"]["1"], state["ready"]["2"],
                  state["hp"]["1"], state["hp"]["2"], state["winner"])
        if sample == self.last:
            return
        prev = self.last
        if prev is None:
            print("PRESS BUTTON TO READY UP", flush=True)
        if prev is None or sample[2:4] != prev[2:4]:
            for p in (1, 2):
                if state["ready"][str(p)]:
                    print(f"PLAYER {p} READY", flush=True)
        if prev is None or sample[1] != prev[1] or sample[0] != prev[0]:
            if state["phase"] == "COUNTDOWN":
                print("BOTH PLAYERS READY. COUNTDOWN: 3, 2, 1, GO!", flush=True)
            elif state["phase"] == "PLAYING":
                print("GO! SHOOT WITH THE JOYSTICK BUTTON.", flush=True)
            elif state["phase"] == "RESULT":
                result = "WINNER" if state["winner"] == local_player else "LOSER"
                print(f"{result} - PLAYER {state['winner']} WINS!", flush=True)
            elif state["phase"] == "REMATCH":
                print("PRESS BUTTON TO PLAY AGAIN", flush=True)
        if prev is None or (sample[4], sample[5]) != (prev[4], prev[5]):
            print(f"PLAYER 1 HP: {state['hp']['1']}/{MAX_HP} | "
                  f"PLAYER 2 HP: {state['hp']['2']}/{MAX_HP}", flush=True)
        self.last = sample


def joystick_is_pressed(event):
    """Sense HAT button or joystick direction pressed (not held/released).

    All five joystick directions work as the action button, so a sideways
    nudge also works when the physical center button is hard to press.
    A short debounce in the main loop prevents rapid repeat shots.
    """
    return (getattr(event, "action", None) == "pressed" and
            getattr(event, "direction", None) in
            ("middle", "up", "down", "left", "right"))


def run_joystick_test(sense):
    """Hardware-only diagnostic: no second Pi or network required."""
    sense.clear(255, 0, 0)
    sense.stick.get_events()  # Discard presses left from an earlier process.
    print("JOYSTICK TEST - PRESS THE SMALL METAL JOYSTICK", flush=True)
    print("RED = waiting, GREEN = center press, ORANGE = direction press", flush=True)
    try:
        while True:
            for event in sense.stick.get_events():
                print(f"JOYSTICK: {event.direction} / {event.action}", flush=True)
                if joystick_is_pressed(event):
                    if event.direction == "middle":
                        print("CENTER BUTTON WORKS!", flush=True)
                        sense.clear(0, 255, 0)
                    else:
                        print("JOYSTICK DIRECTION WORKS!", flush=True)
                        sense.clear(255, 165, 0)
            time.sleep(0.03)
    except KeyboardInterrupt:
        print("TEST STOPPED", flush=True)
    finally:
        sense.clear()


def run():
    parser = argparse.ArgumentParser(description="Laser Battle Bots | US9 + US10")
    parser.add_argument("--player", type=int, choices=[1, 2],
                        help="1 = host (Pi 1); 2 = client (Pi 2)")
    parser.add_argument("--peer", help="Host Pi 1 IP address (required on Player 2)")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--joystick-test", action="store_true",
                        help="Test joystick with red/green LEDs, no network")
    parser.add_argument("--api", help="RCLasertag-api base URL, e.g. "
                        "http://192.168.14.20:5187/api (Player 1 only)")
    args = parser.parse_args()
    if not args.joystick_test and args.player is None:
        parser.error("Choose --player 1 or --player 2 (or use --joystick-test)")
    if args.player == 2 and not args.peer:
        parser.error("Player 2 requires --peer with Player 1's IP address")
    if args.api and args.player != 1:
        parser.error("--api is only used on Player 1 (the host owns the game state)")

    # Hardware is imported only here so the logic can be tested on a PC.
    from sense_hat import SenseHat
    sense = SenseHat()
    sense.clear()
    if args.joystick_test:
        run_joystick_test(sense)
        return
    display = MatrixDisplay(sense)
    game = GameState() if args.player == 1 else None
    link = Link(game, args.player, peer=args.peer, port=args.port)
    reporter = ApiReporter(args.api).start() if args.api else None
    printer = EventPrinter()
    server = None
    server_thread = None
    stop_event = threading.Event()
    commands = queue.Queue(maxsize=32)
    last_press = 0.0
    next_warning = 0.0

    if args.player == 1:
        try:
            server = GameServer(("0.0.0.0", args.port), GameTCPHandler)
            server.game = game
            server_thread = threading.Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
        except OSError as error:
            print(f"ERROR: Cannot start server on port {args.port}: {error}")
            sense.clear()
            return
        print(f"PLAYER 1 (HOST). LISTENING ON PORT {args.port}")
        if reporter is not None:
            print(f"SENDING LIVE STATE TO {reporter.url}")
    else:
        print(f"PLAYER 2 (CLIENT). CONNECTING TO {args.peer}:{args.port}")
    print("ANY JOYSTICK PRESS = READY / SHOOT / PLAY AGAIN.")
    print("To test joystick independently: python3 hp_game.py --joystick-test")
    print("Stop with Ctrl+C.")

    # IMPORTANT: all network calls run on a worker thread. A broken or slow
    # connection cannot block reading the physical joystick or LED scrolling.
    def network_worker():
        next_poll = 0.0
        while not stop_event.is_set():
            command = None
            try:
                command = commands.get_nowait()
            except queue.Empty:
                pass
            if command is not None:
                action, shot_id, round_id = command
                result = link.send(action, shot_id=shot_id, round_id=round_id)
                if result is not None:
                    printer.update(result, args.player)
                else:
                    print(f"{action} NOT CONFIRMED - CHECK THE CONNECTION.", flush=True)
                commands.task_done()
            now_worker = time.monotonic()
            if now_worker >= next_poll:
                result = link.get_state()
                if result is not None:
                    printer.update(result, args.player)
                    if reporter is not None:
                        reporter.update(result)
                next_poll = time.monotonic() + POLL_SECONDS
            stop_event.wait(0.03)

    worker = threading.Thread(target=network_worker, daemon=True)
    worker.start()

    try:
        while True:
            now = time.monotonic()
            state = link.last_state

            # The joystick is read on EVERY main-loop iteration regardless
            # of TCP latency or scrolling text, with immediate console logs.
            for event in sense.stick.get_events():
                if not joystick_is_pressed(event):
                    continue
                if now - last_press < DEBOUNCE_SECONDS:
                    continue
                last_press = now
                print(f"JOYSTICK PRESSED: {event.direction.upper()}", flush=True)

                state = link.last_state
                if state is None:
                    print("WAITING FOR NETWORK CONNECTION. PRESS AGAIN WHEN CONNECTED.", flush=True)
                    continue
                phase = state["phase"]
                if phase in ("LOBBY", "REMATCH"):
                    if not state["ready"][str(args.player)]:
                        try:
                            commands.put_nowait(("READY", None, None))
                            print(f"PLAYER {args.player}: READY REQUEST SENT", flush=True)
                        except queue.Full:
                            print("NETWORK BUSY - PRESS AGAIN.", flush=True)
                elif phase == "PLAYING":
                    if state["hp"][str(args.player)] > 0:
                        try:
                            commands.put_nowait(("HIT", uuid.uuid4().hex, state["round"]))
                            print(f"PLAYER {args.player}: SHOT REQUEST SENT", flush=True)
                        except queue.Full:
                            print("NETWORK BUSY - SHOT NOT QUEUED.", flush=True)
                else:
                    print("WAIT FOR COUNTDOWN / RESULT TO FINISH.", flush=True)

            state = link.last_state
            if state is not None:
                if args.player == 2 and (link.last_contact is None or
                                          now - link.last_contact > 3.0):
                    pixels = display.scroll("CONNECTION LOST", (255, 0, 0), now)
                    if pixels != display.last_frame:
                        sense.set_pixels(pixels)
                        display.last_frame = pixels
                else:
                    display.render(state, link.host_time(), args.player)
            else:
                pixels = display.scroll("WAITING FOR HOST" if args.player == 2
                                        else "STARTING GAME", (255, 0, 0), now)
                if pixels != display.last_frame:
                    sense.set_pixels(pixels)
                    display.last_frame = pixels
                if args.player == 2 and now >= next_warning:
                    print("WAITING FOR HOST CONNECTION...", flush=True)
                    next_warning = now + 5.0

            time.sleep(0.03)
    except KeyboardInterrupt:
        print("GAME STOPPED")
    finally:
        stop_event.set()
        worker.join(timeout=1.5)
        if reporter is not None:
            reporter.stop()
        if server is not None:
            server.shutdown()
            server.server_close()
            if server_thread is not None:
                server_thread.join(timeout=2)
        sense.clear()


if __name__ == "__main__":
    run()
