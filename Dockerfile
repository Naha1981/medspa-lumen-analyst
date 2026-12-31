# Hugging Face Spaces / Render / any Docker host. Panel listens on $PORT.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN python scripts/generate_medspa_data.py && python db/init_duckdb.py

EXPOSE 7860
# Render injects $PORT; elsewhere it falls back to 7860.
CMD ["sh", "-c", "panel serve app.py --port ${PORT:-7860} --address 0.0.0.0 --allow-websocket-origin '*' --num-procs 1"]
