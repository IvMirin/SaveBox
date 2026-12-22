FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
# read-only container: caches of yt-dlp and Deno (YouTube JS runtime) live in the /tmp tmpfs
ENV XDG_CACHE_HOME=/tmp/.cache DENO_DIR=/tmp/.deno
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 app
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt && deno --version && yt-dlp --version
COPY savebox ./savebox
COPY scripts ./scripts
COPY web ./web
RUN mkdir -p /app/data /app/tmp && chown -R app:app /app/data /app/tmp
USER app
CMD ["python", "-m", "savebox"]
