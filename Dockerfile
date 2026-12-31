FROM python:3.12-alpine
WORKDIR /app
COPY server.py ./
COPY web ./web
ENV PORT=8787 DB_PATH=/data/lottery.db
VOLUME ["/data"]
EXPOSE 8787
CMD ["python3", "server.py"]
