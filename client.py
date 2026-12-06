#!/usr/bin/env python3
"""Tic-Tac-Toe console client (CS 457 Sprint 3).

Speaks the newline-delimited JSON protocol from Sprint 1. The server is the
source of truth; this client only renders what the server sends.

Usage:
    python3 client.py -h
    python3 client.py -i server.hendren.edu -p 8080
    # Rejoin a game after a dropped connection (within the grace period):
    python3 client.py -i server.hendren.edu -p 8080 -n Player_1
"""

import argparse
import json
import os
import select
import socket
import sys
import time

PLAYER_ALIASES = ("Player_1", "Player_2")
FATAL_ERRORS = ("SERVER_FULL", "NO_SESSION")   # server will not talk further

# Sentinels returned by the input prompt.
QUIT = object()    # player asked to leave (q / Ctrl+D)
EVENT = object()   # server data arrived while waiting for input


def port_number(value):
    """argparse type: validate port range 1024-65535."""
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{value}' is not a valid integer")
    if not 1024 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1024 and 65535")
    return port


def make_message(msg_type, player_id, payload):
    return {"msg_type": msg_type, "player_id": player_id,
            "payload": payload, "timestamp": int(time.time())}


class GameClient:
    def __init__(self, sock, hostname, port, alias=None):
        self.sock = sock
        self.hostname = hostname
        self.port = port
        self.alias = alias         # set -> send a reconnect handshake
        self.buffer = b""          # raw socket bytes (stream buffer)
        self.pending = []          # decoded messages not yet consumed
        self.stdin_buf = b""       # raw keyboard bytes
        self.player_id = alias or "Unassigned"
        self.symbols = {}
        self.board = [["" for _ in range(3)] for _ in range(3)]
        self.my_turn = False       # True while we owe the server a move

    # ------------------------------------------------------------------ #
    # Networking
    # ------------------------------------------------------------------ #
    def send(self, msg_type, payload):
        msg = make_message(msg_type, self.player_id, payload)
        data = json.dumps(msg) + "\n"
        self.sock.sendall(data.encode("utf-8"))

    def has_buffered(self):
        """True if a complete server message is already waiting locally."""
        return bool(self.pending) or b"\n" in self.buffer

    def recv_message(self):
        """Block until one full newline-terminated message arrives.

        Returns the decoded dict, or None if the server closed the socket.
        """
        while not self.pending:
            while b"\n" not in self.buffer:
                data = self.sock.recv(4096)
                if not data:                      # TCP EOF
                    return None
                self.buffer += data
            line, self.buffer = self.buffer.split(b"\n", 1)
            if not line.strip():
                continue
            try:
                self.pending.append(json.loads(line.decode("utf-8")))
            except (UnicodeDecodeError, json.JSONDecodeError):
                print("[WARN] Ignoring malformed packet from server")
        return self.pending.pop(0)

    # ------------------------------------------------------------------ #
    # Rendering
    # ------------------------------------------------------------------ #
    def render_board(self, board):
        print("\n      0   1   2")
        for r in range(3):
            cells = " | ".join(board[r][c] or " " for c in range(3))
            print(f"  {r}   {cells}")
            if r < 2:
                print("     ---+---+---")
        print()

    def render_scores(self, scores):
        if not scores:
            return
        print("Scores:")
        for pid in PLAYER_ALIASES:
            s = scores.get(pid, {})
            tag = " (you)" if pid == self.player_id else ""
            print(f"  {pid} [{self.symbols.get(pid, '?')}]{tag}: "
                  f"{s.get('wins', 0)} W / {s.get('draws', 0)} D / "
                  f"{s.get('losses', 0)} L")

    # ------------------------------------------------------------------ #
    # Input
    # ------------------------------------------------------------------ #
    def read_line_or_event(self):
        """Return a typed line, EVENT if the server sent data, or None on EOF.

        Watching the socket while waiting for the keyboard lets us notice an
        opponent disconnecting even though it is our turn.
        """
        fd = sys.stdin.fileno()
        while True:
            if b"\n" in self.stdin_buf:
                line, self.stdin_buf = self.stdin_buf.split(b"\n", 1)
                return line.decode("utf-8", "replace")
            try:
                ready, _, _ = select.select([fd, self.sock], [], [])
            except (OSError, ValueError):
                # select() cannot watch stdin here (e.g. Windows): block.
                try:
                    return input()
                except EOFError:
                    return None
            if self.sock in ready:
                return EVENT
            data = os.read(fd, 4096)
            if not data:                           # keyboard EOF
                if self.stdin_buf:
                    line, self.stdin_buf = self.stdin_buf, b""
                    return line.decode("utf-8", "replace")
                return None
            self.stdin_buf += data

    def prompt_move(self):
        """Ask for 'row col'. Returns (row, col), QUIT or EVENT."""
        prompt = "Your Turn - enter 'row col' (0-2), or 'q' to quit: "
        while True:
            sys.stdout.write(prompt)
            sys.stdout.flush()
            text = self.read_line_or_event()
            if text is EVENT:
                print()
                return EVENT
            if text is None:
                return QUIT
            text = text.strip().lower()
            if text in ("q", "quit"):
                return QUIT
            parts = text.replace(",", " ").split()
            if len(parts) == 2 and all(p.isdigit() for p in parts):
                row, col = int(parts[0]), int(parts[1])
                if 0 <= row <= 2 and 0 <= col <= 2:
                    return row, col
            print("Invalid input. Example: 1 2  (row 1, column 2)")

    # ------------------------------------------------------------------ #
    # Main loop
    # ------------------------------------------------------------------ #
    def play(self):
        """Run the game. Returns a process exit code."""
        # A returning player identifies itself by alias and asks to resume.
        self.send("CONNECT", {"reconnect": True} if self.alias else {})
        while True:
            if self.my_turn and not self.has_buffered():
                move = self.prompt_move()
                if move is QUIT:
                    self.quit()
                    return 0
                if move is not EVENT:
                    self.my_turn = False
                    self.send("MOVE", {"row": move[0], "col": move[1]})

            msg = self.recv_message()
            if msg is None:
                self.report_lost_connection()
                return 1
            code = self.handle_message(msg)
            if code is not None:
                return code

    def handle_message(self, msg):
        """React to one server message.

        Returns an exit code if the client should stop, else None.
        """
        mtype = msg.get("msg_type")
        payload = msg.get("payload", {})

        if mtype == "LOBBY_WAIT":
            self.player_id = msg.get("player_id", self.player_id)
            print(f"\n{payload.get('message', 'Waiting for Player 2...')}")
            print("Waiting for Player 2...")

        elif mtype == "GAME_START":
            self.symbols = payload.get("players", {})
            self.player_id = payload.get("assigned_id", self.player_id)
            self.my_turn = False
            print("\n=== GAME START ===")
            print(f"You are {self.player_id} playing "
                  f"'{self.symbols.get(self.player_id, '?')}'. "
                  f"{payload.get('starting_player')} goes first.")
            self.render_scores(payload.get("scores"))

        elif mtype == "STATE_UPDATE":
            self.board = payload.get("board", self.board)
            self.render_board(self.board)
            self.my_turn = payload.get("next_turn") == self.player_id
            if not self.my_turn:
                print("Waiting for opponent's move...")

        elif mtype == "STATE_RESUME":
            self.symbols = payload.get("players", self.symbols)
            self.player_id = payload.get("assigned_id", self.player_id)
            self.board = payload.get("board", self.board)
            print("\n=== GAME RESUMED ===")
            if payload.get("resumed_player") == self.player_id:
                print("You are back in the game; state restored by server.")
            else:
                print(f"{payload.get('resumed_player')} has reconnected.")
            self.render_board(self.board)
            self.render_scores(payload.get("scores"))
            if payload.get("paused"):
                self.my_turn = False
                print("Waiting for the other player to reconnect...")
            else:
                self.my_turn = payload.get("next_turn") == self.player_id
                if not self.my_turn:
                    print("Waiting for opponent's move...")

        elif mtype == "OPPONENT_DISCONNECTED":
            self.my_turn = False       # game is paused; hold our move
            print(f"\n[!] {payload.get('message')}")

        elif mtype == "ERROR":
            err = payload.get("error_code")
            print(f"[SERVER ERROR] {err}: {payload.get('message')}")
            if err == "INVALID_MOVE":
                self.my_turn = True    # still our turn: ask again
            elif err in FATAL_ERRORS:
                return 1

        elif mtype == "GAME_OVER":
            self.my_turn = False
            self.render_board(payload.get("final_board", self.board))
            result, winner = payload.get("result"), payload.get("winner")
            reason = payload.get("reason")
            if result == "DRAW":
                print("=== GAME OVER: It's a draw! ===")
            elif winner == self.player_id:
                extra = {"FORFEIT": " (opponent forfeited)",
                         "RECONNECT_TIMEOUT":
                             " (opponent did not reconnect in time)"
                         }.get(reason, "")
                print(f"=== GAME OVER: You win!{extra} ===")
            else:
                print("=== GAME OVER: You lose. ===")
            self.render_scores(payload.get("scores"))
            print("A new round will start automatically when ready.")
        return None

    # ------------------------------------------------------------------ #
    # Leaving
    # ------------------------------------------------------------------ #
    def quit(self):
        """Deliberate quit: counts as a forfeit mid-game."""
        try:
            self.send("DISCONNECT", {"reason": "Quit"})
        except OSError:
            pass

    def rejoin_hint(self):
        """Tell the player how to get back into the game."""
        if self.player_id in PLAYER_ALIASES:
            print("If a game was in progress, rejoin before the grace "
                  "period ends with:")
            print(f"  python3 client.py -i {self.hostname} "
                  f"-p {self.port} -n {self.player_id}")

    def report_lost_connection(self):
        print("\n[ERROR] Lost connection to the server.")
        self.rejoin_hint()


