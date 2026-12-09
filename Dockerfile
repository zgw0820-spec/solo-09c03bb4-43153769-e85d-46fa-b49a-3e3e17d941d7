# Android sparse v1.0 返修工位（回刷包制备 + 单包分卷）—— 零第三方依赖
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

# 先拷贝应用代码（无 pip 依赖，无需 requirements 安装步骤）
COPY app/ ./app/

RUN mkdir -p /data && python -m app._buildcheck

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=3s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3).status==200 else 1)"

CMD ["python", "-m", "app.server"]
