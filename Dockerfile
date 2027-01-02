FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN addgroup --system marketflow && adduser --system --ingroup marketflow marketflow

# Dependencies are PyPI wheels (pinned in requirements.txt), so no git or
# build toolchain is needed in the image.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY market_service ./market_service
COPY alembic ./alembic
COPY alembic.ini ./alembic.ini

# F4 provenance: which tree is inside this image. Build passes
# GIT_SHA/GIT_DIRTY/BUILD_UTC; entrypoints log the file's single line at
# startup so every deploy — and every verdict — can quote it. Uncommitted
# trees build fine but stamp dirty=true (visible, never silent).
ARG GIT_SHA=unknown
ARG GIT_DIRTY=unknown
ARG BUILD_UTC=unknown
LABEL crypto-ai-anal.git-sha=${GIT_SHA} \
      crypto-ai-anal.git-dirty=${GIT_DIRTY} \
      crypto-ai-anal.build-utc=${BUILD_UTC}
RUN printf 'GIT_SHA=%s\nGIT_DIRTY=%s\nBUILD_UTC=%s\n' \
      "${GIT_SHA}" "${GIT_DIRTY}" "${BUILD_UTC}" > /app/BUILD_PROVENANCE

# The canonical client modules may arrive from a source checkout with private
# mode bits. The runtime user must be able to import the complete package.
RUN chmod -R a+rX /app/market_service /app/alembic /app/alembic.ini

USER marketflow

# Each service specifies its own command via docker-compose. No default CMD
# here so the image is reusable for data-access, calculations, analysis,
# orchestrator, collector, and collator.
