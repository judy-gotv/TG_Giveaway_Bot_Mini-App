FROM python:3.12-alpine
WORKDIR /app
COPY server.py ./
COPY web ./web
ENV PORT=19988 DB_PATH=/data/lottery.db
VOLUME ["/data"]
EXPOSE 19988
CMD ["python3", "server.py"]
