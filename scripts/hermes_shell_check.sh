#!/bin/sh
# Hermes runtime shell — phase 0 acceptance.
#
# Proves the base composition before any data surface is attached:
#   1. the image builds from the pinned base
#   2. the container boots through upstream's dispatcher
#   3. the profile is rendered into HERMES_HOME
#   4. the toolset selection is the one this repo chose
#   5. the model path answers (skipped when no key is configured)
#
# No gateway, no Telegram, no Redis, no Postgres — those are later phases.
#
#   ./scripts/hermes_shell_check.sh            # full run
#   ./scripts/hermes_shell_check.sh --no-model # structural checks only (no model calls)
#   ./scripts/hermes_shell_check.sh --env-file /path/staging.env --project hermes-stage33
set -u

cd "$(dirname "$0")/.." || exit 1

RUN_MODEL=1
ENV_FILE=".env"
PROJECT_NAME=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --no-model) RUN_MODEL=0; shift ;;
        --env-file)
            [ "$#" -ge 2 ] || { echo "--env-file needs a path" >&2; exit 2; }
            ENV_FILE=$2; shift 2 ;;
        --project)
            [ "$#" -ge 2 ] || { echo "--project needs a name" >&2; exit 2; }
            PROJECT_NAME=$2; shift 2 ;;
        *)
            echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done

compose() {
    if [ -n "$PROJECT_NAME" ]; then
        docker compose --env-file "$ENV_FILE" -p "$PROJECT_NAME" "$@"
    else
        docker compose --env-file "$ENV_FILE" "$@"
    fi
}

# The profile is env-driven: .env picks the provider/model, render.py writes
# it into config.yaml, and this check asserts that render equals intent.
WANT_PROVIDER=$(grep -E '^HERMES_PROVIDER=' "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2)
[ -n "$WANT_PROVIDER" ] || WANT_PROVIDER=minimax
WANT_MODEL=$(grep -E '^HERMES_MODEL=' "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2)
[ -n "$WANT_MODEL" ] || WANT_MODEL=MiniMax-M3.1-Flash
case "$WANT_PROVIDER" in
    openrouter) MODEL_KEY=OPENROUTER_API_KEY ;;
    *)
        if grep -qE '^HERMES_MINIMAX_API_KEY=.+' "$ENV_FILE" 2>/dev/null; then
            MODEL_KEY=HERMES_MINIMAX_API_KEY
        else
            MODEL_KEY=NOOA_API_KEY
        fi
        ;;
esac

FAILED=0
ok()   { printf '  PASS  %s\n' "$1"; }
bad()  { printf '  FAIL  %s\n' "$1"; FAILED=$((FAILED + 1)); }
skip() { printf '  SKIP  %s\n' "$1"; }

# Prefer the already-running service: Hermes 1.0.8 routes `-z` through the
# profile gateway, which a sibling one-shot compose-run container cannot reach.
# Flags run through the `hermes` CLI; file commands run directly via exec.
HERMES_RUNNING=0
if compose ps --status running --services 2>/dev/null | grep -qx hermes; then
    HERMES_RUNNING=1
fi
run_hermes() {
    if [ "$HERMES_RUNNING" -eq 1 ]; then
        case "${1:-}" in
            -*) compose exec -T hermes hermes "$@" 2>&1 ;;
            *)  compose exec -T hermes "$@" 2>&1 ;;
        esac
    else
        compose run --rm -T hermes "$@" 2>&1
    fi
}

echo "== 1. base image =="
BASE=$(compose config --format json 2>/dev/null | python3 -c \
    "import json,sys; print(json.load(sys.stdin)['services']['hermes']['build']['args']['HERMES_IMAGE'])" 2>/dev/null)
echo "  base: ${BASE:-unknown}"
case "${BASE:-}" in
    *@sha256:*) ok "base image is pinned by digest" ;;
    *)          bad "HERMES_IMAGE is not digest-pinned (:latest is not release evidence)" ;;
esac
if docker image inspect "${BASE%%@*}" >/dev/null 2>&1; then
    DIGEST=$(docker image inspect --format '{{index .RepoDigests 0}}' "${BASE%%@*}" 2>/dev/null)
    ok "base image present (${DIGEST:-no digest})"
elif docker image inspect "$BASE" >/dev/null 2>&1; then
    ok "base image present ($BASE)"
else
    skip "base image is resolved from the pinned digest at build time ($BASE)"
fi

