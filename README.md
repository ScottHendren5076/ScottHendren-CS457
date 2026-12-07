# Networked Tic-Tac-Toe (CS 457 Sprint 3)

A two-player, console Tic-Tac-Toe game over TCP. A single-threaded server
(`selectors`, non-blocking I/O) owns all game state; two clients render the
board and send moves. Messages are newline-delimited JSON.

| File        | Purpose                                                   |
|-------------|-----------------------------------------------------------|
| `server.py` | Game server: FSM, turn enforcement, scores, reconnect hold |
| `client.py` | Console client: DNS lookup, board display, move input      |

Requires Python 3.8+ and the standard library only (no installs).

---

## 1. Quick start

Open three terminals in the project folder.

```bash
# Terminal 1 - server
python3 server.py -p 8080

# Terminal 2 - Player 1 (X, moves first)
python3 client.py -i localhost -p 8080

# Terminal 3 - Player 2 (O)
python3 client.py -i localhost -p 8080
```

Enter a move as `row col` (each 0-2), e.g. `1 1` for the centre. Enter `q`
to quit (this forfeits).

### Command-line reference

| Command | Flag | Meaning |
|---|---|---|
| `server.py` | `-p PORT` | Listening port, 1024-65535 (required). Binds to `0.0.0.0`. |
| `server.py` | `-g SECONDS` | Reconnect grace period (optional, default 60). |
| `server.py` | `-h` | Help. |
| `client.py` | `-i HOST` | Server DNS hostname (required), resolved with `gethostbyname`. |
| `client.py` | `-p PORT` | Server port, 1024-65535 (required). |
| `client.py` | `-n Player_1\|Player_2` | Rejoin a game in progress after a dropped connection. |
| `client.py` | `-h` | Help. |

---

## 2. Execution flow

### 2.1 Server startup
1. `server.py` parses `-p` (and optional `-g`), creates a TCP socket
   (`AF_INET`, `SOCK_STREAM`), binds `0.0.0.0:<port>`, sets it non-blocking
   and registers it with the selector.
2. FSM: `INIT -> WAITING_FOR_PLAYERS`.
3. One event loop watches the listening socket and every client socket. All
   game logic runs inside this loop, so moves are processed one at a time and
   no locks are needed.

### 2.2 Client startup
1. `client.py` parses `-i`, `-p` (and optional `-n`).
2. It resolves the hostname with `socket.gethostbyname()`. On
   `socket.gaierror` it prints a friendly DNS error and exits with code 1.
3. It connects over TCP and sends `CONNECT`.

### 2.3 Lobby and game start
1. First client sends `CONNECT`. The server seats it as `Player_1` and replies
   `LOBBY_WAIT` ("Waiting for Player 2...").
2. Second client sends `CONNECT`. The server seats it as `Player_2` and sends
   `GAME_START` to both (symbols, starting player, each client's own ID,
   scores), then the first `STATE_UPDATE` (empty board, `next_turn` =
   `Player_1`).
3. A third client receives `ERROR: SERVER_FULL` and is disconnected.

### 2.4 A turn
```
Client (active player)              Server                     Both clients
        |-- MOVE {row,col} -------->|                                |
        |                  EVALUATE_MOVE: right player's turn?       |
        |                  coordinates in 0-2? cell empty?           |
        |                                                            |
        |   invalid --> ERROR to sender only; board/turn unchanged;  |
        |               sender is asked to move again                |
        |                                                            |
        |   valid --> update board, CHECK_WIN_DRAW                   |
        |      no result: switch turn --- STATE_UPDATE ------------->|
        |      win/draw : GAME_OVER (result, winner, board, scores)->|
        |                 CLEANUP, then a new round starts at once   |
```
Clients never change the board themselves; they only display what the server
sends.

### 2.5 Round end
The server sends `GAME_OVER` (`VICTORY` with the winner, or `DRAW`) with the
final board and cumulative scores (wins/draws/losses per player), resets the
board, and starts the next round automatically with `GAME_START`. Scores live
in server memory and reset when a new opponent joins or the server restarts.

### 2.6 Leaving and disconnects

| Event | Server behavior |
|---|---|
| Player types `q` (sends `DISCONNECT`) | **Immediate forfeit.** Opponent gets `GAME_OVER` (`VICTORY`, reason `FORFEIT`). |
| Socket drops mid-game (closed window, `kill`, Ctrl+C in client, connection reset, broken pipe, network loss) | Player marked `TEMPORARILY_DISCONNECTED`. Game **paused**; board, scores and turn are kept for the grace period (default 60 s). Opponent gets `OPPONENT_DISCONNECTED`. |
| Player reconnects within the grace period | Server attaches the new socket to the old seat and sends `STATE_RESUME` to both clients; play continues. |
| Grace period expires | Connected opponent wins (`GAME_OVER`, reason `RECONNECT_TIMEOUT`). A late reconnect gets `ERROR: NO_SESSION`. |
| Both players drop and both time out | Room is reset and accepts a fresh game. |
| Drop while waiting in the lobby | Seat is freed. |

