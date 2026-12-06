# Image for the data processes in Demo/: collector.py and countdown.py (T15).
# Build context is the repository root (see docker-compose.yml and .dockerignore).
FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    IACD_DATA_DIR=/data

# Non-root user. /data belongs to it, so a new named volume mounted there does too.
RUN useradd --uid 10001 --create-home app \
    && mkdir /data && chown app:app /data

WORKDIR /app/Demo
COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

# The scripts import each other as siblings (from contract import ...).
COPY Demo/*.py ./

USER app
VOLUME /data
CMD ["python", "collector.py", "--raw", "none"]
