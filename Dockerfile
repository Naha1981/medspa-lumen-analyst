# Hugging Face Spaces / any Docker host. Panel on port 7860.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && pip install --no-cache-dir "linkify-it-py==2.0.3"

COPY . .
RUN python scripts/generate_medspa_data.py && python db/init_duckdb.py

EXPOSE 7860
CMD ["panel", "serve", "app.py", "--port", "7860", "--address", "0.0.0.0", "--allow-websocket-origin", "*", "--num-procs", "1"]
