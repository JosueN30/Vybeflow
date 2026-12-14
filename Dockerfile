# VybeFlow production image
FROM python:3.11-slim AS base

# System deps: libgl/libglib for opencv-python-headless, libpq for Postgres,
# curl for the container healthcheck.
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        libgl1 \
        libglib2.0-0 \
        libpq-dev \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python deps first so this layer is cached across code changes.
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY . .

# Non-root user that gunicorn (see gunicorn.conf.py `user`/`group`) drops
# privileges to after the root-owned master process binds the socket.
RUN groupadd -r vybeflow && useradd -r -g vybeflow -d /app -s /sbin/nologin vybeflow \
    && mkdir -p /var/run/vybeflow static/uploads instance \
    && chown -R vybeflow:vybeflow /app /var/run/vybeflow \
    && chmod +x docker-entrypoint.sh

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/ -o /dev/null || exit 1

# Master process starts as root (required to fix volume ownership / write the
# pidfile), then gunicorn forks workers as the `vybeflow` user/group
# configured in gunicorn.conf.py.
ENTRYPOINT ["./docker-entrypoint.sh"]
CMD ["gunicorn", "--config", "gunicorn.conf.py", "wsgi:app"]
