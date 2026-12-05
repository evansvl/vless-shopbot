FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATABASE_PATH=/app/data/users.db WEB_PORT=3002
WORKDIR /app
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY vendor ./vendor
COPY src ./src
RUN pip install --no-cache-dir . && useradd --uid 10001 --create-home app && mkdir /app/data && chown app:app /app/data
USER app
EXPOSE 3002
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('WEB_PORT','3002')+'/healthz',timeout=3)"
CMD ["python", "-m", "shop_bot"]
