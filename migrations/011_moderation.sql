-- Карточка модерации — одно сообщение на историю (app/bot/moderation.py). Здесь — все карточки, что бот отправил:
-- новая карточка истории заменяет прежние (их удаляют), в files — file_id картинок по языкам для переключения языка.
CREATE TABLE moderation_cards (
    id          bigserial PRIMARY KEY,
    story_id    bigint NOT NULL REFERENCES stories,
    chat_id     bigint NOT NULL,
    message_id  bigint NOT NULL,
    files       jsonb NOT NULL DEFAULT '{}',
    created_at  timestamptz NOT NULL DEFAULT now(),
    replaced_at timestamptz,
    UNIQUE (chat_id, message_id)
);
CREATE INDEX moderation_cards_story_idx ON moderation_cards (story_id) WHERE replaced_at IS NULL;

-- Служебные алерты (не аварийные): worker и bot кладут сюда, bot отдаёт в чат ALERTS_CHAT_ID сразу, а без него —
-- одной тихой сводкой в день (app/alerts.py).
CREATE TABLE alert_queue (
    id         bigserial PRIMARY KEY,
    key        text NOT NULL,
    text       text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    sent_at    timestamptz
);
CREATE INDEX alert_queue_unsent_idx ON alert_queue (id) WHERE sent_at IS NULL;
