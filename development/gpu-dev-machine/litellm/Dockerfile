FROM docker.io/library/python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1

# The admin UI needs a database (litellm-db): LiteLLM drives it with prisma, whose CLI runs on Node. Install Node into
# prisma's own cache dir, pinned (prisma would fetch the latest), plus libatomic1, which Node's prebuilt binary needs and
# the slim image lacks; then `prisma generate` downloads the engines, so the container needs no download at start.
# constraints.txt pins every transitive Python dependency (the image is rebuilt on each fresh disk).
COPY constraints.txt /tmp/constraints.txt
RUN apt-get update -qq && \
    apt-get install -y -qq --no-install-recommends ca-certificates curl libatomic1 && \
    rm -rf /var/lib/apt/lists/* && \
    pip install --no-cache-dir -c /tmp/constraints.txt "litellm[proxy]==1.109.1" "prisma==0.15.0" && \
    python3 -m nodeenv --prebuilt --node=22.23.5 /root/.cache/prisma-python/nodeenv && \
    cd "$(python3 -c 'import litellm, os; print(os.path.dirname(litellm.__file__))')/proxy" && \
    prisma generate --schema schema.prisma

WORKDIR /app
COPY config.yaml /app/config.yaml
COPY entrypoint.sh /usr/local/bin/litellm-entrypoint
RUN chmod 0755 /usr/local/bin/litellm-entrypoint

EXPOSE 4000

ENTRYPOINT ["/usr/local/bin/litellm-entrypoint"]
