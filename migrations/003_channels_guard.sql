-- Страж каналов: паспорт проверяет то же самое, база — последний рубеж (две темы с одним chat_id
-- паспорт одной темы не увидит).

-- Один чат или аккаунт площадки — у одного активного канала, во всех темах сразу.
CREATE UNIQUE INDEX channels_active_external_id_uq ON channels (platform, external_id) WHERE active;

-- Активному каналу нужен id: без него публиковать некуда.
ALTER TABLE channels ADD CONSTRAINT channels_active_external_id CHECK (NOT active OR external_id IS NOT NULL);
