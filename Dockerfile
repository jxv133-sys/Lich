FROM python:3.12-slim

# The supervisor starts the OpenHands agent sandbox as a sibling container,
# through the host's Docker socket, so it needs the docker CLI (not a daemon).
COPY --from=docker:cli /usr/local/bin/docker /usr/local/bin/docker

WORKDIR /app

# 1. Dependencies (the OpenHands SDK and friends: the slow part). Installed
#    from pyproject.toml alone, with an empty stand-in package, so this layer
#    is reused on every rebuild until pyproject.toml changes. The pip cache
#    lives outside the image (BuildKit cache mount), so even then only new or
#    changed packages are downloaded, and the image stays small.
# Only pyproject.toml: copying anything else here (README.md was) makes every
# edit to it reinstall all dependencies.
COPY pyproject.toml ./
RUN --mount=type=cache,target=/root/.cache/pip \
    mkdir lich && touch lich/__init__.py \
    && pip install ".[openhands]" \
    && rm -rf lich build

# 2. Lich's own code: a few seconds, rebuilt on every code change.
COPY lich ./lich
RUN pip install --no-cache-dir --no-deps --force-reinstall .

ENV LICH_CONFIG=/config/lich.toml \
    GOAL_FILE=/config/goal.md \
    PYTHONUNBUFFERED=1
WORKDIR /projects
EXPOSE 8765
ENTRYPOINT ["lich"]
CMD ["web"]
