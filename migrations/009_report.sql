-- Репортёр: вопрос читателя, который главред ставит выбранной истории (пусто — репортёр не
-- нужен), и досье у истории: question; ответ репортёра — answer, found, items; после проверки цитат кодом — kept,
-- dropped; error — задание репортёра не удалось (пост пишется по первоисточнику).
ALTER TABLE chief_picks ADD COLUMN research text NOT NULL DEFAULT '';
ALTER TABLE stories ADD COLUMN dossier jsonb;
