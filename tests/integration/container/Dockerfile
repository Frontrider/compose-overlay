FROM python:3.11-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl passwd \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY . /src

RUN pip install --no-cache-dir '.[dev]'
RUN pip install --no-cache-dir udocker

RUN useradd --create-home --uid 1000 app \
    && chown -R app:app /src

USER app
ENV HOME=/home/app

RUN udocker install

CMD ["pytest", "tests/test_integration_udocker.py"]
