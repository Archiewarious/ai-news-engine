"""Проверка на реальном API: structured outputs в Batch и в обычном запросе, сверка usage с cost_usd.

    python -m app.tools.llm_probe                 # пакет из 2 запросов + 1 обычный запрос, ждёт пакет до 30 мин
    python -m app.tools.llm_probe --batch-id ID   # только дождаться и разобрать уже отправленный пакет
Ключ — ANTHROPIC_API_KEY из окружения (в контейнере — из .env через env_file). Стоимость — доли цента.
"""
import argparse
import asyncio
import json
import time

import anthropic

from app.llm.costs import PRICES, cost_usd

MODEL = next(m for m in PRICES if "haiku" in m)
SCHEMA = {"type": "object", "properties": {"score": {"type": "integer"}, "why": {"type": "string"}},
          "required": ["score", "why"], "additionalProperties": False}
TITLES = ["Ocean temperatures hit a new record in September", "Local bakery wins a regional bread contest"]


def params(title: str) -> dict:
    return {"model": MODEL, "max_tokens": 1024,
            "output_config": {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
            "messages": [{"role": "user", "content": f"Rate 0-10 how interesting this headline is for a general"
                                                     f" reader, one short reason.\n\n{title}"}]}


def report(label: str, message, *, batch: bool) -> None:
    text = next((b.text for b in message.content if b.type == "text"), None)
    try:
        data = json.loads(text) if text is not None else None
        valid = (isinstance(data, dict) and set(data) == {"score", "why"} and isinstance(data["score"], int)
                 and isinstance(data["why"], str))
    except ValueError:
        valid = False
    usage = message.usage.model_dump()
    print(f"[{label}] stop_reason={message.stop_reason} json_valid={valid} text={text!r}")
    print(f"[{label}] usage={json.dumps(usage)} cost_usd={cost_usd(MODEL, usage, batch=batch)}")


async def wait_batch(client: anthropic.AsyncAnthropic, bid: str, limit_s: int = 1800) -> None:
    start = time.monotonic()
    while True:
        b = await client.messages.batches.retrieve(bid)
        print(f"batch {bid}: {b.processing_status} {b.request_counts}", flush=True)
        if b.processing_status == "ended":
            break
        if time.monotonic() - start > limit_s:
            print(f"не дождался; проверить позже: --batch-id {bid}")
            return
        await asyncio.sleep(45)
    async for item in await client.messages.batches.results(bid):
        if item.result.type == "succeeded":
            report(f"batch {item.custom_id}", item.result.message, batch=True)
        else:
            print(f"[batch {item.custom_id}] {item.result.type}: {item.result}")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch-id")
    args = ap.parse_args()
    client = anthropic.AsyncAnthropic()
    if args.batch_id:
        await wait_batch(client, args.batch_id)
        return
    batch = await client.messages.batches.create(
        requests=[{"custom_id": f"probe-{i}", "params": params(t)} for i, t in enumerate(TITLES)])
    print(f"batch id: {batch.id}", flush=True)
    report("sync", await client.messages.create(**params(TITLES[0])), batch=False)
    await wait_batch(client, batch.id)


if __name__ == "__main__":
    asyncio.run(main())
