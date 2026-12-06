# SPDX-License-Identifier: AGPL-3.0-only
# Ahoy! push relay, Node adapter. Zero runtime dependencies: Node runs the TypeScript
# sources directly (type stripping), so there is no build step and no npm install.
#
#   docker build -t ahoy-relay relay/
#   docker run --rm -p 8787:8787 --env-file relay.env ahoy-relay
#
# For reproducible builds, pin the base image by digest (docker pull, then
# `docker inspect --format '{{index .RepoDigests 0}}' node:26-alpine`).
FROM node:26-alpine

WORKDIR /app
COPY package.json ./
COPY src ./src

ENV NODE_ENV=production \
    HOST=0.0.0.0 \
    PORT=8787

USER node
EXPOSE 8787
CMD ["node", "src/server.ts"]
