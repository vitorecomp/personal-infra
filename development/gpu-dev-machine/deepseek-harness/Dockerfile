FROM docker.io/library/node:22-bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    DSH_HOME=/dsh-home \
    NODE_ENV=production

# package-lock.json pins dsh's whole dependency tree: the image is rebuilt on each fresh data disk, and its
# dependencies use version ranges (a new release of one of them must not change what boots).
COPY package.json package-lock.json /opt/dsh/
RUN apt-get update -qq && \
    apt-get install -y -qq --no-install-recommends \
      bash ca-certificates curl git python3 ripgrep && \
    rm -rf /var/lib/apt/lists/* && \
    npm ci --omit=dev --no-audit --no-fund --prefix /opt/dsh && \
    ln -s /opt/dsh/node_modules/.bin/dsh /usr/local/bin/dsh && \
    npm cache clean --force && \
    install -d -m 0755 -o node -g node /dsh-home /workspace

# Caddy fronts `dsh web` on :3080 (HTTP + WebSocket) and logs visitors in without a password (see entrypoint.sh).
# Static Go binary from the official image; same version as the edge proxy in cloud/edge.
COPY --from=docker.io/library/caddy:2.11.9-alpine /usr/bin/caddy /usr/local/bin/caddy
COPY cordis.patch.yml.template /etc/deepseek-harness/cordis.patch.yml.template
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh

USER node
WORKDIR /workspace

EXPOSE 3080

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
