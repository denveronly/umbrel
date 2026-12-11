# Insider Desk: five filing/market desks + dashboard in one container.
# Claude Code runs headless inside it (`claude -p`) on your own subscription.

# ---- stage 1: fetch the pinned Claude Code binary --------------------------
# The npm package ships a self-contained native binary per platform, so Node is
# only needed here to download it, not in the final image.
FROM node:22-slim AS claude
# Pinned on purpose: the app relies on `claude -p` reading the subscription
# token from CLAUDE_CODE_OAUTH_TOKEN. Test before bumping.
ARG CLAUDE_CODE_VERSION=2.1.345
RUN npm install -g --no-audit --no-fund "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
 && cp "$(npm root -g)/@anthropic-ai/claude-code/bin/claude.exe" /claude \
 && chmod 0755 /claude \
 && /claude --version

# ---- stage 2: the app -------------------------------------------------------
FROM ubuntu:24.04
LABEL org.opencontainers.image.source="https://github.com/denveronly/umbrel" \
      org.opencontainers.image.description="Insider Desk: Form 4, Congress and whale filing monitor judged by Claude Code on your subscription"

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# poppler-utils = pdftotext (House PTR PDFs); tzdata so TZ works for the digest hour.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 python3-venv ca-certificates poppler-utils tzdata tini \
 && rm -rf /var/lib/apt/lists/*

# Run as uid 1000 (what Umbrel uses for app data). Ubuntu's image ships an
# `ubuntu` user on that uid; replace it with ours.
RUN (userdel -r ubuntu 2>/dev/null || true) \
 && groupadd -g 1000 desk \
 && useradd -u 1000 -g 1000 -m -s /usr/sbin/nologin desk \
 && mkdir -p /data && chown desk:desk /data

COPY --from=claude /claude /usr/local/bin/claude

WORKDIR /srv
COPY requirements.txt .
RUN python3 -m venv /opt/venv \
 && /opt/venv/bin/pip install -r requirements.txt
COPY app ./app
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh

ENV PATH=/opt/venv/bin:$PATH \
    DATA_DIR=/data \
    HOME=/home/desk \
    PORT=8787 \
    DISABLE_AUTOUPDATER=1

VOLUME /data
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python3 -c "import os,urllib.request as u; u.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT','8787'), timeout=4)" || exit 1

ENTRYPOINT ["tini", "--", "entrypoint.sh"]
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8787} --no-access-log"]
