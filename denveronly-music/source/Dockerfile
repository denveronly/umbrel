FROM node:22-slim AS js
FROM python:3.13-slim
COPY --from=js /usr/local/bin/node /usr/local/bin/node
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg gosu libstdc++6 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
RUN pip install --no-cache-dir mutagen==1.47.0 Flask==3.1.3 waitress==3.0.2 ytmusicapi==1.12.4 'yt-dlp[default]'
COPY . .
RUN node -v && python -m unittest
ENV HOME=/tmp
ENTRYPOINT ["sh","start.sh"]
CMD ["waitress-serve","--threads=6","--listen=0.0.0.0:8080","app:app"]
