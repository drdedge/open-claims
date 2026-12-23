FROM python:3.13-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
COPY db db
COPY loaders loaders
COPY worker worker
COPY client client
COPY web web
COPY eval eval
COPY results results
COPY review.py AGENTS.md ./
RUN useradd -r svc
USER svc
CMD ["sh", "-c", "uvicorn app.api:app --host 0.0.0.0 --port ${PORT:-8080}"]
