FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PANTRY_DB=/data/pantry.db \
    PANTRY_TZ=America/New_York
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py mcp_server.py seed_data.py recipe_import.py import_nyt.py fix_names.py units.py ./
COPY static/ static/
# Run unprivileged as Unraid's nobody:users (99:100). The /data volume must be
# writable by that user: see "Upgrade cycle" in the README for the one-time chown.
RUN mkdir -p /data && chown 99:100 /data
USER 99:100
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/summary', timeout=4)"
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080"]
