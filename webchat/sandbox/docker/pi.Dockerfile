FROM --platform=linux/amd64 node:22-bookworm

ARG PI_VERSION=1.9.1
ARG PI_PACKAGE=@earendil-works/pi-coding-agent

RUN apt-get update \
 && apt-get install -y --no-install-recommends bash ca-certificates coreutils \
 && rm -rf /var/lib/apt/lists/* \
 && npm install --global --omit=dev "${PI_PACKAGE}@${PI_VERSION}" \
 && npm cache clean --force \
 && pi --version

RUN useradd --create-home --uid 10001 pi \
 && mkdir -p /workspace/sessions /workspace/pi-sessions /workspace/pi-agent \
 && chown -R pi:pi /workspace

USER pi
WORKDIR /workspace/sessions/default
ENV PI_CODING_AGENT_DIR=/workspace/pi-agent

CMD ["sleep", "infinity"]
