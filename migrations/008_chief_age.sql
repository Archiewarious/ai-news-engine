-- Возраст события и поворот: когда о событии впервые заговорили в любом источнике, когда вышел
-- первоисточник, опоздало ли оно (код считает по сырью) и какой угол выбрал главред (новый поворот для известного).
ALTER TABLE chief_picks ADD COLUMN angle text NOT NULL DEFAULT '';
ALTER TABLE chief_picks ADD COLUMN late boolean NOT NULL DEFAULT false;
ALTER TABLE chief_picks ADD COLUMN first_seen_at timestamptz;
ALTER TABLE chief_picks ADD COLUMN first_hand_at timestamptz;
