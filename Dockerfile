FROM denoland/deno:bin-2.9.9 AS deno

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CLIPDOCK_IN_DOCKER=1

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

COPY --from=deno /deno /usr/local/bin/deno
RUN chmod +x /usr/local/bin/deno

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn

COPY . .

RUN useradd -m -u 1000 clipdock && \
    mkdir -p /app/downloads /home/clipdock/.config/clipdock && \
    chown -R clipdock:clipdock /app /home/clipdock/.config
USER clipdock

# Put the clipdock user's --user installs first so startup yt-dlp updates take effect.
ENV PATH=/home/clipdock/.local/bin:$PATH

EXPOSE 8899

ENTRYPOINT ["sh", "/app/docker-entrypoint.sh"]
# Keep one worker: jobs are stored in memory. Eight threads match Waitress.
CMD ["gunicorn", "-b", "0.0.0.0:8899", "-w", "1", "--threads", "8", "--timeout", "600", "--access-logfile", "-", "app:app"]
