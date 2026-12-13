# The DownloadForge engine as a container image.
#
# This is the image both Reverhost apps run. It lives here so the engine's
# deployment is part of the repository instead of only a textarea in a hosting
# dashboard. Build it from the repository root:
#
#   docker build -f engine/Dockerfile -t downloadforge-engine .
#
# The engine files are fetched from this repository's main branch, which is what
# the hosted apps do today, so this file can be pasted into a Reverhost app's
# Build tab unchanged. The commit fetched at build time is written to GIT_SHA
# and the engine answers /health with it, so an image built before a fix says so
# in one request instead of looking identical to a current one.
#
# Once a host is connected to GitHub instead of uploading a context, replace the
# two curl lines with `COPY app.py yt_inner.py ./` and build from the commit.
FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
RUN curl -fsSL https://raw.githubusercontent.com/josam999/DownloadForge/main/app.py -o app.py \
 && curl -fsSL https://raw.githubusercontent.com/josam999/DownloadForge/main/yt_inner.py -o yt_inner.py \
 && (curl -fsSL -H 'Accept: application/vnd.github.sha' https://api.github.com/repos/josam999/DownloadForge/commits/main -o GIT_SHA || echo unknown > GIT_SHA)
ENV PYTHONUNBUFFERED=1 MEDIAFORGE_WORK=/tmp/mediaforge
EXPOSE 3000
CMD ["sh","-c","exec uvicorn app:app --host 0.0.0.0 --port ${PORT:-3000} --proxy-headers"]
