# Official Python image pinned to the multi-arch OCI index digest.
# Resolved from Docker Hub's registry manifest for this exact tag before PR review.
FROM python:3.12.8-slim-bookworm@sha256:2199a62885a12290dc9c5be3ca0681d367576ab7bf037da120e564723292a2f0

# git + ssh for the deploy-key fetch/push of focalabs-marketing; tini as PID 1.
RUN apt-get -o Acquire::Retries=3 update && \
    DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
      git openssh-client tini passwd tzdata && \
    rm -rf /var/lib/apt/lists/* && \
    git --version && ssh -V && tini --version && \
    groupadd --gid 10001 poster && \
    useradd --uid 10001 --gid 10001 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin poster && \
    getent passwd 10001 >/dev/null && \
    python -c "from zoneinfo import ZoneInfo; assert ZoneInfo('Europe/Bucharest').key == 'Europe/Bucharest'"

WORKDIR /app
COPY requirements.txt ./
COPY marketing_poster ./marketing_poster
COPY tests ./tests
# The offline suite (fake Telegram/Meta/R2, local Git fixture) gates the image.
RUN python -m unittest discover -s tests -t . && \
    python -m marketing_poster simulate >/dev/null && \
    rm -rf tests && find /app -name __pycache__ -prune -exec rm -rf {} +

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp \
    POSTER_MODE=dry-run POSTER_DATA_DIR=/data
USER 10001:10001
ENTRYPOINT ["/usr/bin/tini", "--", "python", "-m", "marketing_poster"]
CMD ["run"]
