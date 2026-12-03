FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements-server.txt ./
RUN pip install --no-cache-dir -r requirements-server.txt && useradd --uid 1000 --create-home app
COPY server.py core.py ai.py threads_web.py threads_api.py zalo.py access_lock.py media_preview.py ./
COPY static ./static
USER 1000:1000
EXPOSE 8789
CMD ["uvicorn", "server:configured_app", "--factory", "--host", "0.0.0.0", "--port", "8789", "--workers", "1", "--no-access-log"]
