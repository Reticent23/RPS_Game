# RPS Arena

A rock-paper-scissors game played over the network. Five bots, each with its own strategy, play every round, and anyone on the same network can join from a browser. The game can run over three kinds of connection, MQTT, TCP or UDP, and a Learn mode shows what the network is doing while you play.

![The arena](screenshots/arena.png)

## What it shows

- **Three connections, one game.** MQTT goes through a broker, TCP connects each player straight to the game server, and UDP sends single packets with a packet-loss slider.
- **Security.** Each player can only publish under their own name: the broker's ACL (or the game server, for TCP and UDP) blocks anything else. UDP packets have to carry a session key.
- **Bot strategies.** random, beat_last, frequency, markov and a local AI bot.
- **Learn mode.** Explains every message, the bots' reasons and where the time went in each round.

![Playing a round](screenshots/playing.png)

![Learn mode](screenshots/learn.png)

## Setup (once, Windows)

1. Download the repo as a zip, right-click it and choose Extract All. Do not run it from inside the zip.
2. Double-click `INSTALL.bat`. If something is missing, type `y` and accept the prompts.
   If Windows warns about the file: More info, then Run anyway.
   If something does not install, run `INSTALL.bat` again.

## Play

1. Double-click `PLAY.bat`. The first time it asks for admin to open port 5000 on your network.
   (You can click No if you only play on your own PC.)
2. The game page opens in your browser. If not, go to http://127.0.0.1:5000
3. Type a name and press Join, then pick a move each round.
4. Others on the same network: open the link `PLAY.bat` prints. They install nothing.
5. `PLAY.bat` asks B (browser) or T (terminal). With T you play in the `PLAY.bat` window:
   type r, p or s and press Enter each round; q + Enter ends the game.
   Others can play in a terminal too: `python terminal_play.py --server http://GAME-PC-IP:5000`
6. Connection: switch between MQTT, TCP and UDP on the game PC's page under Game settings,
   or start with `python play.py --transport tcp` (or `udp` / `mqtt`).
7. Learn (menu at the top): explains what the network is doing. While it is on, the game plays slower.

## Stop

1. Press Enter in the `PLAY.bat` window (terminal mode: type q and press Enter).
2. Double-click `CLOSE-FIREWALL.bat`.
   If the window was closed by accident, run in a terminal in this folder: `.\PLAY.bat stop`

## Problems

- "port ... is already in use": run `.\PLAY.bat stop`, then try again.
- Other PCs cannot connect: run `NETWORK-FIREWALL.bat`. Some school Wi-Fi blocks PC-to-PC traffic.
- The erin bot (GenAI) needs LM Studio running qwen3-4b. Without it that bot plays random.

## Running it on a server

See `README-SERVER.txt` (Docker).
