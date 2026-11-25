"""Laser Battle Bots – 2 Raspberry Pi'er med Sense HAT.

Paa hver Pi (erst at IP med modstanderens):
    python3 hp_game.py --peer 192.168.1.102

Tryk Sense HAT-joysticket IND (middle): send et skud til den anden Pi.
Den anden Pi mister praecis 1 HP, og dens eget display opdateres.
Ved 0 HP: taberen viser DEATH, vinderen viser WINNER.

Uden --peer koerer gammel demotilstand:
    python3 hp_game.py
    MIDT: din egen Pi mister 1 HP; OP: simuler modstanderens doed.

Netvaerk: TCP port 5005. Begge Pi'er skal kunne naa hinanden.
"""

import argparse
import socket
import socketserver
import threading
import time

MAX_HP = 10
PORT = 5005

# Tal, der passer paa Sense HAT's 8x8-display.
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


class GameState:
    """Traad-sikker HP-logik. Et gyldigt HIT fjerner kun 1 HP."""

    def __init__(self):
        self.hp = MAX_HP
        self.opponent_hp = None
        self._lock = threading.Lock()

    def receive_hit(self):
        with self._lock:
            # Afsluttede spil kan ikke fortsaette med at miste HP.
            if self.hp > 0 and self.opponent_hp != 0:
                self.hp -= 1
                print(f"RAMT! Eget HP: {self.hp}/{MAX_HP}", flush=True)
            return self.hp

    def set_opponent_hp(self, value):
        if not 0 <= value <= MAX_HP:
            return
        with self._lock:
            self.opponent_hp = value

    def snapshot(self):
        with self._lock:
            return self.hp, self.opponent_hp

    def can_shoot(self):
        hp, opponent_hp = self.snapshot()
        return hp > 0 and opponent_hp != 0

    def screen(self):
        hp, opponent_hp = self.snapshot()
        if hp == 0:
            return "DEATH"
        if opponent_hp == 0:
            return "WINNER"
        return f"HP:{hp}"


class GameTCPHandler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(2)
        try:
            packet = self.request.recv(64).decode("ascii").strip().upper()
        except (OSError, UnicodeError):
            return

        game = self.server.game
        if packet == "HIT":
            remaining_hp = game.receive_hit()
        elif packet == "STATUS":
            remaining_hp = game.snapshot()[0]
        else:
            return

        try:
            self.request.sendall(f"HP {remaining_hp}\n".encode("ascii"))
        except OSError:
            pass


class GameServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def ask_peer(peer_ip, port, message):
    """Send et skud eller forespoergsel og laes modstanderens HP.

    Et TCP-kald er én besked. Vi genfremsender ikke et HIT automatisk,
    saa et enkelt joysticktryk ikke traekker flere HP.
    """
    try:
        with socket.create_connection((peer_ip, port), timeout=1.5) as connection:
            connection.settimeout(1.5)
            connection.sendall((message + "\n").encode("ascii"))
            answer = connection.recv(64).decode("ascii").strip()
    except (OSError, UnicodeError) as error:
        if message == "HIT":
            print(f"Skud IKKE bekraeftet: {error}", flush=True)
        return None

    parts = answer.split()
    if len(parts) != 2 or parts[0] != "HP":
        return None
    try:
        value = int(parts[1])
    except ValueError:
        return None
    return value if 0 <= value <= MAX_HP else None


def draw_hp(sense, hp):
    """Vis 10-1 HP som fast tal (ikke scrollende tekst)."""
    color = (0, 255, 0) if hp > 5 else (255, 160, 0) if hp > 2 else (255, 0, 0)
    pixels = [(0, 0, 0)] * 64
    digits = str(hp)
    width = 3 * len(digits) + (len(digits) - 1)
    start_x = (8 - width) // 2

    for index, digit in enumerate(digits):
        for y, row in enumerate(DIGITS[digit]):
            for x, on in enumerate(row):
                if on == "1":
                    pixels[(y + 1) * 8 + start_x + index * 4 + x] = color
    sense.set_pixels(pixels)


def run():
    parser = argparse.ArgumentParser(description="Laser Battle Bots – 10 HP og netvaerksskud")
    parser.add_argument("--peer", help="IP-adresse paa den ANDEN Raspberry Pi")
    parser.add_argument("--port", type=int, default=PORT, help="TCP-port (standard 5005)")
    args = parser.parse_args()

    # Importeres foerst her, saa HP-logikken kan unit-testes uden Raspberry Pi.
    from sense_hat import SenseHat
    sense = SenseHat()
    game = GameState()
    stop_event = threading.Event()
    server = None
    server_thread = None

    if args.peer:
        try:
            server = GameServer(("0.0.0.0", args.port), GameTCPHandler)
            server.game = game
            server_thread = threading.Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
        except OSError as error:
            print(f"Kunne ikke aabne TCP-port {args.port}: {error}")
            sense.clear()
            return

        print(f"Modstander: {args.peer}:{args.port}")
        print("Tryk joysticket IND for at SKYDE mod den anden Pi.")

        # Holder modstanderens status opdateret, selv mellem skud.
        def check_peer():
            while not stop_event.is_set():
                hp = ask_peer(args.peer, args.port, "STATUS")
                if hp is not None:
                    game.set_opponent_hp(hp)
                stop_event.wait(1)

        threading.Thread(target=check_peer, daemon=True).start()
    else:
        print("DEMO: Joystick MIDT = egen Pi -1 HP, OP = simuler WINNER.")

    previous_screen = None
    last_press = 0.0
    print("Stop med Ctrl+C.")

    try:
        while True:
            for event in sense.stick.get_events():
                if event.action != "pressed" or not game.can_shoot():
                    continue

                if event.direction == "middle":
                    # Kort debounce: et fysisk tryk skal give ét skud.
                    now = time.monotonic()
                    if now - last_press < 0.25:
                        continue
                    last_press = now

                    if args.peer:
                        remaining = ask_peer(args.peer, args.port, "HIT")
                        if remaining is not None:
                            game.set_opponent_hp(remaining)
                            print(f"SKUD sendt! Modstanderens HP: {remaining}/{MAX_HP}")
                        else:
                            print("Ingen bekraeftelse fra den anden Pi – tjek netvaerket.")
                    else:
                        game.receive_hit()

                elif event.direction == "up" and not args.peer:
                    game.set_opponent_hp(0)
                    print("Demo: Modstanderen har 0 HP")

            screen = game.screen()
            if screen != previous_screen:
                if screen == "DEATH":
                    print("DEATH – du har tabt")
                    sense.show_message("DEATH", scroll_speed=0.065,
                                       text_colour=(255, 0, 0))
                    sense.show_letter("D", text_colour=(255, 0, 0))
                elif screen == "WINNER":
                    print("WINNER – du har vundet!")
                    sense.show_message("WINNER", scroll_speed=0.065,
                                       text_colour=(0, 255, 0))
                    sense.show_letter("W", text_colour=(0, 255, 0))
                else:
                    draw_hp(sense, game.snapshot()[0])
                previous_screen = screen

            time.sleep(0.05)
    except KeyboardInterrupt:
        print("Spillet stoppet")
    finally:
        stop_event.set()
        if server is not None:
            server.shutdown()
            server.server_close()
            if server_thread is not None:
                server_thread.join(timeout=2)
        sense.clear()


if __name__ == "__main__":
    run()
