"""Выключатель ИИ: `AI_PAUSED=1` (true, yes) в окружении. Читается при каждом вызове; проверки стоят в трёх
функциях `app/llm/jobs.py` — единственных, что ходят в API Anthropic (Batch, обычный запрос, разбор пакета).
Воркер и бот читают этот же флаг: воркер не ставит заданий, бот не принимает правки."""
import os

PAUSED_REPLY = "ИИ выключен, правки пока не принимаются."


def ai_paused(env: dict | None = None) -> bool:
    return (env if env is not None else os.environ).get("AI_PAUSED", "").strip().lower() in ("1", "true", "yes")
