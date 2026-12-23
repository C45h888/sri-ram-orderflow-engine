# Hermes runtime shell — the interpretation instance for this runtime.
#
# Composition, not a fork: the base is the published upstream image and our
# layer adds a profile, a render step, and the market and compute clients. Build
# context is ./hermes, so the repo root — and its live .env — never enters
# the builder.
#
# Pin the digest: pass HERMES_IMAGE=nousresearch/hermes-agent@sha256:<digest>
# at build time. The tag alone is a moving target.
ARG HERMES_IMAGE=nousresearch/hermes-agent:latest
FROM ${HERMES_IMAGE}

# Redeclare after FROM so the provenance label records the actual base ref.
ARG HERMES_IMAGE

LABEL crypto-ai-anal.component="hermes-runtime-shell" \
      crypto-ai-anal.base-image="${HERMES_IMAGE}"

# Everything we own lives under /opt/market; /opt/hermes (code + venv) and
# /opt/data (the profile volume) are upstream's.
COPY profile/ /opt/market/profile/
COPY plugins/ /opt/market/plugins/
COPY render.py /opt/market/render.py
COPY entrypoint.sh /opt/market/entrypoint.sh
RUN chmod 0755 /opt/market/entrypoint.sh /opt/market/render.py

# The dispatcher must stay in the chain: it execs /init when we are PID 1 and
# falls back to the stage2 bootstrap when the platform owns PID 1 (docker
# compose run). Our wrapper renders the profile first, then hands over, so
# both paths see a rendered config.
ENTRYPOINT ["/opt/market/entrypoint.sh"]
CMD []
