FROM node:26-trixie-slim AS ui
WORKDIR /ui
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --ignore-scripts
COPY frontend/ ./
RUN npm run build

FROM python:3.13-slim-trixie
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /app
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.lock ./
RUN pip install --no-cache-dir --upgrade pip==26.3 \
    && pip install --no-cache-dir -r requirements.lock
COPY repokiln_app/ ./repokiln_app/
COPY migrations/ ./migrations/
COPY alembic.ini ./
COPY --from=ui /ui/dist ./repokiln_app/static/
LABEL org.opencontainers.image.source="https://github.com/chainfirelabs/repokiln" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.vendor="ChainFire Labs"
COPY licenses/ /usr/share/repokiln/licenses/
COPY licenses/frontend/ /app/repokiln_app/static/assets/licenses/
USER 1000:1000
EXPOSE 8080
ENTRYPOINT ["python", "-m", "repokiln_app"]
CMD ["api"]
