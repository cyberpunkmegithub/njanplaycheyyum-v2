FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg git gcc python3-dev curl unzip && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh
WORKDIR /app
ENV MALLOC_ARENA_MAX=2 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py .
CMD ["python", "main.py"]
