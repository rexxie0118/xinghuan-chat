FROM --platform=linux/amd64 node:22-bookworm

ARG PI_VERSION=1.9.1
ARG PI_PACKAGE=@earendil-works/pi-coding-agent
ARG PI_UID=10001

RUN apt-get update \
 && apt-get install -y --no-install-recommends bash ca-certificates coreutils gosu \
 && rm -rf /var/lib/apt/lists/* \
 && npm install --global --omit=dev "${PI_PACKAGE}@${PI_VERSION}" \
 && npm cache clean --force \
 && pi --version \
 && useradd --create-home --uid "${PI_UID}" pi \
 && mkdir -p /workspace/sessions /workspace/pi-sessions /workspace/pi-agent

# The runtime's first command chowns the newly mounted named volume, then drops
# the init process to the unprivileged pi user.
CMD ["sh", "-c", "chown -R pi:pi /workspace && exec gosu pi sleep infinity"]