To rejoin, the player re-runs the client with their alias:
```bash
python3 client.py -i localhost -p 8080 -n Player_1
```
(The client prints this exact command when it loses its connection.)

### 2.7 Server FSM states

```
INIT -> WAITING_FOR_PLAYERS -> LOBBY_WAIT -> (back to WAITING) -> GAME_START
     -> PLAYER_TURN -> EVALUATE_MOVE -> CHECK_WIN_DRAW
            |               |                |
            |               +-> ERROR -------+-> STATE_UPDATE -> PLAYER_TURN
            |                                +-> GAME_OVER -> CLEANUP -> GAME_START / WAITING_FOR_PLAYERS
            +-> TEMPORARILY_DISCONNECTED -> PLAYER_TURN (resumed) or GAME_OVER (timeout / quit)
END on server shutdown (Ctrl+C)
```
The server logs every transition as `FSM: A -> B`.

### 2.8 Messages

Wire format: one JSON object per line, UTF-8, terminated by `\n`:
```json
{"msg_type":"MOVE","player_id":"Player_1","payload":{"row":0,"col":2},"timestamp":1727000005}
```

| Message | Direction | Payload highlights |
|---|---|---|
| `CONNECT` | C -> S | `{}`; or `{"reconnect": true}` with `player_id` set to the alias |
| `LOBBY_WAIT` | S -> C | `message` |
| `GAME_START` | S -> C | `players`, `starting_player`, `assigned_id`, `scores` |
| `MOVE` | C -> S | `row`, `col` |
| `STATE_UPDATE` | S -> C | `board`, `next_turn` |
| `ERROR` | S -> C | `error_code`, `message` |
| `GAME_OVER` | S -> C | `result`, `winner`, `final_board`, `scores`, optional `reason` |
| `DISCONNECT` | C -> S | `reason` |
| `OPPONENT_DISCONNECTED` | S -> C | `player`, `grace_seconds`, `message` |
| `STATE_RESUME` | S -> C | `board`, `next_turn`, `scores`, `players`, `assigned_id`, `paused`, `resumed_player` |

Error codes: `MALFORMED_PACKET`, `INVALID_MOVE`, `NOT_YOUR_TURN`,
`NO_GAME_IN_PROGRESS`, `GAME_PAUSED`, `NOT_CONNECTED`, `ALREADY_CONNECTED`,
`SERVER_FULL`, `NO_SESSION`.

---

## 3. Test commands

Run everything from the folder containing `server.py` and `client.py`. Use
`echo $?` after a command to see its exit code. If port 8080 is busy, use any
other port from 1024-65535.

### 3.1 Argument parsing and help

```bash
python3 server.py -h
python3 client.py -h
python3 server.py                         # missing -p        -> usage error (exit 2)
python3 client.py -i localhost            # missing -p        -> usage error (exit 2)
python3 client.py -p 8080                 # missing -i        -> usage error (exit 2)
python3 server.py -p abc                  # not a number      -> error
python3 server.py -p 80                   # below 1024        -> error
python3 server.py -p 70000                # above 65535       -> error
python3 client.py -i localhost -p 80      # below 1024        -> error
python3 client.py -i localhost -p 8080 -n Player_3   # bad alias -> error
```

### 3.2 DNS and connection errors (no server needed)

```bash
python3 client.py -i fake.host.invalid -p 8080   # friendly DNS message, exit 1
python3 client.py -i localhost -p 9999           # "Could not connect", exit 1
```

### 3.3 Verify the bind address

```bash
python3 server.py -p 8080 &
ss -tlnp | grep 8080           # Linux: expect 0.0.0.0:8080
# macOS: lsof -iTCP:8080 -sTCP:LISTEN
kill %1
```

### 3.4 Normal game (three terminals, see Quick start)

Player 1 wins along the top row. Type these in order:

| Turn | Terminal | Input |
|---|---|---|
| 1 | Player 1 | `0 0` |
| 2 | Player 2 | `1 0` |
| 3 | Player 1 | `0 1` |
| 4 | Player 2 | `1 1` |
| 5 | Player 1 | `0 2` -> both see `GAME OVER`, scores update, new round starts |

