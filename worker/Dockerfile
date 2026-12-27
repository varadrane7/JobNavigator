# LinkedIn search worker (docs/SCRAPE-WORKER.md). No browser, no database, no backend code.
# Every dependency has amd64 and arm64 wheels, so it builds the same on a Mac and on Oracle.
FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt \
    && useradd --uid 1000 --no-create-home worker
COPY jn_worker/ jn_worker/
USER worker
ENTRYPOINT ["python", "-m", "jn_worker"]
CMD ["run"]
