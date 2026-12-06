FROM ubuntu@sha256:534baea6a22c03a63003dbc8dbe78fe34bc0d7e595d9a9dc9834884ff530eb55

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        docker.io \
        fonts-liberation \
        git \
        libasound2t64 \
        libnspr4 \
        libnss3 \
        sudo \
    && rm -rf /var/lib/apt/lists/*
