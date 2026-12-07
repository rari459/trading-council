FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 COUNCIL_DB=/data/council.sqlite3
WORKDIR /app
RUN mkdir /data && chown 10001:10001 /data
COPY server.py routing.py ./
USER 10001:10001
EXPOSE 3000
CMD ["python", "server.py"]
