-- Начальная схема. Время — timestamptz (UTC).
-- Ничего тематического: post_type, entity — свободный текст (их проверяет паспорт), у лимитов частоты каналов
-- нет значений по умолчанию (их кладёт sync_passport из topics/_defaults.yaml и паспорта).

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE topics (
    id            serial PRIMARY KEY,
    slug          text NOT NULL UNIQUE,
    name          text NOT NULL,
    passport      jsonb,                      -- снимок паспорта topics/<slug>/passport.yaml
    passport_hash text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);

-- Одна строка = тема × язык × площадка; создаётся и обновляется из паспорта.
CREATE TABLE channels (
    id                 serial PRIMARY KEY,
    topic_id           int NOT NULL REFERENCES topics,
    lang               text NOT NULL CHECK (lang IN ('uk', 'ru', 'es', 'en')),
    platform           text NOT NULL CHECK (platform IN ('telegram', 'threads')),
    external_id        text,                  -- chat_id канала / user id Threads
    username           text,                  -- для t.me/s/ (метрики)
    bot_key            text,                  -- имя переменной окружения с токеном бота
    timezone           text NOT NULL,         -- IANA
    slots              time[] NOT NULL,       -- местное время
    quiet_from         time NOT NULL,
    quiet_to           time NOT NULL,
    max_per_day        int NOT NULL,
    max_loud_per_day   int NOT NULL,
    max_silent_per_day int NOT NULL,
    autopilot          jsonb NOT NULL DEFAULT '{}',   -- {"<тип поста>": bool}; меняет только бот
    paused             bool NOT NULL DEFAULT false,   -- меняет только бот
    active             bool NOT NULL DEFAULT true,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    UNIQUE (topic_id, lang, platform)
);

-- Токены Threads меняются при продлении, поэтому в базе.
CREATE TABLE platform_tokens (
    channel_id   int PRIMARY KEY REFERENCES channels,
    access_token text NOT NULL,
    expires_at   timestamptz,
    refreshed_at timestamptz
);

CREATE TABLE sources (
    id             serial PRIMARY KEY,
    topic_id       int NOT NULL REFERENCES topics,
    kind           text NOT NULL CHECK (kind IN ('rss', 'html_list', 'page_watch', 'hn', 'tg_web')),
    url            text NOT NULL,
    name           text NOT NULL,
    trust          text NOT NULL CHECK (trust IN ('official', 'primary', 'secondary', 'idea')),
    entity         text,                      -- метка для весов; значения задаёт тема
    post_type_hint text,                      -- тип из паспорта
    fast           bool NOT NULL DEFAULT false,
    must_not_miss  bool NOT NULL DEFAULT false,
    poll_minutes   int NOT NULL CHECK (poll_minutes > 0),
    config         jsonb NOT NULL DEFAULT '{}',
    active         bool NOT NULL DEFAULT true,
    etag           text,
    last_modified  text,
    last_polled_at timestamptz,
    last_ok_at     timestamptz,
    fail_count     int NOT NULL DEFAULT 0,
    last_error     text,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (topic_id, url)
);

-- page_watch: последние версии страницы.
CREATE TABLE page_snapshots (
    id           bigserial PRIMARY KEY,
    source_id    int NOT NULL REFERENCES sources,
    fetched_at   timestamptz NOT NULL DEFAULT now(),
    content_hash text NOT NULL,
    text         text NOT NULL
);
CREATE INDEX page_snapshots_source_idx ON page_snapshots (source_id, fetched_at DESC);

CREATE TABLE stories (
    id              bigserial PRIMARY KEY,
    topic_id        int NOT NULL REFERENCES topics,
    status          text NOT NULL DEFAULT 'collected' CHECK (status IN (
                        'collected', 'selected', 'written', 'checked', 'approved', 'published',
                        'discarded', 'duplicate', 'rejected', 'expired', 'failed')),
    post_type       text,                     -- тип из паспорта темы
    urgent          bool NOT NULL DEFAULT false,
    score           smallint,
    why             text,                     -- почему интересно (для карточки модерации)
    title           text NOT NULL,
    primary_url     text,
    image_url       text,
    fact_card       jsonb,
    fresh_until     timestamptz,
    duplicate_of    bigint REFERENCES stories,
    reason          text,
    approved_by     text,                     -- telegram user id или 'autopilot'
    card_message_id bigint,                   -- карточка модерации отправлена
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    published_at    timestamptz
);
CREATE INDEX stories_status_idx ON stories (status);
CREATE INDEX stories_topic_created_idx ON stories (topic_id, created_at);
CREATE INDEX stories_title_trgm_idx ON stories USING gin (title gin_trgm_ops);

CREATE TABLE raw_items (
    id            bigserial PRIMARY KEY,
    source_id     int NOT NULL REFERENCES sources,
    external_key  text NOT NULL,              -- id из ленты, иначе нормализованный URL
    url           text,
    url_canonical text,
    title         text,
    text          text,
    published_at  timestamptz,
    fetched_at    timestamptz NOT NULL DEFAULT now(),
    images        jsonb NOT NULL DEFAULT '[]',
    links         jsonb NOT NULL DEFAULT '[]',
    status        text NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'skipped', 'clustered')),
    story_id      bigint REFERENCES stories,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_id, external_key)
);
CREATE INDEX raw_items_status_idx ON raw_items (status);
CREATE INDEX raw_items_story_idx ON raw_items (story_id);
CREATE INDEX raw_items_url_canonical_idx ON raw_items (url_canonical);

