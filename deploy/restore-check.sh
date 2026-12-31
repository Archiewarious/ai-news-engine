#!/bin/bash
# Проверка бэкапа: восстановить дамп в отдельную базу ai_news_engine_restore_check внутри контейнера postgres,
# показать число строк в главных таблицах, удалить базу (и при ошибке тоже). Боевую базу не трогает.
# Использование: deploy/restore-check.sh [backups/ai-news-engine-YYYYMMDD-HHMM.dump]  (по умолчанию — свежайший)
set -euo pipefail

PROJECT=$(cd "$(dirname "$0")/.." && pwd)
db=ai_news_engine_restore_check

if [ $# -gt 0 ]; then
    file=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
else
    # Имена содержат время UTC — последний по имени и есть свежайший.
    file=$(printf '%s\n' "$PROJECT"/backups/ai-news-engine-*.dump | sort | tail -n 1)
fi
if [ ! -f "$file" ]; then
    echo "дамп не найден: $file" >&2
    exit 1
fi

cd "$PROJECT"
PSQL=(docker compose exec -T postgres psql -U ai_news_engine -d postgres -v ON_ERROR_STOP=1 -qAt)

drop_db() { "${PSQL[@]}" -c "DROP DATABASE IF EXISTS $db WITH (FORCE);"; }
trap 'echo "restore check FAILED, удаляю $db" >&2; drop_db || true' EXIT

drop_db
"${PSQL[@]}" -c "CREATE DATABASE $db;"
docker compose exec -T postgres pg_restore -U ai_news_engine -d "$db" --no-owner --exit-on-error < "$file"
echo "restored $file into $db:"
docker compose exec -T postgres psql -U ai_news_engine -d "$db" -v ON_ERROR_STOP=1 -At -c "
  SELECT 'stories ' || count(*) FROM stories UNION ALL
  SELECT 'publications ' || count(*) FROM publications UNION ALL
  SELECT 'raw_items ' || count(*) FROM raw_items UNION ALL
  SELECT 'schema_migrations ' || count(*) FROM schema_migrations;"

drop_db
trap - EXIT
echo "restore check ok, $db dropped"
