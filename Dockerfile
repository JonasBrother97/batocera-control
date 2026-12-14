FROM python:3.13-alpine
ARG APP_VERSION=0.1.0
LABEL org.opencontainers.image.title="batocera-control" \
      org.opencontainers.image.description="Control a Batocera box from the browser" \
      org.opencontainers.image.source="https://github.com/JonasBrother97/batocera-control"
RUN apk upgrade --no-cache && apk add --no-cache openssh openssh-keygen ca-certificates
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ ./app/
ENV PYTHONUNBUFFERED=1 BATOCERA_CONTROL_DATA=/data APP_VERSION=${APP_VERSION}
RUN mkdir -p /data/staging /data/ssh /data/tmp && chown -R 10001:10001 /data /app
USER 10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD wget -qO- http://127.0.0.1:8080/api/health || exit 1
CMD ["uvicorn", "main:app", "--app-dir", "/app/app", "--host", "0.0.0.0", "--port", "8080"]
