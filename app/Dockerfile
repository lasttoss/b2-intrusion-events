FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY app/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/b2 /srv/b2
COPY app/web /srv/web
# the model ships in the image so a cluster with no internet and no shared storage can still detect
COPY models/ /models/
ENV PYTHONUNBUFFERED=1
CMD ["uvicorn", "b2.api:app", "--host", "0.0.0.0", "--port", "8080"]
