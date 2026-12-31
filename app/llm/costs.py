"""Стоимость запроса к Claude по `usage`."""
from decimal import Decimal

# $ за миллион токенов: вход, выход, чтение кэша. Запись кэша — ×1.25 (5 мин) или ×2 (1 ч) от входа; Batch — ×0.5.
PRICES: dict[str, tuple[Decimal, Decimal, Decimal]] = {
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50"), Decimal("0.01")),
    "claude-sonnet-5-5": (Decimal("2.00"), Decimal("10.00"), Decimal("0.20")),
    "claude-opus-5-5": (Decimal("4.00"), Decimal("20.00"), Decimal("0.20")),
    "claude-opus-5-6": (Decimal("4.00"), Decimal("20.00"), Decimal("0.20")),
}
# Длинный запрос: если вход целиком (input + чтение и запись кэша) больше порога — весь запрос по другому тарифу.
LONG_CONTEXT: dict[str, tuple[int, tuple[Decimal, Decimal, Decimal]]] = {
    "claude-haiku-5-5": (100_000, (Decimal("0.50"), Decimal("2.50"), Decimal("0.05"))),
}
_MTOK = Decimal(1_000_000)
WEB_SEARCH = Decimal("0.01")   # серверный web_search: $10 за 1000 поисков, в Batch та же цена; web_fetch — только токены


def cost_usd(model: str, usage: dict, *, batch: bool) -> Decimal:
    """Цена в $ (точность — до 0.00001, как столбец llm_jobs.cost_usd), с поисками web_search. Неизвестная модель —
    KeyError."""
    inp, out, read = PRICES[model]
    cc = usage.get("cache_creation") or {}
    w5m = cc.get("ephemeral_5m_input_tokens") or 0
    w1h = cc.get("ephemeral_1h_input_tokens") or 0
    if not cc:   # без разбивки по TTL считаем запись 5-минутной
        w5m = usage.get("cache_creation_input_tokens") or 0
    if model in LONG_CONTEXT:
        limit, prices = LONG_CONTEXT[model]
        if (usage.get("input_tokens") or 0) + (usage.get("cache_read_input_tokens") or 0) + w5m + w1h > limit:
            inp, out, read = prices
    total = ((usage.get("input_tokens") or 0) * inp + (usage.get("output_tokens") or 0) * out
             + (usage.get("cache_read_input_tokens") or 0) * read
             + w5m * inp * Decimal("1.25") + w1h * inp * 2) / _MTOK
    if batch:
        total /= 2
    total += ((usage.get("server_tool_use") or {}).get("web_search_requests") or 0) * WEB_SEARCH
    return total.quantize(Decimal("0.00001"))
