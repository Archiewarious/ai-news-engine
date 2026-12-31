#!/bin/bash
# Обновление на сервере: свежий код, сборка образов, бэкап базы, миграции, перезапуск. Миграции — отдельным
# `run --rm migrate` до `up -d`: провал останавливает обновление, и сервисы остаются на старой версии.
#   deploy/update.sh              — из любого каталога
# На сервере иногда правят прямо в рабочей копии: незакоммиченное или незапушенное — отказ,
# чтобы pull не смешал чужие правки и ничего не потерялось.
set -euo pipefail

# Тело в функции, а вызов и exit — в одной строке: bash дочитывает скрипт по ходу выполнения, а git pull может
# переписать этот файл. Поэтому новая версия update.sh, пришедшая с pull, действует со следующего запуска.
main() {
    cd "$(dirname "$0")/.."

    echo "== git pull"
    if ! { git diff --quiet && git diff --cached --quiet; }; then
        echo "есть незакоммиченные правки — закоммитьте или уберите их (git status)" >&2
        exit 1
    fi
    git fetch -q
    # Отдельным присваиванием: если у ветки нет upstream, rev-list падает и set -e останавливает скрипт.
    ahead=$(git rev-list '@{u}..HEAD')
    if [ -n "$ahead" ]; then
        echo "есть незапушенные коммиты — git push или git pull --rebase вручную" >&2
        exit 1
    fi
    git pull --ff-only || { echo "сервер и origin разошлись — разберитесь вручную" >&2; exit 1; }

    echo "== сборка"
    docker compose build

    # На первом деплое базы ещё нет — бэкапить нечего. Провал бэкапа останавливает обновление (set -e).
    echo "== бэкап"
    if [ -n "$(docker compose ps --status running -q postgres)" ]; then
        deploy/backup.sh
    else
        echo "postgres не запущен — бэкап пропущен (первый деплой?)"
    fi

    # Провал миграции останавливает обновление (set -e). postgres compose поднимет сам (depends_on у migrate).
    echo "== миграции"
    docker compose run --rm migrate

    echo "== перезапуск"
    docker compose up -d --remove-orphans || { docker compose ps -a; exit 1; }

    echo "== состояние"
    docker compose ps -a
}

main "$@"; exit $?
