FROM python:3.11-slim

# Chromium и chromedriver ставим из репозитория Debian одним набором:
# их версии всегда совпадают, и ничего не нужно скачивать отдельно
# (именно на скачивании chromedriver ломалась стандартная сборка BotHost).
RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium chromium-driver procps fonts-liberation tini \
    && rm -rf /var/lib/apt/lists/*

ENV CHROME_BIN=/usr/bin/chromium \
    CHROMEDRIVER_PATH=/usr/bin/chromedriver \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py .

# tini работает главным процессом контейнера (PID 1) и убирает завершившиеся
# процессы Chrome. Без него «зомби»-процессы копились, пока не кончался лимит
# процессов, и Chrome переставал запускаться (ошибка "Chrome instance exited").
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "bot.py"]
