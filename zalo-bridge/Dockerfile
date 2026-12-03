FROM node:22-bookworm-slim
ENV NODE_ENV=production
WORKDIR /app
COPY package*.json ./
RUN npm ci --omit=dev --ignore-scripts
COPY bridge.mjs ./
USER 1000:1000
CMD ["node", "bridge.mjs"]
