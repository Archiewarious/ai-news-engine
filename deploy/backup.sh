#!/bin/bash
# Бэкап базы: pg_dump (custom-формат, сжатый) → backups/ в корне репозитория, хранится 14 последних.
# Если в deploy/backup.env задан OFFSITE_URL — ещё копия в Oracle Object Storage (ai-news-engine/daily/) с проверкой MD5.
# Запускается таймером ai-news-engine-backup.timer от пользователя из юнита (он в группе docker, sudo не нужен)
# и из deploy/update.sh перед перезапуском. Проверка восстановления — deploy/restore-check.sh.
set -euo pipefail

PROJECT=$(cd "$(dirname "$0")/.." && pwd)
BACKUP_DIR="$PROJECT/backups"
KEEP=14

# Ссылка на запись в бакет — в deploy/backup.env (не в git; образец — backup.env.example). Нет файла — без офсайта.
OFFSITE_URL=
if [ -f "$PROJECT/deploy/backup.env" ]; then
    # shellcheck source=backup.env.example
    source "$PROJECT/deploy/backup.env"
fi

stamp=$(date -u +%Y%m%d-%H%M)
file="$BACKUP_DIR/ai-news-engine-$stamp.dump"

# В дампе токены Threads — файлы и каталог только для владельца.
umask 077
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

# Таймер и update.sh могут сойтись по времени — второй запуск отказывается, а не пишет в тот же .tmp.
exec 9>"$BACKUP_DIR/.lock"
flock -n 9 || { echo "бэкап уже идёт" >&2; exit 1; }

trap 'rm -f "$file.tmp"' EXIT
cd "$PROJECT"
docker compose exec -T postgres pg_dump -U ai_news_engine -Fc --no-owner ai_news_engine > "$file.tmp"
mv "$file.tmp" "$file"
size=$(du -h "$file" | cut -f1)

offsite="нет (OFFSITE_URL не задан)"
if [ -n "$OFFSITE_URL" ]; then
    # Ссылка «только запись» (pre-authenticated request): прочитать или удалить копии по ней нельзя.
    # Хранение — правило бакета. MD5 из ответа сверяем: копия дошла целой.
    # В ссылке токен: не печатаем её и не кладём в argv curl (виден в ps) — передаём конфигом через stdin.
    object="ai-news-engine/daily/$(basename "$file")"
    want=$(openssl dgst -md5 -binary "$file" | base64)
    got=$(curl -sS --fail --retry 3 --max-time 300 -D - -o /dev/null -T "$file" -K - \
              <<< "url = \"$OFFSITE_URL$object\"" \
          | tr -d '\r' | awk -F': ' 'tolower($1) == "opc-content-md5" {print $2}')
    if [ "$got" != "$want" ]; then
        echo "офсайт-копия $object не подтверждена: MD5 файла $want, в ответе ${got:-нет}" >&2
        exit 1
    fi
    offsite=$object
else
    echo "внимание: OFFSITE_URL не задан — копия только на этом сервере" >&2
fi

# Имена содержат время UTC — сортировка по имени и есть сортировка по дате.
printf '%s\n' "$BACKUP_DIR"/ai-news-engine-*.dump | sort -r | tail -n +$((KEEP + 1)) | xargs -r rm -f --

echo "backup ok: $file ($size), offsite: $offsite"
