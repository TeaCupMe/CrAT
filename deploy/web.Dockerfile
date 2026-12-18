FROM node:24-bookworm-slim AS build
WORKDIR /app
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY apps/web/package.json apps/web/package.json
RUN corepack pnpm install --frozen-lockfile
COPY apps/web apps/web
COPY packages/contracts/schemas packages/contracts/schemas
COPY examples examples
RUN corepack pnpm --filter @crat/web build
FROM nginx:stable-alpine
COPY deploy/crat.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/apps/web/dist /usr/share/nginx/html
