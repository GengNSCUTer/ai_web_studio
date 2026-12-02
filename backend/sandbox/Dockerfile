ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}
RUN pip install --no-cache-dir pypdf==6.10.2 openpyxl==3.1.5 python-docx==1.2.0 \
    python-pptx==1.0.2 matplotlib==3.10.7 reportlab==4.4.5 Pillow==12.2.0 \
    && groupadd -g 10000 collector && useradd -u 10000 -g collector collector \
    && groupadd -g 10001 agent && useradd -u 10001 -g agent agent \
    && install -d -m 0755 /work /work/in /opt/aiws \
    && install -d -o agent -g agent -m 0755 /work/out \
    && install -d -o collector -g collector -m 0700 /work/export
COPY --chmod=0444 entry.py /opt/aiws/entry.py
ENV MPLCONFIGDIR=/tmp/matplotlib PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["/usr/bin/sleep", "infinity"]
