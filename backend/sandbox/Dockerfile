ARG PYTHON_IMAGE=python:3.12-slim
ARG NODE_IMAGE=node:24-bookworm-slim
ARG GO_IMAGE=golang:1.25-bookworm
FROM ${NODE_IMAGE} AS node
FROM ${GO_IMAGE} AS go
FROM ${PYTHON_IMAGE} AS base
RUN groupadd -g 10000 collector && useradd -u 10000 -g collector collector \
    && groupadd -g 10001 agent && useradd -u 10001 -g agent agent \
    && install -d -m 0755 /work /work/in /opt/aiws \
    && install -d -o agent -g agent -m 0755 /work/out \
    && install -d -o collector -g collector -m 0700 /work/export
COPY --chmod=0444 entry.py /opt/aiws/entry.py
ENV MPLCONFIGDIR=/tmp/matplotlib PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["/usr/bin/sleep", "infinity"]

FROM base AS data
RUN pip install --no-cache-dir pandas==2.3.3 numpy==2.3.5 scipy==1.16.3 matplotlib==3.10.7 openpyxl==3.1.5

FROM base AS coding
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=go /usr/local/go /usr/local/go
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir mcp==1.26.0
ENV GOTOOLCHAIN=local GOPROXY=off PATH=/usr/local/go/bin:$PATH

FROM base AS browser
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
RUN pip install --no-cache-dir playwright==1.58.0 \
    && pip check && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

FROM base AS office
RUN apt-get update && apt-get install -y --no-install-recommends libreoffice-writer libreoffice-calc libreoffice-impress \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir pypdf==6.10.2 openpyxl==3.1.5 python-docx==1.2.0 \
    python-pptx==1.0.2 matplotlib==3.10.7 reportlab==4.4.5 Pillow==12.2.0
