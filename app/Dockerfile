FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY orb srv/b2
COPY web /srv/web
ENV PYTHONUNBUFFERED=1
CMD ["uvicorn", "b2.api:app", "--host", "0.0.0.0", "--port", "8080"]
