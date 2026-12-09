FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    REPAIR_PRIMARY_DIR=/data/jobs \
    REPAIR_STANDBY_DIR=/data/jobs-standby

WORKDIR /app

# strace：值班复现时确认 ENOSPC；procps：核对同一 PID（进程未重启）
RUN apt-get update \
    && apt-get install -y --no-install-recommends strace procps \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY samples ./samples

# 容器启动前（重新）生成四组标准样例，保证 samples/ 可直接取用
RUN python samples/generate_samples.py /app/samples/data

RUN mkdir -p /data/jobs /data/jobs-standby

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status==200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
