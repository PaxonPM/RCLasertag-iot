#!/usr/bin/env python3
"""Lasertag-spil med to Pi'er.

Hver bil har en Pi med en farvesensor, en knap og et LED-display.
Spiller 1 er vært: den holder styr på point og sender dem til API'en.
Spiller 2 sender sine knaptryk og træffere til Spiller 1 over det lokale netværk.

En runde: begge trykker på knappen -> 3 sekunders nedtælling -> spil, til en har 0 HP.
Hver Pi registrerer træffere på sin egen bil, så en træffer sænker dens eget HP.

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
from statistics import median

# Hertil sender Spiller 1 kampens resultater, medmindre en anden adresse angives med --api
API_URL = "https://rclasertag-api-pm1313-anbmfvbfh7cvdgd5.austriaeast-01.azurewebsites.net/api"


class Game:
    """Regler og point. Kun Spiller 1 har den, og begge spillere sender beskeder til den."""

    def __init__(self):
        self.hp = [10, 10]
        self.round = 1
        self.start_at = None
        self.ready = set()
        self.seen = set()
        self.lock = threading.Lock()

    def handle(self, msg):
        """Behandler READY, SENSOR_HIT eller STATUS fra en spiller og returnerer spillets tilstand."""
        with self.lock:
            p = msg.get("player")
            if type(p) is not int or p not in (1, 2):
                raise ValueError("Invalid player")
            action = msg.get("action")
            winner = 2 if self.hp[0] == 0 else 1 if self.hp[1] == 0 else None
            if action == "READY" and msg.get("round") == self.round:
                self.ready.add(p)
                if winner and len(self.ready) == 2:
                    self.round += 1
                    self.hp = [10, 10]
                    self.seen.clear()
                    self.start_at = None
                    winner = None
            if len(self.ready) == 2 and not winner and self.start_at is None:
                self.start_at = time.monotonic() + 3
            playing = (
                self.start_at is not None
                and time.monotonic() >= self.start_at
                and not winner
            )
            if action == "SENSOR_HIT" and msg.get("round") == self.round and playing:
                # Hver træffer har et unikt id, så en besked, der sendes to gange, kun tæller én gang
                hit = msg.get("id")
                if isinstance(hit, str) and hit and hit not in self.seen:
                    self.seen.add(hit)
                    self.hp[p - 1] -= 1
                    if self.hp[p - 1] == 0:
                        self.ready.clear()
                        self.start_at = None
            winner = 2 if self.hp[0] == 0 else 1 if self.hp[1] == 0 else None
            return {
                "round": self.round,
                "hp": self.hp.copy(),
                "winner": winner,
                "ready": sorted(self.ready),
                "playing": len(self.ready) == 2
                and self.start_at is not None
                and time.monotonic() >= self.start_at
                and not winner,
                "countdown": (
                    max(0, math.ceil(self.start_at - time.monotonic()))
                    if self.start_at is not None and not winner
                    else 0
                ),
            }


class ApiReporter:
    """Sender kampens tilstand til API'en i en egen tråd, så spillet aldrig venter på nettet."""

    def __init__(self, base):
        self.base = base.rstrip("/")
        self.events = queue.Queue()
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        self.last = None

    def update(self, state):
        """Lægger tilstanden i kø til afsendelse, hvis noget er ændret."""
        # Kun rigtige runder sendes, ikke ventetiden før og efter.
        if not (state["playing"] or state["winner"] or state["countdown"]):
            return
        payload = {
            "round": state["round"],
            "phase": (
                "RESULT"
                if state["winner"]
                else "COUNTDOWN" if state["countdown"] else "PLAYING"
            ),
            "hp1": state["hp"][0],
            "hp2": state["hp"][1],
            "winner": state["winner"],
            "maxHp": 10,
        }
        if payload != self.last:
            self.last = payload
            self.events.put(payload)

    def request(self, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(
            self.base + path, data=data, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=2) as response:
            return json.load(response)

    def run(self):
        """Sender køen til den aktive kamp og prøver igen, til API'en bekræfter."""
        pending = None
        round_id = None
        match_id = None
        closed = False
        while not self.stop_event.is_set():
            try:
                if pending is None:
                    pending = self.events.get(timeout=0.25)
            except queue.Empty:
                continue
            if pending["round"] != round_id:
                round_id = pending["round"]
                match_id = None
                closed = False
            if closed:
                pending = None
                continue
            try:
                active = self.request("/matches/active")
                active_id = active.get("id")
                if active_id is None:
                    raise ValueError("Active match response has no id")
                if match_id is None:
                    if pending["phase"] != "COUNTDOWN":
                        print("API: no match bound at countdown", flush=True)
                        closed = True
                        pending = None
                        continue
                    match_id = active_id
                if active_id != match_id:
                    print(
                        "API: active match changed; not sending old round", flush=True
                    )
                    closed = True
                    pending = None
                    continue
                reply = self.request("/matches/active/state", pending)
                expected = {
                    "COUNTDOWN": "Countdown",
                    "PLAYING": "Playing",
                    "RESULT": "Finished",
                }[pending["phase"]]
                if (
                    reply.get("id") != match_id
                    or reply.get("status") != expected
                    or reply.get("player1", {}).get("hp") != pending["hp1"]
                    or reply.get("player2", {}).get("hp") != pending["hp2"]
                ):
                    raise ValueError("API did not apply state; response: " + str(reply))
                print("API OK:", pending, flush=True)
                if pending["phase"] == "RESULT":
                    closed = True
                pending = None
            except (OSError, ValueError) as exc:
                # En gammel tilstand må ikke blokere for et nyere resultat.
                print("API: not confirmed:", exc, flush=True)
                if (
                    isinstance(exc, urllib.error.HTTPError)
                    and exc.code == 404
                    and match_id is not None
                ):
                    # Det sidste kald kan være lykkedes, selv om svaret gik tabt.
                    # Knyt aldrig runden til en anden aktiv kamp.
                    closed = True
                    pending = None
                elif pending["phase"] == "PLAYING":
                    try:
                        newer = self.events.get_nowait()
                        pending = newer
                    except queue.Empty:
                        pass
                self.stop_event.wait(1)

    def close(self):
        self.stop_event.set()
        self.thread.join(timeout=3)


class Handler(socketserver.StreamRequestHandler):
    """Modtager en JSON-besked fra Spiller 2 og svarer med spillets tilstand."""

    def handle(self):
        self.request.settimeout(2)
        try:
            msg = json.loads(self.rfile.readline(2048))
            self.wfile.write((json.dumps(self.server.game.handle(msg)) + "\n").encode())
        except (OSError, ValueError, AttributeError):
            pass


class Server(socketserver.ThreadingTCPServer):
    """Kører på Spiller 1 og lytter efter Spiller 2."""

    allow_reuse_address = True
    daemon_threads = True


def remote(host, port, msg):
    """Bruges af Spiller 2: sender en besked til Spiller 1 og returnerer spillets tilstand."""
    with socket.create_connection((host, port), timeout=1) as sock:
        sock.settimeout(1)
        sock.sendall((json.dumps(msg) + "\n").encode())
        with sock.makefile("rb") as f:
            return json.loads(f.readline(2048))


class Sensor:
    """Farvesensor. Den angiver lys som en frekvens: mere lys giver højere Hz."""

    def __init__(self):
        from gpiozero import DigitalInputDevice, DigitalOutputDevice

        self.s2 = DigitalOutputDevice(23, initial_value=False)
        self.s3 = DigitalOutputDevice(24, initial_value=False)
        self.out = DigitalInputDevice(25, pull_up=False)
        self.count = 0
        self.out.when_activated = self.edge

    def edge(self):
        self.count += 1

    def frequency(self, s2, s3):
        self.s2.value, self.s3.value = s2, s3
        time.sleep(0.005)
        start = time.monotonic()
        before = self.count
        time.sleep(0.020)
        return (self.count - before) / (time.monotonic() - start)

    def read(self):
        """Måler rød, grøn og blå, én ad gangen."""
        return [self.frequency(0, 0), self.frequency(1, 1), self.frequency(0, 1)]

    def close(self):
        self.out.close()
        self.s2.close()
        self.s3.close()


class Detector:
    """Afgør ud fra sensorens værdier, om bilen er ramt af rødt lys."""

    def __init__(self, base, threshold, variation=0, ratio=0.25, confirmations=2):
        self.base = base
        self.threshold = max(threshold, base[0] * ratio, variation * 6)
        self.confirmations = confirmations
        self.armed = False
        self.clear = 0
        self.high = 0
        self.last_hit = float("-inf")

    def update(self, rgb, now=None):
        now = time.monotonic() if now is None else now
        r, g, b = [x - y for x, y in zip(rgb, self.base)]
        rr, gg, bb = [d / max(ref, 100) for d, ref in zip((r, g, b), self.base)]
        # Rød skal stige tydeligt og tydeligt mere end grøn og blå
        red = (
            r >= self.threshold
            and rr > 1.5 * max(gg, bb, 0)
            and rr - max(gg, bb, 0) >= 0.10
        )
        # Lyset skal væk igen, før den næste træffer kan tælle
        if r < self.threshold * 0.5:
            self.clear += 1
            if self.clear >= 2:
                self.armed = True
        else:
            self.clear = 0
        self.high = min(self.confirmations, self.high + 1) if red else 0
        hit = (
            self.armed
            and self.high >= self.confirmations
            and now - self.last_hit >= 1.0
        )
        if hit:
            self.armed = False
            self.high = 0
            self.last_hit = now
        return hit, red


def calibrate(sensor):
    """Måler det normale lys i rummet, som træffere sammenlignes med."""
    print("Calibrating for 5 seconds: keep red test light away from sensor", flush=True)
    samples = []
    end = time.monotonic() + 5
    while time.monotonic() < end:
        samples.append(sensor.read())
    base = [median(c) for c in zip(*samples)]
    variation = median(abs(row[0] - base[0]) for row in samples)
    print("Baseline R/G/B Hz:", [round(v) for v in base], flush=True)
    return base, variation


# Tegn til 8x8-displayet. Hver del er en række, og 1 er en tændt prik.
DIGITS = [
    "111/101/101/101/111",
    "010/110/010/010/111",
    "111/001/111/100/111",
    "111/001/111/001/111",
    "101/101/111/001/001",
    "111/100/111/001/111",
    "111/100/111/101/111",
    "111/001/001/001/001",
    "111/101/111/101/111",
    "111/101/111/001/111",
]

LETTERS = {
    "K": "101/101/110/101/101",
    "W": "10001/10001/10101/10101/01010",
    "L": "100/100/100/100/111",
}


def create_display(rotate):
    from luma.core.interface.serial import spi, noop
    from luma.led_matrix.device import max7219

    return max7219(spi(port=0, device=0, gpio=noop()), cascaded=1, rotate=rotate)


def show(device, text):
    """Viser et eller to tegn midt på displayet."""
    from luma.core.render import canvas

    glyphs = [LETTERS[d] if d in LETTERS else DIGITS[int(d)] for d in str(text)]
    width = sum(len(g.split("/")[0]) for g in glyphs) + len(glyphs) - 1
    with canvas(device) as draw:
        start = (8 - width) // 2
        for glyph in glyphs:
            for y, row in enumerate(glyph.split("/")):
                for x, bit in enumerate(row):
                    if bit == "1":
                        draw.point((start + x, y + 1), fill="white")
            start += len(glyph.split("/")[0]) + 1


def make_detector(args, base, variation):
    return Detector(
        base,
        args.threshold,
        variation,
        args.red_percent / 100,
        args.confirmations,
    )


def run_sensor_test(sensor, detector):
    """Udskriver sensorens værdier uden at spille (--sensor-test)."""
    while True:
        rgb = sensor.read()
        hit, red = detector.update(rgb)
        print(
            "R/G/B Hz:",
            [round(v) for v in rgb],
            "red:",
            red,
            "HIT" if hit else "",
            flush=True,
        )


def show_state(device, state, player):
    """Viser HP under spillet, nedtællingen, W eller L efter en runde eller spillerens nummer."""
    if state["playing"]:
        show(device, state["hp"][player - 1])
    elif state["countdown"]:
        show(device, state["countdown"])
    elif state["winner"] and player not in state["ready"]:
        show(device, "W" if state["winner"] == player else "L")
    else:
        show(device, player)


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--player", type=int, choices=[1, 2])
    parser.add_argument("--peer")
    parser.add_argument("--api", help="Host only: API base URL ending in /api (default: Azure, \"\" = no API)")
    parser.add_argument("--port", type=int, default=5005)
    parser.add_argument("--rotate", type=int, choices=range(4), default=0)
    parser.add_argument("--sensor-test", action="store_true")
    parser.add_argument(
        "--threshold",
        type=float,
        default=150,
        help="Minimum absolute red increase in Hz",
    )
    parser.add_argument(
        "--red-percent",
        type=float,
        default=25,
        help="Minimum relative red increase in percent",
    )
    parser.add_argument("--confirmations", type=int, default=2, choices=[1, 2, 3])
    parser.add_argument(
        "--light",
        action="store_true",
        help="Enable GPIO4 for a verified eye-safe light source "
        "via a suitable active-high driver",
    )
    args = parser.parse_args()
    if args.threshold <= 0 or not 0 < args.red_percent <= 100:
        parser.error("threshold must be positive; red-percent must be in (0,100]")
    if not args.sensor_test and (
        not args.player or (args.player == 2 and not args.peer)
    ):
        parser.error("Use --player 1 or --player 2 --peer HOST")
    if args.api and (args.player != 1 or args.sensor_test):
        parser.error("--api is only for Player 1 in game mode")
    if args.api is None and args.player == 1 and not args.sensor_test:
        args.api = API_URL
    return args


def main():
    # 1. Gør hardwaren klar, og kalibrér sensoren
    args = parse_args()
    sensor = Sensor()
    device = button = server = light = reporter = None
    try:
        if args.light:
            from gpiozero import DigitalOutputDevice

            light = DigitalOutputDevice(4, active_high=True, initial_value=False)
        if not args.sensor_test:
            from gpiozero import Button

            device = create_display(args.rotate)
            device.contrast(16)
            show(device, "K")
        base, variation = calibrate(sensor)
        detector = make_detector(args, base, variation)
        print("Effective red threshold Hz:", round(detector.threshold), flush=True)
        if args.sensor_test:
            run_sensor_test(sensor, detector)
        button = Button(17, pull_up=True, bounce_time=0.1)
        ready = threading.Event()
        button.when_pressed = ready.set
        # 2. Spiller 1 kører selve spillet, Spiller 2 forbinder til Spiller 1
        if args.player == 1:
            game = Game()
            server = Server(("0.0.0.0", args.port), Handler)
            server.game = game
            threading.Thread(target=server.serve_forever, daemon=True).start()
            send = game.handle
            if args.api:
                reporter = ApiReporter(args.api)
        else:
            send = lambda msg: remote(args.peer, args.port, msg)
        show(device, args.player)
        print("Press button to READY. Both players must be ready.", flush=True)
        last = None
        pending = None
        shown_result = None
        ready_round = None
        # 3. Spillets løkke: send knaptryk eller træffer, få tilstanden tilbage, vis den, læs sensoren
        while True:
            if ready.is_set():
                ready.clear()
                if (
                    last is not None
                    and not last["playing"]
                    and args.player not in last["ready"]
                ):
                    ready_round = last["round"]
            if pending:
                action = "SENSOR_HIT"
                request_round = pending[0]
            elif ready_round is not None:
                action = "READY"
                request_round = ready_round
            else:
                action = "STATUS"
                request_round = None
            try:
                state = send(
                    {
                        "player": args.player,
                        "action": action,
                        "id": pending[1] if pending else None,
                        "round": request_round,
                    }
                )
                if pending:
                    pending = None
                if action == "READY":
                    ready_round = None
            except (OSError, ValueError):
                if light is not None:
                    light.off()
                print("Connection unavailable; retrying", flush=True)
                detector = make_detector(args, base, variation)
                time.sleep(1)
                continue
            if reporter is not None:
                reporter.update(state)
            if light is not None:
                light.value = bool(state["playing"])
            if state != last:
                print(state, flush=True)
                show_state(device, state, args.player)
            if state["winner"] and shown_result != state["round"]:
                shown_result = state["round"]
                result = "WINNER" if state["winner"] == args.player else "LOSER"
                print(result, flush=True)
                print(
                    "Press button to play again. Both players must be ready.",
                    flush=True,
                )
            last = state
            if state["playing"]:
                hit, _ = detector.update(sensor.read())
                if hit:
                    pending = (state["round"], uuid.uuid4().hex)
                    print("SENSOR HIT - own HP decreases", flush=True)
            else:
                detector = make_detector(args, base, variation)
                time.sleep(0.15)
    except KeyboardInterrupt:
        pass
    finally:
        # 4. Sluk alt, når programmet stopper
        if light is not None:
            light.off()
            light.close()
        if reporter:
            reporter.close()
        if button:
            button.close()
        if server:
            server.shutdown()
            server.server_close()
        if device is not None:
            device.clear()
        sensor.close()


if __name__ == "__main__":
    main()
