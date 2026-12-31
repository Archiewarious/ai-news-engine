-- Звук выбирает владелец: переключатель «со звуком / тихо» на карточке модерации. NULL — как решил главред
-- (оценка истории против min_loud_score канала); расписание берёт выбор владельца (app/schedule.py).
ALTER TABLE stories ADD COLUMN loud_override boolean;
