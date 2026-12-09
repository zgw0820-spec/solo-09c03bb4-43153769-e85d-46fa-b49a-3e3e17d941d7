# Android sparse v1.0 分卷返修工具 —— 零第三方依赖（仅 Python 标准库）
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

# 先拷贝应用代码（无 pip 依赖，无需 requirements 安装步骤）
COPY app/ ./app/

RUN mkdir -p /data && \
    python -c "from app import sparse; s=sparse.build_sample(); img=sparse.parse_sparse(s); \
pl=sparse.plan_volumes(img, sp.SAMPLE_LIMIT); \
assert sum(p.size for p in pl) > len(s); \
print('image build self-check ok:', len(s), 'bytes,', len(pl), 'volumes')"

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=3s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3).status==200 else 1)"

CMD ["python", "-m", "app.server"]
