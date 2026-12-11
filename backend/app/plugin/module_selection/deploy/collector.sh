#!/bin/sh
set -eu
umask 077
task_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$task_dir"
if [ ! -f .env ]; then
    cp .env.example .env
    printf '%s\n' 'Created .env. Set the backend API URL and backup path, then run this script again.'
    exit 2
fi
case "${1:-start}" in
    prepare)
        docker compose build collector
        docker compose run --rm -it collector python -m module_selection.collection.credentials --file /data/private/credentials.json
        ;;
    credentials)
        docker compose stop collector
        docker compose run --rm -it collector python -m module_selection.collection.credentials --file /data/private/credentials.json
        printf '%s\n' 'Credentials saved. Run: sh collector.sh start'
        ;;
    start) docker compose up -d collector ;;
    replace) docker compose up -d --no-deps --no-build --force-recreate collector ;;
    backup) docker compose --profile backup up -d backup ;;
    status) docker compose --profile backup ps ;;
    logs) docker compose logs --tail 100 -f collector ;;
    stop) docker compose --profile backup stop ;;
    *) printf '%s\n' 'Usage: sh collector.sh prepare|credentials|start|replace|backup|status|logs|stop'; exit 2 ;;
esac
