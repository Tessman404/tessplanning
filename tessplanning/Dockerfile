FROM python:3.12-slim
ENV TZ=Europe/Paris PYTHONUNBUFFERED=1
# navigateur invisible (Chromium de Debian) pour la connexion ADP
RUN apt-get update && apt-get install -y --no-install-recommends chromium fonts-liberation \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir tzdata playwright pypdf
WORKDIR /app
COPY server.py adp.py ./
COPY web ./web
CMD ["python3", "/app/server.py"]
