-- Индексы горячих запросов минутных циклов и удаление тех,
-- которые ни одному запросу не нужны (−2 МБ, половина объёма индексов). Уникальные индексы «одна активная задача» и
-- «одна живая карточка» — не здесь: сначала проверка дублей на сервере.

-- Не используются: похожие посты публикатор ищет среди отправок канала за 7 дней (сначала канал и дата, потом %),
-- склейка по заголовку — среди историй темы за окно; finished_at только пишется; сырьё 'new' — raw_items_new_idx.
DROP INDEX drafts_telegram_html_trgm_idx;
DROP INDEX stories_title_trgm_idx;
DROP INDEX llm_jobs_finished_idx;
DROP INDEX raw_items_status_idx;

-- Расход за сутки и месяц — каждые 30 с (app/llm/jobs.py: spend_since, month_spend).
CREATE INDEX llm_jobs_updated_idx ON llm_jobs (updated_at) INCLUDE (cost_usd);
-- «Сегодня начато» и ёмкость дня — каждую минуту на тему (app/pipeline/edit.py: written_today).
CREATE INDEX llm_jobs_kind_created_idx ON llm_jobs (kind, created_at);
-- Живые истории темы по статусу — в каждом шаге конвейера.
CREATE INDEX stories_live_idx ON stories (topic_id, status)
  WHERE status NOT IN ('discarded', 'duplicate', 'rejected', 'expired', 'failed', 'published');
-- «Не вышла» в боте — каждые 20 с (app/bot/main.py: send_cards).
CREATE INDEX stories_not_out_idx ON stories (id) WHERE status = 'discarded' AND card_message_id IS NULL;
-- Выборы запуска и запуск по заданию главреда.
CREATE INDEX chief_picks_run_idx ON chief_picks (run_id);
CREATE INDEX chief_runs_job_idx ON chief_runs (job_id);

-- Сырьё склеенных историй — в основной (так делает главред при выборе; сюда — то, что пришло к склеенной позже по
-- тому же адресу): выборка сырья истории больше не смотрит склеенные (без OR, edit._ITEMS).
UPDATE raw_items r SET story_id = s.duplicate_of, updated_at = now()
  FROM stories s WHERE r.story_id = s.id AND s.status = 'duplicate' AND s.duplicate_of IS NOT NULL;
