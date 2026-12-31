-- Аварийный алерт, который не дошёл до Telegram, не теряется: он ложится в очередь алертов с
-- пометкой emergency, и бот шлёт его владельцу сразу, как Telegram ответит (app/bot/main.py: flush_alerts).
ALTER TABLE alert_queue ADD COLUMN emergency boolean NOT NULL DEFAULT false;
