FROM https://microsoft.com

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Ensure Chromium browser matches installed playwright package
RUN playwright install chromium

# Copy application code
COPY . .

# Create persistent /data directory
RUN mkdir -p /data

ENV PORT=8000
EXPOSE 8000

CMD ["sh", "-c", "gunicorn -w 1 --threads 100 main:app --bind 0.0.0.0:${PORT:-8000}"]
