FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY app.py models.py auth.py ./
COPY templates ./templates
COPY static ./static

RUN mkdir -p /app/instance && chown 1000:1000 /app/instance

USER 1000:1000

EXPOSE 8000

CMD ["/app/.venv/bin/gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", "--control-socket", "/tmp/gunicorn.ctl", "--access-logfile", "-", "--error-logfile", "-", "app:app"]