FROM python:3.12-slim
RUN python -m venv /opt/venv && /opt/venv/bin/python -m pip install --no-cache-dir pytest==8.3.5
RUN mkdir /workspace && chown 65534:65534 /workspace
WORKDIR /workspace
