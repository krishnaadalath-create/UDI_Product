# UNTESTED: Docker was not available in the authoring environment (see docs/DEPLOYMENT.md). Tested Node is 26 (override with --build-arg NODE_VERSION=...).
# syntax=docker/dockerfile:1
ARG NODE_VERSION=26
FROM node:${NODE_VERSION}-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY index.html tsconfig.json vite.config.ts ./
COPY src ./src
RUN npm run build

# Unprivileged nginx (listens on 8080, runs as a non-root user). *.template files in /etc/nginx/templates are rendered with the container's environment at start.
FROM nginxinc/nginx-unprivileged:1.27-alpine
ENV API_UPSTREAM=api:8000 UPLOAD_MAX_BODY=210m
COPY deploy/default.conf.template /etc/nginx/templates/default.conf.template
COPY deploy/security-headers.conf /etc/nginx/snippets/security-headers.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 8080
