FROM python:3.13-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=America/Toronto \
    STATE_FILE=/data/state.json \
    SEND_STARTUP_EMAIL=true

RUN apk add --no-cache tzdata

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY check_availabilities.py .
COPY src/ ./src/

RUN mkdir -p /data

VOLUME ["/data"]

CMD ["python", "check_availabilities.py", "--watch"]
