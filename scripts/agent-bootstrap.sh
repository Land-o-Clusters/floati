#!/bin/sh
set -eu

cd -P -- "$(dirname -- "$0")/.."
version=3.12.13
missing_python() {
    printf 'Install uv, then run: uv python install %s\n' "$version" >&2
    exit 1
}
command -v uv >/dev/null 2>&1 || missing_python
managed=$(uv --offline --no-config python dir) || missing_python
managed=$(cd -P -- "$managed" && pwd -P) || missing_python
# Ignore the checkout's venv when selecting its base, including on reruns.
python=$(uv --offline --no-config python find --system --no-project --managed-python \
    --no-python-downloads --resolve-links "$version") || missing_python
case "$python" in
    "$managed"/*) ;;
    *) missing_python ;;
esac
[ -f "$python" ] && [ -x "$python" ] && [ ! -L "$python" ] || missing_python
[ "$("$python" -I -B --version)" = "Python $version" ] || missing_python
exec "$python" -I -B scripts/agent_bootstrap.py "$@"
