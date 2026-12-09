ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}
ARG PIP_INDEX_URL=https://pypi.org/simple

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /opt/blackbox
COPY blackbox/requirements.txt /opt/blackbox/requirements.txt
RUN pip install --no-cache-dir --index-url "${PIP_INDEX_URL}" \
    -r /opt/blackbox/requirements.txt

COPY blackbox/ /opt/blackbox/
RUN chmod +x /opt/blackbox/run.sh && mkdir -p /results /fixtures

ENTRYPOINT ["/opt/blackbox/run.sh"]
