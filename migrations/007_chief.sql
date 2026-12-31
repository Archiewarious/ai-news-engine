-- Фильтр и главред.
-- stories.on_topic — ответ фильтра: NULL — ещё не смотрели, true — по теме (кандидат главреда), false — шум
-- (такая история сразу `discarded`).
ALTER TABLE stories ADD COLUMN on_topic boolean;

-- Запуск главреда. run_key — «слот:время UTC» или «urgent:id истории»: один запуск на ключ. story_ids — кандидаты,
-- показанные главреду (по ним видно, какую историю он уже видел); job_id — задание в llm_jobs (ответ, токены,
-- стоимость лежат там).
CREATE TABLE chief_runs (
    id         bigserial PRIMARY KEY,
    topic_id   int NOT NULL REFERENCES topics,
    run_key    text NOT NULL,
    trigger    text NOT NULL CHECK (trigger IN ('slot', 'urgent')),
    story_ids  bigint[] NOT NULL DEFAULT '{}',
    job_id     bigint REFERENCES llm_jobs,
    skipped    jsonb NOT NULL DEFAULT '[]',     -- заметные истории, которые главред не взял: [{id, why_not}]
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (topic_id, run_key)
);

-- Выбор главреда. story_id — основная история события; merged_ids — истории, склеенные в неё (у них status =
-- 'duplicate', duplicate_of = story_id, а сырьё перенесено в основную). first_hand — среди источников есть
-- official/primary; primary_needed — какой первоисточник нужен, если его нет.
CREATE TABLE chief_picks (
    id             bigserial PRIMARY KEY,
    run_id         bigint NOT NULL REFERENCES chief_runs,
    story_id       bigint NOT NULL REFERENCES stories,
    merged_ids     bigint[] NOT NULL DEFAULT '{}',
    sources        int NOT NULL,                -- сырья в склеенной истории
    post_type      text NOT NULL,
    loud           boolean NOT NULL,
    urgent         boolean NOT NULL,
    first_hand     boolean NOT NULL,
    why            text NOT NULL,
    primary_needed text NOT NULL DEFAULT '',
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX chief_picks_story_idx ON chief_picks (story_id);
CREATE INDEX chief_picks_created_idx ON chief_picks (created_at);

-- Отбор с оценкой (вид `select`) заменён фильтром (вид `filter`): стоящие задания старого вида закрываем — их истории
-- (`collected`, on_topic пуст) отфильтрует новый шаг. Уже отправленные в пакеты оплачены, их ответ только учтётся.
UPDATE llm_jobs SET status = 'error', error = 'заменён новым фильтром', finished_at = now(), updated_at = now()
WHERE kind = 'select' AND status IN ('queued', 'submitted');
