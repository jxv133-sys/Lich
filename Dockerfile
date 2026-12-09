FROM python:3.12-slim

# Lich starts the agent's sandbox as a sibling container, through the host's
# Docker socket, so it needs the docker CLI (not a daemon).
COPY --from=docker:cli /usr/local/bin/docker /usr/local/bin/docker

WORKDIR /app
# Standard library only: installing is a few seconds.
COPY pyproject.toml ./
COPY lich ./lich
RUN pip install --no-cache-dir .

ENV LICH_CONFIG=/config/lich.toml \
    GOAL_FILE=/config/goal.md \
    PYTHONUNBUFFERED=1
WORKDIR /projects
EXPOSE 8765
ENTRYPOINT ["lich"]
CMD ["web"]
