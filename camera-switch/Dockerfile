FROM python:3.13-alpine

RUN apk add --no-cache tzdata \
    && adduser -D -H switch \
    && mkdir /data \
    && chown switch /data

WORKDIR /app
COPY switcher.py index.html ./

ENV SWITCH_DATA=/data PYTHONUNBUFFERED=1
USER switch
VOLUME ["/data"]
EXPOSE 8282/tcp
HEALTHCHECK CMD wget -q -O /dev/null http://127.0.0.1:8282/healthz || exit 1
CMD ["python", "switcher.py"]