echo "== 2. build =="
if compose build hermes >/dev/null 2>&1; then
    ok "hermes image builds"
else
    bad "hermes image build failed (run: docker compose build hermes)"
    exit 1
fi
HERMES_IMAGE_REF=$(compose config --format json 2>/dev/null | python3 -c \
    "import json,sys; print(json.load(sys.stdin)['services']['hermes']['image'])" 2>/dev/null)
BUILT_BASE=$(docker image inspect "${HERMES_IMAGE_REF:-crypto-ai-anal-hermes:latest}" \
    --format '{{index .Config.Labels "crypto-ai-anal.base-image"}}' 2>/dev/null)
if [ -n "$BUILT_BASE" ] && [ "$BUILT_BASE" = "$BASE" ]; then
    ok "built Hermes artifact records the pinned base: $BUILT_BASE"
else
    bad "built Hermes artifact base (${BUILT_BASE:-missing}) does not match config (${BASE:-missing})"
fi

echo "== 3. boots through the dispatcher =="
VER=$(run_hermes --version | grep -m1 '^Hermes Agent' )
case "$VER" in
    'Hermes Agent'*) ok "boots: $VER" ;;
    *)              bad "hermes --version produced no version line" ;;
esac

echo "== 4. profile rendered =="
CFG=$(run_hermes cat /opt/data/config.yaml)
case "$CFG" in
    *"provider: $WANT_PROVIDER"*) ok "config.yaml rendered with the $WANT_PROVIDER provider" ;;
    *)                            bad "config.yaml provider is not $WANT_PROVIDER"; printf '%s\n' "$CFG" | head -20 ;;
esac
case "$CFG" in
    *"default: $WANT_MODEL"*) ok "config.yaml model default is $WANT_MODEL" ;;
    *)                        bad "config.yaml model default is not $WANT_MODEL" ;;
esac
case "$CFG" in
    *'coding_context: "off"'*|*"coding_context: 'off'"*|*'coding_context: off'*)
        ok "coding_context is off" ;;
    *) bad "coding_context is not off (focus would collapse the toolset list)" ;;
esac
case "$CFG" in
    *'${'*) bad "an unresolved placeholder survived rendering" ;;
    *)      ok "no unresolved placeholders" ;;
esac
case "$CFG" in
    *'cli: [market, market_compute, web, memory]'*)
        ok "CLI toolset includes market_compute" ;;
    *)  bad "CLI toolset does not include market_compute" ;;
esac

SOUL=$(run_hermes cat /opt/data/SOUL.md)
case "$SOUL" in
    *'# Identity'*) ok "SOUL.md installed at the identity slot" ;;
    *)              bad "SOUL.md not installed" ;;
esac

echo "== 5. toolset selection =="
if [ "$RUN_MODEL" -eq 0 ]; then
    skip "toolset model listing (--no-model)"
else
    TOOLS=$(run_hermes -z "List the names of the tools you can call, one per line, and nothing else." || true)
    case "$TOOLS" in
        *web_search*|*web*) ok "web toolset is reachable" ;;
        *)                  bad "web toolset not visible (model path may be down)"; printf '%s\n' "$TOOLS" | head -10 ;;
    esac
    case "$TOOLS" in
        *compute*) ok "compute tool is reachable on the CLI surface" ;;
        *)         bad "compute tool not visible on the CLI surface" ;;
    esac
    case "$TOOLS" in
        *wall_analysis*) ok "wall_analysis tool is reachable on the CLI surface" ;;
        *)               bad "wall_analysis tool not visible on the CLI surface" ;;
    esac
fi

echo "== 6. model path =="
if [ "$RUN_MODEL" -eq 0 ]; then
    skip "model call (--no-model)"
elif [ -z "$(grep -E "^${MODEL_KEY}=.+" "$ENV_FILE" 2>/dev/null)" ]; then
    skip "model call (${MODEL_KEY} is not set in ${ENV_FILE})"
else
    OUT=$(run_hermes -z "Reply with exactly: SHELL-OK")
    case "$OUT" in
        *SHELL-OK*) ok "model answered through the one-shot path" ;;
        *)          bad "model call failed: $(printf '%s' "$OUT" | tail -5)" ;;
    esac
fi

echo
if [ "$FAILED" -eq 0 ]; then
    echo "PHASE 0: PASS"
    exit 0
fi
echo "PHASE 0: FAIL (${FAILED} check(s))"
exit 1
