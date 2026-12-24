# Vantroot PlayOK Makruk bot — Docker image
# The Playwright image already contains Chromium + all browser libraries.
FROM mcr.microsoft.com/playwright/python:v1.66.1-noble

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . ./
RUN chmod +x /app/engine/* 2>/dev/null || true

# The engine binary can be baked into ./engine/ before building, or mounted
# at runtime (recommended):  -v /host/engine:/app/engine:ro
# and ENGINE_PATH=/app/engine/fairy-stockfish
CMD ["python", "bot.py"]
