# Image for the API and dashboard (T15). Build context is the repository root
# (see docker-compose.yml and .dockerignore).
FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

# Same uid as the Demo image: both write to the shared /data volume.
RUN useradd --uid 10001 --create-home app \
    && mkdir /data && chown app:app /data

WORKDIR /app
COPY Api_service/requirements.txt ./requirements.txt
RUN pip install -r requirements.txt
COPY Api_service/app ./app
COPY Demo/storage.py ./Demo/storage.py

USER app
VOLUME /data
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
