-- Звук по оценке: обычная история выходит со звуком, только если её оценка не ниже min_loud_score канала, иначе
-- тихо. Значение — из frequency паспорта (умолчание в topics/_defaults.yaml); 0 до первой синхронизации паспорта.
ALTER TABLE channels ADD COLUMN min_loud_score int NOT NULL DEFAULT 0;
