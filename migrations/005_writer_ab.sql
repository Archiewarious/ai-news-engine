-- Слепой тест автора: два варианта текста одной истории на одном языке разными
-- моделями. Вариант a — сам черновик (drafts), его строка хранит модель и исходный текст, когда владелец выбрал b;
-- вариант b пишется отдельным заданием `write_ab` и живёт только здесь. chosen — выбор владельца в карточке.
CREATE TABLE writer_ab (
    story_id      bigint NOT NULL REFERENCES stories,
    lang          lang_code NOT NULL,
    variant       text NOT NULL CHECK (variant IN ('a', 'b')),
    model         text NOT NULL,
    status        text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'ready', 'failed')),
    attempts      int NOT NULL DEFAULT 0,
    telegram_html text,
    threads_text  text,
    check_report  jsonb,
    chosen        boolean,
    chosen_at     timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (story_id, lang, variant)
);
