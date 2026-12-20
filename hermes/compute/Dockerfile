FROM python:3.12-slim-bookworm

# Only the interpreter, libseccomp, and these source files: no workspace,
# market client, environment file, Docker client/socket, or service credentials.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libseccomp2 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/compute
COPY --chmod=0444 server.py runner.py wall.py wall_runner.py ./
USER 10001:10001
ENTRYPOINT ["python", "-IB", "/opt/compute/server.py"]
