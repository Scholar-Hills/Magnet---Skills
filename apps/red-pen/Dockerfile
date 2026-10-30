FROM python:3.13-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    REDPEN_ENV=production REDPEN_NO_LOCAL_CONFIG=1 \
    REDPEN_DATA_DIR=/data HOST=0.0.0.0 PORT=8787
RUN groupadd --gid 10001 redpen && useradd --uid 10001 --gid 10001 --no-create-home redpen \
    && mkdir /data && chown redpen:redpen /data
COPY server.py state.py workspace.py llm.py engine_bridge.py ./
COPY LICENSE ./LICENSE
COPY engine ./engine
COPY static ./static
COPY scripts/doctor.py ./scripts/doctor.py
USER redpen
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/healthz', timeout=3)"
CMD ["python", "server.py"]
