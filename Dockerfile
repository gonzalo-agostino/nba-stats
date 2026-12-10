FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
# Immutable archive fixes system package resolution; no live apt mirrors.
RUN rm -f /etc/apt/sources.list.d/debian.sources \
    && echo 'deb [check-valid-until=no] https://snapshot.debian.org/archive/debian/20261201T000000Z/ bookworm main' > /etc/apt/sources.list \
    && apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /usr/local/bin/uv
RUN useradd -m -u 1000 user
ENV HOME=/home/user PATH="/home/user/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 UV_PYTHON_DOWNLOADS=never PORT=8080 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 LOKY_MAX_CPU_COUNT=1
WORKDIR /home/user/app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY configs ./configs
# Editable install preserves config._project_root() and data paths.
RUN uv sync --locked --no-dev --no-cache --verbose --python /usr/local/bin/python > /home/user/build-resolution.log 2>&1 \
    || (cat /home/user/build-resolution.log && exit 1)
RUN true \
    && mkdir -p data/warehouse data/raw data/processed artifacts/models \
    && chown -R user:user /home/user/app
USER user
EXPOSE 8080
CMD ["sh", "-c", "uvicorn nba_stats.api.app:app --host 0.0.0.0 --port ${PORT:-8080}"]
