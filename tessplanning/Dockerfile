FROM python:3.12-slim
ENV TZ=Europe/Paris PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
# navigateur invisible pour la connexion ADP
RUN pip install --no-cache-dir tzdata playwright==1.49.1 && playwright install --with-deps chromium && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY server.py adp.py ./
COPY web ./web
CMD ["python3", "/app/server.py"]
