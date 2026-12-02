#!/bin/sh
# Optional Graphify CLI adapter for Local Agent's existing bounded host tasks.
# No daemon, MCP server, background watcher, hook, or implicit repository selection.
set -eu

usage() {
    echo 'usage: graphify_agent.sh version | status|index|split|query|query-prod|impact|explain|path ABS_REPO [ARG [ARG]]' >&2
    exit 2
}

fail() {
    printf 'graphify-agent: %s\n' "$1" >&2
    exit 2
}

[ "$#" -ge 1 ] || usage
action=$1
shift

tool=$(printenv GRAPHIFY_CLI 2>/dev/null || true)
[ -n "$tool" ] || tool="$HOME/.local/bin/graphify"
if [ ! -x "$tool" ]; then
    tool=$(command -v graphify || true)
fi
[ -n "$tool" ] && [ -x "$tool" ] || fail 'Graphify CLI unavailable; install graphifyy first'

export GRAPHIFY_BACKEND=none
export GRAPHIFY_QUERY_LOG_DISABLE=1

if [ "$action" = version ]; then
    [ "$#" -eq 0 ] || usage
    exec "$tool" --version
fi

case "$action" in
    status|index|split|query|query-prod|impact|explain|path) ;;
    *) usage ;;
esac

[ "$#" -ge 1 ] || usage
case "$1" in /*) ;; *) fail 'repository path must be absolute' ;; esac
[ -d "$1" ] || fail 'repository directory does not exist'
repo=$(cd -P "$1" && pwd -P) || fail 'cannot resolve repository'
shift

cache_base=$(printenv GRAPHIFY_CACHE_ROOT 2>/dev/null || true)
if [ -z "$cache_base" ]; then
    if [ "$(uname -s)" = Darwin ]; then
        cache_base="$HOME/Library/Application Support/local-agent/graphify"
    else
        cache_base="$HOME/.cache/local-agent/graphify"
    fi
fi
case "$cache_base" in /*) ;; *) fail 'cache root must be absolute' ;; esac
# Resolve symlinked ancestors such as macOS /var -> /private/var.
cache_base=$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve(strict=False))' "$cache_base") || fail 'cannot resolve cache root'
case "$cache_base" in "$repo"|"$repo"/*) fail 'cache root cannot be inside the repository' ;; esac

if command -v shasum >/dev/null 2>&1; then
    key=$(printf '%s' "$repo" | shasum -a 256 | cut -c 1-24)
elif command -v sha256sum >/dev/null 2>&1; then
    key=$(printf '%s' "$repo" | sha256sum | cut -c 1-24)
else
    fail 'SHA-256 tool is missing'
fi
cache="$cache_base/$key"
graph="$cache/graphify-out/graph.json"
report="$cache/graphify-out/GRAPH_REPORT.md"


production_graph="$cache/graphify-out/production-graph.json"
build_commit_file="$cache/graphify-out/.la-graphify-built-commit"

freshness() {
    if [ ! -s "$graph" ]; then printf 'MISSING'; return; fi
    if [ ! -s "$build_commit_file" ]; then printf 'UNKNOWN'; return; fi
    head=$(git -C "$repo" rev-parse --verify HEAD 2>/dev/null || true)
    indexed=$(cat "$build_commit_file")
    if [ -z "$head" ] || [ -z "$indexed" ]; then
        printf 'UNKNOWN'
    else
        case "$head" in
            "$indexed"*)
                if [ -n "$(git -C "$repo" status --porcelain 2>/dev/null || true)" ]; then
                    printf 'DIRTY_UNVERIFIED'
                else
                    printf 'FRESH'
                fi ;;
            *) printf 'STALE' ;;
        esac
    fi
}

split_graph() {
    [ -s "$graph" ] || fail 'index missing; run index first'
        python3 - "$graph" "$production_graph" "$build_commit_file" <<'PY_GRAPHIFY_PRODUCTION'
import json
import os
import re
import sys
from pathlib import Path

source, target, commit_file = map(Path, sys.argv[1:])
data = json.loads(source.read_text(encoding="utf-8"))
nodes = data.get("nodes", [])
edges = data.get("links", [])

def is_test(node):
    path = str(node.get("source_file") or "").replace("\\", "/").lower()
    parts = path.split("/")
    ident = str(node.get("id", "")).lower()
    filename = parts[-1]
    return (
        ".test." in filename or ".spec." in filename
        or filename.startswith("test_") or filename.endswith(("_test.cpp", "_test.h", "test.kt"))
        or path.startswith(("test/", "tests/", "host_ops_tests/"))
        or any(x in ("__tests__", "androidtest") for x in parts)
        or any(parts[i:i + 2] in (["src", "test"], ["src", "tests"])
               for i in range(len(parts) - 1))
        or ident.startswith(("test_", "tests_", "interface_tests_", "host_ops_tests_"))
    )

kept = [n for n in nodes if not is_test(n)]
identifiers = {n.get("id") for n in kept}
links = [e for e in edges if e.get("source") in identifiers
         and e.get("target") in identifiers]
data["nodes"] = kept
data["links"] = links
data["hyperedges"] = []
tmp = target.with_suffix(target.suffix + ".tmp")
try:
    with tmp.open("w", encoding="utf-8") as output:
        json.dump(data, output, separators=(",", ":"), ensure_ascii=False)
    os.replace(tmp, target)
finally:
    tmp.unlink(missing_ok=True)
built = str(data.get("built_at_commit", "")).lower()
if re.fullmatch(r"[a-f0-9]{7,40}", built):
    commit_file.write_text(built + "\n", encoding="ascii")
else:
    commit_file.unlink(missing_ok=True)
print("PRODUCTION_NODES", len(kept), "EXCLUDED_TEST_NODES", len(nodes) - len(kept))
print("PRODUCTION_EDGES", len(links), "EXCLUDED_TEST_EDGES", len(edges) - len(links))
PY_GRAPHIFY_PRODUCTION
    [ -s "$production_graph" ] || fail 'production graph was not generated'
}

case "$action" in
    status)
        [ "$#" -eq 0 ] || usage
        printf 'REPO=%s\nGRAPH=%s\n' "$repo" "$graph"
        if [ -s "$graph" ]; then
            printf 'INDEXED=true\n'
        else
            printf 'INDEXED=false\n'
        fi
        printf 'FRESHNESS=%s\n' "$(freshness)"
        if [ -s "$production_graph" ]; then
            printf 'PRODUCTION_GRAPH=true\n'
        else
            printf 'PRODUCTION_GRAPH=false\n'
        fi
        ;;
    split)
        [ "$#" -eq 0 ] || usage
        umask 077
        split_graph
        printf 'GRAPHIFY_AGENT_SPLIT=PASS\nFRESHNESS=%s\n' "$(freshness)"
        ;;
    index)
        [ "$#" -eq 0 ] || usage
        umask 077
        mkdir -p "$cache"
        "$tool" extract "$repo" --out "$cache" --code-only
        "$tool" cluster-only "$cache" --no-viz --no-label
        [ -s "$graph" ] || fail 'Graphify did not create graph.json'
        [ -s "$report" ] || fail 'Graphify did not create GRAPH_REPORT.md'
        # Separate test and stub symbols without removing them from the original.
        split_graph
        printf 'GRAPHIFY_AGENT_INDEX=PASS\nGRAPH=%s\nREPORT=%s\n' "$graph" "$report"
        printf 'FRESHNESS=%s\n' "$(freshness)"
        ;;
    query|query-prod)
        [ "$#" -eq 1 ] || usage
        if [ "$action" = query-prod ]; then
            selected="$production_graph"
        else
            selected="$graph"
        fi
        [ -s "$selected" ] || fail 'index missing; run index first'
        exec "$tool" query "$1" --graph "$selected" --budget 650
        ;;
    impact)
        [ "$#" -eq 1 ] || usage
        [ -s "$production_graph" ] || fail 'production index missing; run index first'
        [ "$(freshness)" = FRESH ] || fail 'index is not fresh; explicitly run index first'
        rel=$(python3 - "$repo" "$1" <<'PY_GRAPHIFY_IMPACT'
from pathlib import Path
import sys
root = Path(sys.argv[1]).resolve()
candidate = (root / sys.argv[2]).resolve()
if not candidate.is_file() or not candidate.is_relative_to(root):
    raise SystemExit("impact target must be an existing file inside the repository")
print(candidate.relative_to(root).as_posix())
PY_GRAPHIFY_IMPACT
        ) || fail 'invalid impact path'
        printf 'IMPACT_SOURCE=%s\n' "$rel"
        "$tool" query "graph neighborhood" --seed "$rel" --graph "$production_graph" --depth 2 --budget 900
        printf 'REGRESSION_HINTS=verify relationships and select focused tests; inferred edges are not proof\n'
        ;;
    explain)
        [ "$#" -eq 1 ] || usage
        [ -s "$graph" ] || fail 'index missing; run index first'
        exec "$tool" explain "$1" --graph "$graph"
        ;;
    path)
        [ "$#" -eq 2 ] || usage
        [ -s "$graph" ] || fail 'index missing; run index first'
        exec "$tool" path "$1" "$2" --graph "$graph"
        ;;
esac
