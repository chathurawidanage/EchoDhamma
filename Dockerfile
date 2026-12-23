FROM python:3.15-slim

ARG BGUTIL_VERSION=2.0.2

# Install system dependencies (ffmpeg is required for yt-dlp audio extraction;
# Node.js >= 22 is required by the bgutil PO token provider)
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg curl wget ca-certificates gnupg git && \
    curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && \
    apt-get install -y --no-install-recommends nodejs && \
    rm -rf /var/lib/apt/lists/*

# Build the bgutil PO token provider server (used by the yt-dlp plugin)
RUN git clone --depth 1 --single-branch --branch ${BGUTIL_VERSION} \
        https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git \
        /opt/bgutil-ytdlp-pot-provider && \
    cd /opt/bgutil-ytdlp-pot-provider/server && \
    npm ci && npx tsc


WORKDIR /app

ENV PYTHONUNBUFFERED=1

# Copy requirements and install python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

ENV PYTHONPATH=/app/src

# Copy the application code
COPY . .
# Copy and set up entrypoint
COPY entrypoint.sh .
RUN chmod +x entrypoint.sh

# Run the server
CMD ["./entrypoint.sh"]
