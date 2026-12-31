# Сервис скриншотов первоисточника. Официальный образ Playwright: мультиархитектурный (есть linux/arm64),
# Chromium и системные библиотеки уже внутри; Python-пакета playwright в нём нет — ставим ту же версию по хешам.
#   uv pip compile screenshot/requirements.in --universal --python-version 3.12 --generate-hashes -o screenshot/requirements.txt
FROM mcr.microsoft.com/playwright/python:v1.64.1-noble
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir --break-system-packages --require-hashes -r requirements.txt
COPY server.py rules.py config.json ./
# Не root: pwuser есть в образе.
USER pwuser
CMD ["python3", "/srv/server.py"]
