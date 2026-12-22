#!/bin/bash
# Stop gate: generated CLI docs and focused unittest modules, using the
# contributor environment (.venv/bin/python -B -m unittest), never discovery.
# Full discovery, manifest and artifact selftest stay with the full gate and CI.
# macq status is text: unknown formats fail open to a skip. A ticket race
# shares the 55-second budget with tests. A timeout alone never blocks Stop.
set -eu
skip() {
    echo 'queue busy or hold active: gate skipped, run the full checks before merging'
    exit 0
}

if [[ ${1:-} == --checks ]]; then
    state=$2
    touch "$state/started"
    shift 2
    python=.venv/bin/python
    [[ -x $python ]] || python=python3
    "$python" -B -m floati.command_codegen --check || echo command_codegen >> "$state/failed"
    for module in "$@"; do
        echo "Checking $module"
        "$python" -B -m unittest "$module" || echo "$module" >> "$state/failed"
    done
    exit 0
fi

root=$(/usr/bin/git rev-parse --show-toplevel) || exit 0
cd "$root"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
/usr/bin/git diff --name-only -z HEAD > "$tmp/files" || { echo 'Missing HEAD, gate skipped'; exit 0; }
if upstream=$(/usr/bin/git rev-parse --verify '@{upstream}' 2>/dev/null); then
    base=$(/usr/bin/git merge-base HEAD "$upstream") || { echo 'Missing base, gate skipped'; exit 0; }
    /usr/bin/git diff --name-only -z "$base" HEAD >> "$tmp/files"
fi
/usr/bin/git diff --cached --name-only -z >> "$tmp/files"
/usr/bin/git ls-files --others --exclude-standard -z >> "$tmp/files"
while IFS= read -r path; do
    printf '%s\0' "$path"
done <<< "${CLAUDE_STOP_CHECK_FILES:-}" >> "$tmp/files"

code=false
modules=()
while IFS= read -r -d '' path; do
    path=${path#"$PWD"/}
    path=${path#./}
    case "$path" in
        ''|*.md|*.rst|docs/*) continue ;;
        tests/test_*.py) testfile=$path ;;
        floati/*.py) testfile=tests/test_${path##*/} ;;
        *) testfile= ;;
    esac
    code=true
    [[ -f $testfile ]] || continue
    module=${testfile%.py}
    module=${module//\//.}
    [[ " ${modules[*]-} " == *" $module "* ]] || modules+=("$module")
done < "$tmp/files"
if ! $code; then
    echo 'No code changes, skipping tests'
    exit 0
fi
if (( ! ${#modules[@]} )); then modules+=(tests.test_command_metavars); fi

queue=$HOME/macq/macq
[[ -x $queue ]] || { echo 'macq missing, gate skipped'; exit 0; }
status=$("$queue" status) || skip
[[ $status != *"hold:"* && $status != *"waiting "* ]] || skip
[[ $status =~ free[[:space:]]+[ABL] ]] || skip
rc=0
timeout -k 3 55 "$queue" run --project floati --class light --minutes 1 --label stop -- \
    taskpolicy -b scripts/check.sh --checks "$tmp" "${modules[@]}" || rc=$?
if [[ -s $tmp/failed ]]; then
    echo "Failed: $(paste -sd ' ' "$tmp/failed")" >&2
    exit 1
fi
[[ -f $tmp/started ]] || skip
if (( rc )); then echo 'Time limit or interrupted check, gate skipped'; fi
