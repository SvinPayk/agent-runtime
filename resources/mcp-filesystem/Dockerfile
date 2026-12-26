# Official reference MCP filesystem server over native Streamable HTTP, read-only notes.
# The notes directory is mounted at /data:ro by compose; this image contains no notes.
FROM node:24-alpine

# Pinned official npm package; install globally and drop the npm cache to keep the layer thin.
RUN npm install -g --no-fund --no-audit @modelcontextprotocol/server-filesystem@2.6.0 \
    && npm cache clean --force

ENV HOST=0.0.0.0 \
    PORT=3001 \
    NODE_ENV=production

# node:24-alpine ships a non-root "node" user (uid 1000).
USER node

EXPOSE 3001

CMD ["mcp-server-filesystem", "--transport", "streamable-http", "--read-only", "/data"]
