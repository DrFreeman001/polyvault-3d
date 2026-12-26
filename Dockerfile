FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    POLYVAULT_ALLOW_LAN=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r /app/requirements.txt

COPY . /app

RUN mkdir -p /data /models

EXPOSE 8765

VOLUME ["/data", "/models"]

CMD ["python", "polyvault.py", "--host", "0.0.0.0", "--port", "8765", "--data-dir", "/data", "--no-browser"]
