FROM python:3.11-slim

RUN pip install --no-cache-dir pytest ruff \
    && useradd -m -u 10001 sandbox

USER sandbox
WORKDIR /workspace
