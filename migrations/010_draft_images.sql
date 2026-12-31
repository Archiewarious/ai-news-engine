-- Картинка на языке канала (карточка бренда, скриншот в рамке): файл в data/images/<история>_<язык>.png у черновика.
-- Публикатор и бот берут его раньше общей картинки истории (stories.image_path / image_url).
ALTER TABLE drafts ADD COLUMN image_path text;
