FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml ./
COPY threadboard ./threadboard
RUN pip install --no-cache-dir .
ENV THREADBOARD_DB=/data/threadboard.db \
    THREADBOARD_PORT=8787 \
    PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health')"
CMD ["threadboard"]
