# Stage 1: Build React SPA
FROM node:20-alpine@sha256:fb4cd12c85ee03686f6af5362a0b0d56d50c58a04632e6c0fb8363f609372293 AS build

WORKDIR /app

ARG VITE_DEV_HOST
ARG VITE_DEV_PORT
ARG VITE_API_PROXY_TARGET
ARG VITE_API_PROXY_SECURE

ENV VITE_DEV_HOST=${VITE_DEV_HOST}
ENV VITE_DEV_PORT=${VITE_DEV_PORT}
ENV VITE_API_PROXY_TARGET=${VITE_API_PROXY_TARGET}
ENV VITE_API_PROXY_SECURE=${VITE_API_PROXY_SECURE}

# TC-089: cài đúng phiên bản + integrity trong package-lock.json, chỉ từ registry chính thức, không chạy lifecycle script
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts --registry=https://registry.npmjs.org/

COPY . .
RUN npm run build

# Stage 2: Serve with Nginx
FROM nginx:alpine@sha256:25a0ee122bb000ec1286aa01f6dd34c8e01fb1a2c730e723398c513093cdc2c8

# Fail the build if a replacement image lacks the VM authorization module.
RUN nginx -V 2>&1 | grep -q -- --with-http_auth_request_module

# Sao chép cấu hình Nginx tùy chỉnh để xử lý React Router SPA và proxy API
COPY nginx.conf.template /etc/nginx/templates/default.conf.template

# Sao chép build tĩnh từ stage 1 vào Nginx webroot
COPY --from=build /app/dist /usr/share/nginx/html

CMD ["nginx", "-g", "daemon off;"]