def main():
    parser = argparse.ArgumentParser(description="Tic-Tac-Toe console client.")
    parser.add_argument("-i", "--hostname", required=True,
                        help="server DNS hostname (e.g. server.hendren.edu)")
    parser.add_argument("-p", "--port", type=port_number, required=True,
                        help="server port (1024-65535)")
    parser.add_argument("-n", "--player-id", choices=PLAYER_ALIASES,
                        default=None, metavar="PLAYER_ID",
                        help="rejoin a game in progress as Player_1 or "
                             "Player_2 after a dropped connection")
    args = parser.parse_args()

    # Resolve via DNS (no hardcoded IPs); fail gracefully if it cannot.
    try:
        server_ip = socket.gethostbyname(args.hostname)
    except socket.gaierror:
        print(f"[ERROR] Unable to resolve DNS hostname '{args.hostname}'.")
        print("Please check your Cisco router DNS configuration "
              "('ip dns server' / 'ip host') or verify domain spelling.")
        sys.exit(1)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.connect((server_ip, args.port))
    except OSError as exc:
        print(f"[ERROR] Could not connect to {args.hostname} "
              f"({server_ip}):{args.port} - {exc.strerror or exc}")
        sys.exit(1)
    print(f"Connected to {args.hostname} ({server_ip}):{args.port}")

    client = GameClient(sock, args.hostname, args.port, args.player_id)
    code = 0
    try:
        code = client.play()
    except KeyboardInterrupt:
        # Ctrl+C simulates a dropped connection: no DISCONNECT is sent, so
        # the server holds the game and the player can rejoin.
        print("\nLeft without notifying the server (not a forfeit).")
        client.rejoin_hint()
    except (ConnectionResetError, BrokenPipeError,
            TimeoutError, OSError) as exc:
        print(f"\n[ERROR] Network error: {exc}")
        client.rejoin_hint()
        code = 1
    finally:
        sock.close()
    sys.exit(code)


if __name__ == "__main__":
    main()
