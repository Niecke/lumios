# ---- Stage 1: Build ----
FROM docker.io/library/node:26.13.1-alpine@sha256:6bd9ab43c0ec0190ca7b2d193906cb8b7edf6e7f4afa43ddeccd6452710bffb5 AS builder

WORKDIR /build

COPY package.json package-lock.json ./
RUN npm ci

COPY . .
RUN npm run build


# ---- Stage 2: Runtime ----
FROM docker.io/nginx/nginx-unprivileged:1.31.10-alpine@sha256:2f67b750ab262c5821e067286dd0dc1adaee0ee8418fbe4956e751ac614b668a

ARG GIT_SHA=dev
ARG BUILD_TIMESTAMP=unknown
ENV GIT_SHA=${GIT_SHA}
ENV BUILD_TIMESTAMP=${BUILD_TIMESTAMP}

USER root

ENV NGINX_ENVSUBST_FILTER=^(BACKEND_URL|BACKEND_HOST|BACKEND_FORWARDED_FOR|S3_ENDPOINT_URL)$
# X-Forwarded-For of the /api/ proxy (see nginx.conf.template): nginx appends
# the peer address unless the chart sets $http_x_forwarded_for (pass through).
ENV BACKEND_FORWARDED_FOR=\$proxy_add_x_forwarded_for

COPY --from=builder /build/dist /usr/share/nginx/html
COPY nginx.conf.template /etc/nginx/templates/default.conf.template
COPY generate-config.sh /docker-entrypoint.d/40-generate-config.sh
RUN chmod +x /docker-entrypoint.d/40-generate-config.sh

# Unprivileged image: nginx runs as UID 101 and the chart mounts a read-only
# root filesystem. config.js and version.json are written to /tmp at start.
USER 101

EXPOSE 8080
