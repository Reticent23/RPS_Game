# RPS Arena as one container: the game, its bots, the web page and the mosquitto broker.
#   docker build -t rps-arena .
#   docker run -d --name rps-arena --restart unless-stopped -p 5000:5000 -v rps-arena-data:/data rps-arena
# or just run ./SERVER-START.sh, which does both and finds a free port by itself.
# players only need the web page (port 5000). the broker / tcp / udp game ports stay inside the container.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends mosquitto \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# never run as root: one plain user owns the data volume (host password, connection choice, broker files + log)
RUN useradd --create-home --uid 10001 rps && mkdir -p /data && chown rps:rps /data
USER rps

# RPS_SERVER=1: the host logs in with a password (shown in 'docker logs' on first start, or set RPS_HOST_PASSWORD)
ENV RPS_SERVER=1 RPS_DATA=/data PYTHONUNBUFFERED=1 RPS_WEB_HOST=0.0.0.0
VOLUME /data
EXPOSE 5000

# healthy = the page answers. docker (and SERVER-START.sh) wait for this
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/state', timeout=4)"

# serve = start everything, restart whatever crashes, follow the page's Connection switch, stop cleanly on docker stop
CMD ["python", "play.py", "serve"]
