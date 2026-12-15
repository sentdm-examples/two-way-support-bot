FROM python:3.15-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8080 \
    HOST=0.0.0.0 \
    DATABASE_PATH=/app/data/support.db
WORKDIR /app
COPY pyproject.toml README.md ./
COPY support_bot ./support_bot
COPY knowledge ./knowledge
COPY templates ./templates
RUN pip install . \
    && useradd --system --uid 10001 --home-dir /app app \
    && mkdir -p /app/data
COPY docker-entrypoint.sh ./
RUN chmod +x docker-entrypoint.sh
VOLUME /app/data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://localhost:' + os.environ.get('PORT', '8080') + '/healthz', timeout=4)"
ENTRYPOINT ["./docker-entrypoint.sh"]
CMD ["python", "-m", "support_bot"]
