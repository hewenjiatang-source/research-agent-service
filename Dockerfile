# Research Agent Service: FastAPI wrapper around finance-research-agent.
FROM python:3.12-slim

# The agent is pinned to a commit so the image is reproducible.
ARG AGENT_REPO=https://github.com/hewenjiatang-source/finance-research-agent.git
ARG AGENT_REF=b40017b7c9d2460587185edf334c2b33af7cb5d3

RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*

RUN git clone --quiet "$AGENT_REPO" /opt/agent \
 && git -C /opt/agent checkout --quiet "$AGENT_REF" \
 && rm -rf /opt/agent/.git

# CPU-only torch first: the default wheel bundles CUDA and is several GB larger.
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu \
 && pip install --no-cache-dir -r /opt/agent/requirements.txt

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
# The eval harness ships in the image so the live eval runs the exact code that is deployed.
COPY eval ./eval

# Run as a non-root user. The agent writes its SQLite memory store to data/memory.db
# relative to the working directory (/app), so /app must be writable.
RUN useradd --create-home svc && chown -R svc /opt/agent /app
USER svc

# AGENT_REF is part of the report cache key: a new agent version starts with an empty cache.
ENV AGENT_DIR=/opt/agent \
    AGENT_CONFIG=/opt/agent/configs/finance.yaml \
    AGENT_REF=$AGENT_REF \
    PYTHONUNBUFFERED=1 \
    LOG_FORMAT=json \
    PORT=8080

# No uvicorn access log: Cloud Run already logs every request with its latency.
CMD ["sh", "-c", "exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port \"$PORT\" --no-access-log"]
