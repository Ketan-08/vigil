FROM python:3.12-slim

# git: Vigil clones repos and commits fixes. pytest: to run the target service's tests.
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . pytest

COPY config ./config
ENV VIGIL_DATA_DIR=/data
EXPOSE 8000
CMD ["vigil", "serve", "--port", "8000"]
