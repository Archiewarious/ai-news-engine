import pytest


@pytest.fixture(autouse=True)
def _ai_on(monkeypatch):
    """По умолчанию ИИ включён, как бы ни был задан AI_PAUSED в окружении запуска; пауза включается в тесте."""
    monkeypatch.delenv("AI_PAUSED", raising=False)


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    """В тестах DNS нет: любое имя хоста — публичный адрес (так Fetcher пускает запрос на MockTransport); IP-адреса в
    URL и подмену через Fetcher(resolve=…) проверяют тесты app.http."""
    async def resolve(host):
        return ["93.184.216.34"]
    monkeypatch.setattr("app.http.resolve", resolve)

