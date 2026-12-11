#!/bin/sh
# SERVER-REMOVE.sh -- take RPS Arena off this server completely: the container, the image and its data (host password,
# connection choice, logs). nothing else on the server is touched.   sh SERVER-REMOVE.sh
NAME=rps-arena
docker rm -f "$NAME" >/dev/null 2>&1 && echo "removed the container"
docker rmi "$NAME" >/dev/null 2>&1 && echo "removed the image"
docker volume rm "$NAME-data" >/dev/null 2>&1 && echo "removed the saved data"
echo "RPS Arena is gone from this server."