**Draw game** (P1 = X, P2 = O), alternating starting with Player 1:
`0 0`, `0 1`, `0 2`, `1 1`, `1 0`, `1 2`, `2 1`, `2 0`, `2 2`.

### 3.5 Error handling in play

- **Occupied cell:** Player 1 plays `0 0`, Player 2 plays `0 0` -> `INVALID_MOVE`,
  Player 2 is asked again and the turn does not change.
- **Out-of-range input:** typing `5 5` is rejected locally by the client. To
  reach the server's check, use the netcat tests in 3.8.
- **Third client:** start a third `client.py` while two are connected ->
  `SERVER_FULL`.

### 3.6 Disconnect and reconnect

With the server on `-p 8080` and a game in progress (play one or two moves):

```bash
# a) Drop Player 1 abruptly: press Ctrl+C in Player 1's terminal
#    (or close the window, or: kill -9 <pid of that client.py>)
#    Server log:  Player_1 marked TEMPORARILY_DISCONNECTED (holding game for 60s)
#    Player 2:    "[!] Player_1 disconnected. Game paused for 60s ..."

# b) Rejoin within 60 seconds, in a new terminal:
python3 client.py -i localhost -p 8080 -n Player_1
#    Both clients print "=== GAME RESUMED ===" with the same board, scores
#    and active turn; play continues.
```

**Grace-period timeout** (short timer so you don't wait a minute):
```bash
python3 server.py -p 8080 -g 5
# start two clients, make a move, Ctrl+C one client, wait 5+ seconds
# -> the other client sees "You win! (opponent did not reconnect in time)"
python3 client.py -i localhost -p 8080 -n Player_1   # now fails: NO_SESSION
```

**Deliberate quit is still a forfeit:** type `q` in one client -> the other
client wins immediately, and there is no grace period.

### 3.7 Scripted two-client game (no typing)

Start the server, then run these two commands in separate terminals. The
sleeps keep each client's input in step with the turns.

```bash
(echo "0 0"; sleep 1; echo "0 1"; sleep 1; echo "0 2"; sleep 3) | python3 client.py -i localhost -p 8080
(sleep 0.5; echo "1 0"; sleep 1; echo "1 1"; sleep 4) | python3 client.py -i localhost -p 8080
```
Note that when a scripted client's input ends it quits, which forfeits any
round still in progress. That is expected.

### 3.8 Raw protocol tests with netcat

With the server running, send hand-written messages:

```bash
nc localhost 8080
```
Paste these lines one at a time:
```
{"msg_type":"CONNECT","player_id":"Player_1","payload":{},"timestamp":1}
not json at all
{"msg_type":"MOVE","payload":{}}
{"msg_type":"BOGUS","player_id":"Player_1","payload":{},"timestamp":2}
```
Expected: `LOBBY_WAIT`, then three `MALFORMED_PACKET` errors.

**Framing - two messages in one burst:**
```bash
printf '{"msg_type":"CONNECT","player_id":"x","payload":{},"timestamp":1}\n{"msg_type":"BOGUS","player_id":"x","payload":{},"timestamp":2}\n' | nc -q 2 localhost 8080
```
Expected: two replies (`LOBBY_WAIT` and `ERROR`). On macOS `nc` has no `-q`;
drop it and rely on a `sleep` in the pipe.

**Framing - one message split across packets:**
```bash
(printf '{"msg_type":"CONNECT","player_id":"x","pay'; sleep 1; printf 'load":{},"timestamp":1}\n'; sleep 2) | nc localhost 8080
```
Expected: a single `LOBBY_WAIT`, sent only after the second half arrives.

### 3.9 Code checks

```bash
python3 -m py_compile server.py client.py
grep -n "selectors\|setblocking(False)" server.py     # non-blocking multiplexing
grep -n "threading" server.py                         # expect no output
grep -nE "[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+" client.py   # no hardcoded IPs
python3 -m pycodestyle server.py client.py            # needs: pip install pycodestyle
```

### 3.10 Saving an execution log for submission

```bash
python3 server.py -p 8080 | tee server_log.txt
python3 client.py -i localhost -p 8080 | tee client1_log.txt
python3 client.py -i localhost -p 8080 | tee client2_log.txt
```

---

## 4. Notes

- `0.0.0.0` makes the server reachable from other machines on your network.
  That is required for the CML lab (clients on other subnets). On an
  untrusted network, stop the server when you are done.
- For the CML deployment, use the DNS name instead of `localhost`, e.g.
  `python3 client.py -i server.hendren.edu -p 8080`.
- Reconnecting is identified by player alias only, so during the grace period
  anyone who knows the alias could take that seat. This is fine for the course
  project; a session token would be the next step.
