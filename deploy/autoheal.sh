#!/bin/bash
# Сторож для работы без присмотра. Раз в 10 минут из cron пользователя
# (строка в шапке ниже) перезапускает сервис AI News Engine, который завис, а не упал (упавший поднимает сам Docker:
# restart: unless-stopped):
#   - контейнер в состоянии unhealthy (healthcheck worker и screenshot);
#   - worker жив, но не пишет сердцебиение (settings.worker_heartbeat) дольше STALE_MIN минут;
#   - контейнер сервиса не запущен (exited) — `up -d` только этого сервиса.
# Не чаще одного перезапуска сервиса в COOLDOWN_MIN минут, чтобы не крутить вечный цикл; всё — в logs/autoheal.log.
# Других проектов на сервере не касается: только `docker compose` в папке AI News Engine.
#   crontab:  */10 * * * * /path/to/ai-news-engine/deploy/autoheal.sh >/dev/null 2>&1
#   проверка: DRY_RUN=1 deploy/autoheal.sh   (пишет, что сделал бы, ничего не перезапускает)
set -uo pipefail

PROJECT=$(cd "$(dirname "$0")/.." && pwd)
LOG="$PROJECT/logs/autoheal.log"
STATE="$PROJECT/logs/autoheal.state"
STALE_MIN=${STALE_MIN:-15}
COOLDOWN_MIN=${COOLDOWN_MIN:-30}
DRY_RUN=${DRY_RUN:-0}
SERVICES="worker bot postgres screenshot"
cd "$PROJECT" || exit 1
mkdir -p "$(dirname "$LOG")"
touch "$STATE"

log() { echo "$(date -u +%FT%TZ) $*" >> "$LOG"; }

# Идёт выкат (deploy/update.sh держит сборку и перезапуск) — не мешаем.
if pgrep -f "deploy/update.sh" > /dev/null; then
    exit 0
fi

restart() {   # $1 — сервис, $2 — причина
    local svc=$1 why=$2 now last
    now=$(date +%s)
    last=$(grep "^$svc " "$STATE" | tail -1 | cut -d' ' -f2)
    if [ -n "$last" ] && [ $((now - last)) -lt $((COOLDOWN_MIN * 60)) ]; then
        log "$svc: $why — перезапуск был $(( (now - last) / 60 )) мин назад, жду"
        return
    fi
    if [ "$DRY_RUN" = "1" ]; then
        log "DRY_RUN $svc: $why — перезапустил бы"
        return
    fi
    log "$svc: $why — перезапускаю"
    if docker compose up -d --no-deps --force-recreate "$svc" >> "$LOG" 2>&1; then
        grep -v "^$svc " "$STATE" > "$STATE.tmp"; echo "$svc $now" >> "$STATE.tmp"; mv "$STATE.tmp" "$STATE"
    else
        log "$svc: перезапуск не удался"
    fi
}

for svc in $SERVICES; do
    id=$(docker compose ps -a -q "$svc" 2>/dev/null)
    if [ -z "$id" ]; then
        restart "$svc" "контейнера нет"
        continue
    fi
    status=$(docker inspect -f '{{.State.Status}}' "$id" 2>/dev/null)
    health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$id" 2>/dev/null)
    if [ "$status" != "running" ]; then
        restart "$svc" "состояние $status"
    elif [ "$health" = "unhealthy" ]; then
        restart "$svc" "unhealthy"
    fi
done

# Сердцебиение worker: зависший цикл при живом контейнере healthcheck может не заметить.
age=$(docker compose exec -T postgres psql -U ai_news_engine -d ai_news_engine -tAc \
    "SELECT extract(epoch FROM now() - (value #>> '{}')::timestamptz)::int FROM settings WHERE key = 'worker_heartbeat'" \
    2>/dev/null | tr -d '[:space:]')
if [ -n "$age" ] && [ "$age" -gt $((STALE_MIN * 60)) ] 2>/dev/null; then
    restart worker "сердцебиения нет $((age / 60)) мин"
fi
exit 0
