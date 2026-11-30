FROM node:22-bookworm-slim AS browser-sdk
WORKDIR /frontend
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts

FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --system app \
    && useradd --system --gid app app \
    && mkdir /data \
    && touch /data/.keep \
    && chown -R app:app /data
COPY --chown=app:app Phase1/main1.py Phase1/main1.py
COPY --chown=app:app opd_backend opd_backend
COPY --from=browser-sdk /frontend/node_modules/livekit-client/dist/livekit-client.umd.js node_modules/livekit-client/dist/livekit-client.umd.js
USER app
EXPOSE 3000
CMD ["python", "-m", "uvicorn", "opd_backend.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "3000", "--no-access-log"]

FROM base AS voice
USER root
COPY requirements-voice.txt .
RUN pip install --no-cache-dir -r requirements-voice.txt
USER app
CMD ["python", "-m", "opd_backend.voice_agent", "start"]

FROM base AS web
