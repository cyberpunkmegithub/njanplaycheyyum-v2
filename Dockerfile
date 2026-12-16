FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg git gcc python3-dev curl unzip && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh
RUN git clone --single-branch --branch 2.0.2 --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
 && cd /opt/bgutil/server && deno install --allow-scripts=npm:canvas --frozen
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py start.sh ./
CMD ["sh", "start.sh"]
