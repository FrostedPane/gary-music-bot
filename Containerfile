# Locked-down image for the music bot.
# Base image is pinned by digest so it can't change underneath us.
FROM docker.io/library/python:3.15-slim@sha256:3c5426211a36454d7a58b31e306cfefaac2c63b016e9f1a067b652ec602a4d15

# FFmpeg from Debian's signed package repository
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

# Unprivileged user with no home directory and no login shell
RUN useradd --system --uid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin bot

WORKDIR /app

# Every package is pinned to an exact version AND checksum; pip refuses anything that doesn't match.
# Prebuilt wheels only, so no package gets to run its own build script during install.
COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: --root-user-action=ignore -r requirements.lock \
 && pip uninstall -y --root-user-action=ignore pip

COPY bot.py .

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/cache

USER 10001
CMD ["python", "bot.py"]
