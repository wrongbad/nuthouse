# The project image for a project without its own .nuthouse/Dockerfile.
FROM debian:trixie-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git procps ripgrep \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /workspace
