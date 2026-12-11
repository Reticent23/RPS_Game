RPS ARENA ON A SERVER (DOCKER)

Needs: a Linux server with Docker. Nothing else: Python, the broker and the libraries are all inside.

START (or update after changing files)
  sh SERVER-START.sh
  It builds the game, starts it, picks a free port if 5000 is taken, waits until the page answers,
  then prints the address for players and the host password.
  It restarts by itself after a crash or a server reboot.

PLAYERS
  Open the printed address in a browser, type a name, press Join. Only the web page port is open to
  the network; the broker and the game's TCP/UDP ports stay inside the container.

HOST (Game settings: first-to, round time, bots, Connection MQTT/TCP/UDP, UDP packet loss)
  Open the same page, scroll to the bottom, log in with the host password.
  The password is printed by SERVER-START.sh and in:  docker logs rps-arena
  Choose your own instead:  RPS_HOST_PASSWORD=yourpassword sh SERVER-START.sh

USEFUL
  docker logs -f rps-arena     what it is doing (setup decisions, restarts, players)
  docker stop rps-arena        stop it          docker start rps-arena   start it again
  PORT=8080 sh SERVER-START.sh start looking for a free port from 8080

REMOVE EVERYTHING
  sh SERVER-REMOVE.sh
  Removes the container, the image and its saved data. Nothing else on the server is touched.

With docker compose instead:  docker compose up -d --build     (remove: docker compose down -v)
