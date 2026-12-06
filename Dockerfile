FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    AVIATION_RAG_DB_PATH=/data/aviation_rag_guard.db \
    AVIATION_RAG_POLICY_PATH=/app/configs/airworthy_rag_policy.json \
    AVIATION_RAG_EXPORT_DIR=/data/reports

WORKDIR /app

COPY pyproject.toml requirements.txt ./
COPY configs/ ./configs/
COPY sample_data/ ./sample_data/
COPY src/ ./src/
COPY docs/ ./docs/
COPY tests/ ./tests/

RUN mkdir -p /data/reports

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)" || exit 1

CMD ["python3", "-m", "aviation_rag_guard.server", "--host", "0.0.0.0", "--port", "8000"]
