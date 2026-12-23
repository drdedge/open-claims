FROM python:3.13-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Python built for WebAssembly, for running readers' scripts where they can reach nothing (app/sandbox.py)
RUN python -c "import hashlib,io,urllib.request,zipfile; d=urllib.request.urlopen('https://github.com/brettcannon/cpython-wasi-build/releases/download/v3.13.0/python-3.13.0-wasi_sdk-24.zip').read(); assert hashlib.sha256(d).hexdigest()=='dc0609ae9313973a1d3c35706032393e76a84ec1e1fe85832edc51a5cadafb45', 'unexpected download'; zipfile.ZipFile(io.BytesIO(d)).extractall('/opt/wasi-python')"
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
