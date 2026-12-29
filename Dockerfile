FROM docker.io/library/python:3.12-slim-bookworm
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir pillow
WORKDIR /app
COPY worker.py server.py /app/
RUN chmod 0555 /app/server.py /app/worker.py \
 && mkdir -p /app/output && chown 1000:1000 /app/output
USER 1000
ENTRYPOINT ["python", "/app/server.py"]
