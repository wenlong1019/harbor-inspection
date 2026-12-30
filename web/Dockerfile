ARG BASE_IMAGE=python:3.12-slim-bookworm
FROM ${BASE_IMAGE}
COPY --chmod=755 .web-tools/codex .web-tools/codex-code-mode-host /usr/local/bin/
RUN echo "edfc602904a8b44824d8741ee1c38574ba880734157e17181de72aa56deac316  /usr/local/bin/codex" | sha256sum -c - \
 && echo "f7d8d2508f4c757b712ba736579b95d3249b602245136760cd95770cd21d9fec  /usr/local/bin/codex-code-mode-host" | sha256sum -c - \
 && codex --version
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY web/requirements.txt /tmp/web-requirements.txt
COPY .web-wheels /tmp/wheels
RUN pip install --no-cache-dir --no-index --find-links=/tmp/wheels -r /tmp/web-requirements.txt
COPY *.py ./
COPY configs/ configs/
COPY prompts/ prompts/
COPY schemas/ schemas/
COPY web/ web/
CMD ["python", "-m", "inspection_web"]
