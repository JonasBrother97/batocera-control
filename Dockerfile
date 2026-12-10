FROM python:3.13-alpine
RUN apk add --no-cache openssh openssh-keygen ca-certificates
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ ./app/
ENV PYTHONUNBUFFERED=1 BATOCERA_CONTROL_DATA=/data
RUN mkdir -p /data/staging /data/ssh /data/tmp && chown -R 10001:10001 /data /app
USER 10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD wget -qO- http://127.0.0.1:8080/api/health || exit 1
CMD ["uvicorn", "main:app", "--app-dir", "/app/app", "--host", "0.0.0.0", "--port", "8080"]
