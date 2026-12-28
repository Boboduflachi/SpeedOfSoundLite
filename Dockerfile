FROM python:3.11-slim

# ffmpeg for the audio pipeline
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ app/
COPY soundpipeline/ soundpipeline/
COPY run.py .

# Data (DB, uploads, spreadsheets) lives here; mount a volume to persist it.
VOLUME ["/app/data"]

ENV SOUNDTST_PORT=8000
EXPOSE 8000
CMD ["python", "run.py"]
