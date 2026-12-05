FROM python:3.13-slim-trixie

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o 1000 -g 1000 -m 0700 /data
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=1000:1000 agentarr_bot agentarr_bot
USER 1000:1000
EXPOSE 8077
HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 CMD ["python", "-m", "agentarr_bot.health"]
CMD ["python", "-m", "agentarr_bot"]
