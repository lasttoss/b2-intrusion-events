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
# The push contract the Swagger page links (docs/ is excluded from the build context except this file).
COPY docs/asyncapi.yaml /srv/docs/asyncapi.yaml
ENV PYTHONUNBUFFERED=1

# Non-root by default, with a fixed uid that is not 1000 so a bare `docker run` cannot collide with the
# host's first user. Compose deliberately overrides it with `user: ${HOST_UID}:${HOST_GID}` because /out is
# a bind mount owned by the host user: a container running as 10001 could not write the SQLite database
# there. Both paths are correct -- compose (the documented deployment) runs as the operator's uid and owns
# ./out; k8s and a bare `docker run` use uid 10001 and get a writable /out from the volume's fsGroup (k8s)
# or from the ownership set below (image layer). That is why the entrypoint needs no fix at start-up.
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /srv --no-create-home app \
 && mkdir -p /out \
 && chown -R app:app /srv /models /out
USER app

CMD ["uvicorn", "b2.api:app", "--host", "0.0.0.0", "--port", "8080"]
