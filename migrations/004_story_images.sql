-- Картинка поста без публичного адреса: скриншот первоисточника или фирменная обложка лежит файлом
-- data/images/<story_id>.png; в Telegram уходит файлом. image_at — когда картинку выбрали после карточки
-- (шаг attach_images), чтобы не выбирать повторно.
ALTER TABLE stories ADD COLUMN image_path text;
ALTER TABLE stories ADD COLUMN image_at timestamptz;

-- Истории, у которых карточка уже есть, картинку не перевыбирают.
UPDATE stories SET image_at = now() WHERE fact_card IS NOT NULL;
