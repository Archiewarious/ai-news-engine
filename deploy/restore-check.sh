#!/bin/bash
# Проверка бэкапа: восстановить дамп в отдельную базу channelworks_restore_check внутри контейнера postgres,
# показать число строк в главных таблицах, удалить базу (и при ошибке тоже). Боевую базу не трогает.
# Использование: deploy/restore-check.sh [backups/channelworks-YYYYMMDD-HHMM.dump]  (по умолчанию — свежайший)
set -euo pipefail

PROJECT=$(cd "$(dirname "$0")/.." && pwd)
db=channelworks_restore_check

if [ $# -gt 0 ]; then
    file=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
else
    # Имена содержат время UTC — последний по имени и есть свежайший.
    file=$(printf '%s\n' "$PROJECT"/backups/channelworks-*.dump | sort | tail -n 1)
fi
if [ ! -f "$file" ]; then
    echo "дамп не найден: $file" >&2
    exit 1
fi

cd "$PROJECT"
PSQL=(docker compose exec -T postgres psql -U channelworks -d postgres -v ON_ERROR_STOP=1 -qAt)

drop_db() { "${PSQL[@]}" -c "DROP DATABASE IF EXISTS $db WITH (FORCE);"; }
trap 'echo "restore check FAILED, удаляю $db" >&2; drop_db || true' EXIT

drop_db
"${PSQL[@]}" -c "CREATE DATABASE $db;"
docker compose exec -T postgres pg_restore -U channelworks -d "$db" --no-owner --exit-on-error < "$file"
echo "restored $file into $db:"
docker compose exec -T postgres psql -U channelworks -d "$db" -v ON_ERROR_STOP=1 -At -c "
  SELECT 'stories ' || count(*) FROM stories UNION ALL
  SELECT 'publications ' || count(*) FROM publications UNION ALL
  SELECT 'raw_items ' || count(*) FROM raw_items UNION ALL
  SELECT 'schema_migrations ' || count(*) FROM schema_migrations;"

drop_db
trap - EXIT
echo "restore check ok, $db dropped"
