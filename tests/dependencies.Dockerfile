# Dedicated verification image; never a second deployed application.
FROM python:3.14-slim-bookworm@sha256:b295aff0442bf828c71e01c8e6f4eab2076635fd84acc31099132efda6baffb7
WORKDIR /app
COPY requirements.txt constraints-python314.txt packages.txt ./
RUN apt-get update \
    && xargs apt-get install -y --no-install-recommends < packages.txt \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --prefer-binary -r requirements.txt \
    && python -m pip check
COPY app.py zynd_*.py ./
COPY zynd_growth ./zynd_growth
COPY config ./config
COPY tests ./tests
COPY scripts/check-dependency-runtime.py ./scripts/check-dependency-runtime.py
RUN python -B scripts/check-dependency-runtime.py --skip-browser \
    && python -B -m unittest discover -s tests -q
