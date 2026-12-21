# pi resident-agent image

Build from the repository root:

```bash
docker build --platform linux/amd64 \
  -f webchat/sandbox/docker/pi.Dockerfile \
  -t xinghuan/pi-agent:1.9.1-node22-bookworm .
```

The npm package and CLI are pinned to pi 1.9.1. Runtime containers mount a
key-scoped Docker volume at `/workspace`; RPC sessions live under
`/workspace/pi-sessions`.
