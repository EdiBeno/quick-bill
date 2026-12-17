FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN playwright install --with-deps chromium

COPY . .
RUN mkdir -p /data

ENV PORT=8000
EXPOSE 8000

CMD ["sh", "-c", "gunicorn -w 1 --threads 100 main:app --bind 0.0.0.0:${PORT:-8000}"]
