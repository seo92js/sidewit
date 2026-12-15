# Static assets are platform-independent: build them natively, even for a foreign target.
FROM --platform=$BUILDPLATFORM node:24-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
# .npmrc stays out of the build context (it may hold tokens); enforce engines here instead.
RUN npm ci --engine-strict
COPY . .
RUN npm run build

# Runs as the unprivileged nginx user (UID 101) on port 8080; pid and temp files live in /tmp.
FROM nginxinc/nginx-unprivileged:1.27-alpine
COPY nginx/default.conf /etc/nginx/conf.d/default.conf
COPY nginx/sidewit-*.conf /etc/nginx/snippets/
COPY --from=build /app/dist /usr/share/nginx/html

COPY --from=build /app/LICENSE /usr/share/nginx/html/LICENSE
USER 101
