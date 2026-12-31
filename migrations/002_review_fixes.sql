-- Правки схемы.

-- Когда отправлена карточка модерации: срочное напоминание и эскалация, отчёт «до карточки».
-- Пишется вместе с card_message_id одним UPDATE.
ALTER TABLE stories ADD COLUMN card_sent_at timestamptz;

-- Громкость решает планировщик и передаёт явно; молчаливое «громко» по умолчанию скрыло бы его ошибку.
ALTER TABLE publications ALTER COLUMN loud DROP DEFAULT;

-- Список языков — в одном месте, а не в пяти CHECK. NULL домен пропускает: где lang был необязателен, так и осталось.
CREATE DOMAIN lang_code AS text CHECK (VALUE IN ('uk', 'ru', 'es', 'en'));
ALTER TABLE channels    DROP CONSTRAINT channels_lang_check,    ALTER COLUMN lang TYPE lang_code;
ALTER TABLE drafts      DROP CONSTRAINT drafts_lang_check,      ALTER COLUMN lang TYPE lang_code;
ALTER TABLE llm_jobs    DROP CONSTRAINT llm_jobs_lang_check,    ALTER COLUMN lang TYPE lang_code;
ALTER TABLE feedback    DROP CONSTRAINT feedback_lang_check,    ALTER COLUMN lang TYPE lang_code;
ALTER TABLE style_rules DROP CONSTRAINT style_rules_lang_check, ALTER COLUMN lang TYPE lang_code;

-- Склейка выбирает сырьё 'new' по источникам темы; таких строк мало, а всего сырья — много.
CREATE INDEX raw_items_new_idx ON raw_items (source_id) WHERE status = 'new';

-- Ключ входит в UNIQUE-индекс, а строка btree-индекса — не больше ~2700 байт. Считаем байты, не знаки:
-- 1001 кириллический знак — уже 2002 байта. Длинные ключи save_items заменяет на sha256:<hex>.
ALTER TABLE raw_items ADD CONSTRAINT raw_items_external_key_len CHECK (octet_length(external_key) <= 2000);
