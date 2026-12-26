# Official reference MCP memory server over native Streamable HTTP with a named data volume.
# The knowledge graph lives in /data/memory.jsonl (volume memory-data); no data is baked into the image.
FROM node:24-alpine

# Pinned official npm package; install globally and drop the npm cache to keep the layer thin.
RUN npm install -g --no-fund --no-audit @modelcontextprotocol/server-memory@2.2.4 \
    && npm cache clean --force

ENV HOST=0.0.0.0 \
    PORT=3001 \
    MEMORY_FILE_PATH=/data/memory.jsonl \
    NODE_ENV=production

# node:24-alpine ships a non-root "node" user (uid 1000); fresh named volumes inherit this ownership.
RUN mkdir -p /data && chown node:node /data

USER node

EXPOSE 3001

CMD ["mcp-server-memory", "--transport", "streamable-http"]
