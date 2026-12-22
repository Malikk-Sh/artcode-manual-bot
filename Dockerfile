FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates tesseract-ocr tesseract-ocr-eng tesseract-ocr-rus \
    && rm -rf /var/lib/apt/lists/*

COPY requirements*.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt -r requirements-ozon.txt \
    -r requirements-telegram-proxy.txt -r requirements-preview.txt

COPY *.py wb_media_ranges.json art_code_logo.webp art_code_poster.jpg ./
COPY fonts/ ./fonts/
CMD ["python", "bot.py"]
