# syntax=docker/dockerfile:1
# Built with the repo root as the context (see docker-compose.yml). The allowlist for that
# context is Dockerfile.dockerignore next to this file.

# Keep equal to .nvmrc; CI fails when they differ.
ARG NODE_VERSION=26

FROM node:${NODE_VERSION}-alpine AS build
WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci
COPY frontend/ ./
RUN npm run build

FROM caddy:2.11-alpine
COPY --from=build /app/dist /srv
COPY Caddyfile /etc/caddy/Caddyfile