-- Один черновик на историю × язык.
CREATE TABLE drafts (
    id            bigserial PRIMARY KEY,
    story_id      bigint NOT NULL REFERENCES stories,
    lang          text NOT NULL CHECK (lang IN ('uk', 'ru', 'es', 'en')),
    status        text NOT NULL DEFAULT 'pending' CHECK (status IN (
                      'pending', 'written', 'passed', 'dropped', 'approved', 'rejected')),
    model         text,
    telegram_html text,
    threads_text  text,
    gloss_ru      text,                       -- пересказ для языков не из OWNER_LANGS
    check_report  jsonb,                      -- проверки кодом и критик
    attempts      smallint NOT NULL DEFAULT 0,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (story_id, lang)
);
CREATE INDEX drafts_status_idx ON drafts (status);
CREATE INDEX drafts_telegram_html_trgm_idx ON drafts USING gin (telegram_html gin_trgm_ops);

-- Одна публикация на черновик × канал; отправка «не больше одного раза».
CREATE TABLE publications (
    id          bigserial PRIMARY KEY,
    draft_id    bigint NOT NULL REFERENCES drafts,
    channel_id  int NOT NULL REFERENCES channels,
    status      text NOT NULL DEFAULT 'planned' CHECK (status IN (
                    'planned', 'sending', 'sent', 'failed', 'expired', 'unknown')),
    planned_at  timestamptz,
    loud        bool NOT NULL DEFAULT true,
    sent_at     timestamptz,
    external_id text,                         -- message_id / id медиа Threads
    permalink   text,
    error       text,
    attempts    smallint NOT NULL DEFAULT 0,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (draft_id, channel_id)
);
CREATE INDEX publications_status_idx ON publications (status, planned_at);
CREATE INDEX publications_channel_sent_idx ON publications (channel_id, sent_at);

-- Каждое обращение к Claude.
CREATE TABLE llm_jobs (
    id                 bigserial PRIMARY KEY,
    kind               text NOT NULL,         -- select | card | write | gloss | critic | rules
    story_id           bigint REFERENCES stories,
    lang               text CHECK (lang IN ('uk', 'ru', 'es', 'en')),
    model              text NOT NULL,
    mode               text NOT NULL CHECK (mode IN ('batch', 'sync')),
    status             text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'submitted', 'done', 'error')),
    urgent             bool NOT NULL DEFAULT false,
    deadline_at        timestamptz NOT NULL,
    batch_id           text,
    request            jsonb,
    response           jsonb,
    input_tokens       int,
    output_tokens      int,
    cache_read_tokens  int,
    cache_write_tokens int,
    cost_usd           numeric(10, 5),
    attempts           smallint NOT NULL DEFAULT 0,
    error              text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    finished_at        timestamptz
);
CREATE INDEX llm_jobs_status_idx ON llm_jobs (status, mode);
CREATE INDEX llm_jobs_story_idx ON llm_jobs (story_id);
CREATE INDEX llm_jobs_batch_idx ON llm_jobs (batch_id) WHERE batch_id IS NOT NULL;
CREATE INDEX llm_jobs_finished_idx ON llm_jobs (finished_at);

-- Причины отказов и правок владельца.
CREATE TABLE feedback (
    id          bigserial PRIMARY KEY,
    story_id    bigint NOT NULL REFERENCES stories,
    lang        text CHECK (lang IN ('uk', 'ru', 'es', 'en')),
    reason_code text,
    text        text,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- Правила, выученные из отказов.
CREATE TABLE style_rules (
    id           serial PRIMARY KEY,
    topic_id     int NOT NULL REFERENCES topics,
    lang         text CHECK (lang IN ('uk', 'ru', 'es', 'en')),   -- NULL = для всех языков
    rule         text NOT NULL,
    status       text NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed', 'active', 'rejected')),
    feedback_ids bigint[] NOT NULL DEFAULT '{}',
    created_at   timestamptz NOT NULL DEFAULT now(),
    decided_at   timestamptz
);

-- Снимки метрик поста во времени.
CREATE TABLE post_metrics (
    publication_id bigint NOT NULL REFERENCES publications,
    measured_at    timestamptz NOT NULL,
    views          int,
    reactions      int,
    forwards       int,
    replies        int,
    reposts        int,
    likes          int,
    PRIMARY KEY (publication_id, measured_at)
);

CREATE TABLE channel_daily (
    channel_id  int NOT NULL REFERENCES channels,
    day         date NOT NULL,
    subscribers int,
    joins       int NOT NULL DEFAULT 0,
    leaves      int NOT NULL DEFAULT 0,
    PRIMARY KEY (channel_id, day)
);

-- Вступления и выходы без user id.
CREATE TABLE member_events (
    id         bigserial PRIMARY KEY,
    channel_id int NOT NULL REFERENCES channels,
    kind       text NOT NULL CHECK (kind IN ('join', 'leave')),
    at         timestamptz NOT NULL
);
CREATE INDEX member_events_channel_at_idx ON member_events (channel_id, at);

-- paused, publish_mode, сердцебиение worker, метки алертов и т. п.
CREATE TABLE settings (
    key        text PRIMARY KEY,
    value      jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
