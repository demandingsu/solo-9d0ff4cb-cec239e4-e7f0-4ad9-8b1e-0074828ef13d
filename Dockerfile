FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DEBATE_DB_PATH=/data/debate.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')" || exit 1

# 单进程（uvicorn 默认 1 个 worker）：轮锁与短写事务都在进程内，
# 与 docker-compose 单副本部署匹配，不能加 --workers。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
