#!/usr/bin/env bash
# Install the StageOS Fusion Fuses, Macros, generators and build launcher.
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: install_resolve_plugin.sh [OPTIONS]

Install StageOS into a DaVinci Resolve Fusion directory.

Options:
  --dry-run              Check paths and conflicts without writing anything.
  --base-path DIR        Fusion directory to install into.
                         Default: $HOME/.local/share/DaVinciResolve/Fusion
  --copy                 Copy files instead of creating symlinks.
  --help                 Show this help and exit.

The default mode links every installed file to this checkout.  Copy mode
creates a self-contained runtime under Fusion/StageOS/runtime and needs no
access to the original checkout afterwards.  External Python dependencies
(mcp, jsonschema, Pygments) must be available on Resolve's embedded Python
sys.path; the installer never installs packages or restarts Resolve.
EOF
}

fail() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"

BASE_PATH="${HOME}/.local/share/DaVinciResolve/Fusion"
MODE="link"
DRY_RUN=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dry-run)
            DRY_RUN=1
            ;;
        --copy)
            MODE="copy"
            ;;
        --base-path)
            shift
            [ "$#" -gt 0 ] || fail "--base-path requires a directory"
            BASE_PATH="$1"
            ;;
        --base-path=*)
            BASE_PATH="${1#*=}"
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            printf 'error: unknown argument: %s\n\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
    shift
done

[ -n "$BASE_PATH" ] || fail "--base-path must not be empty"
case "$BASE_PATH" in
    /*) ;;
    *) BASE_PATH="${PWD}/${BASE_PATH}" ;;
esac
while [ "${BASE_PATH%/}" != "$BASE_PATH" ] && [ "$BASE_PATH" != "/" ]; do
    BASE_PATH="${BASE_PATH%/}"
done

[ -d "$REPO_ROOT/core" ] || fail "repository root not found at $REPO_ROOT"
[ -f "$REPO_ROOT/schema/scene.schema.json" ] || fail "missing schema/scene.schema.json"
[ -d "$REPO_ROOT/resolve_plugin/fuses" ] || fail "missing resolve_plugin/fuses"
[ -d "$REPO_ROOT/resolve_plugin/macros" ] || fail "missing resolve_plugin/macros"
[ -d "$REPO_ROOT/resolve_plugin/generators" ] || fail "missing resolve_plugin/generators"
[ -f "$REPO_ROOT/resolve_plugin/scripts/stageos_launcher.py" ] || fail "missing stageos_launcher.py"

MANIFEST="${BASE_PATH}/StageOS/.stageos-install-manifest"
MANIFEST_PATHS=$'\n'
MANIFEST_MODE=""
MANIFEST_EXISTS=0

PLAN_DESTS=()
PLAN_SOURCES=()
PLAN_KINDS=()

add_plan() {
    PLAN_DESTS+=("$1")
    PLAN_SOURCES+=("$2")
    PLAN_KINDS+=("$3")
}

build_plan() {
    local source relative
    if [ "$MODE" = "link" ]; then
        add_plan "${BASE_PATH}/StageOS/runtime" "$REPO_ROOT" "link-dir"
        for source in "$REPO_ROOT"/resolve_plugin/fuses/*.fuse; do
            [ -f "$source" ] || continue
            add_plan "${BASE_PATH}/Fuses/StageOS/$(basename "$source")" "$source" "link-file"
        done
        for source in "$REPO_ROOT"/resolve_plugin/macros/*.setting; do
            [ -f "$source" ] || continue
            add_plan "${BASE_PATH}/Macros/StageOS/$(basename "$source")" "$source" "link-file"
        done
        for source in "$REPO_ROOT"/resolve_plugin/generators/*.setting; do
            [ -f "$source" ] || continue
            add_plan "${BASE_PATH}/Templates/Edit/Generators/StageOS/$(basename "$source")" "$source" "link-file"
        done
        add_plan "${BASE_PATH}/Scripts/Utility/StageOS - Build Scene.py" \
            "$REPO_ROOT/resolve_plugin/scripts/stageos_launcher.py" "link-file"
        add_plan "${BASE_PATH}/Scripts/Comp/StageOS - Build Scene.py" \
            "$REPO_ROOT/resolve_plugin/scripts/stageos_launcher.py" "link-file"
    else
        add_plan "${BASE_PATH}/StageOS/runtime" "$REPO_ROOT" "copy-runtime"
        add_plan "${BASE_PATH}/StageOS/runtime/assets/sfx" "$REPO_ROOT" "copy-dir"

        for source in "$REPO_ROOT"/core/*.py; do
            [ -f "$source" ] || continue
            add_plan "${BASE_PATH}/StageOS/runtime/core/$(basename "$source")" \
                "$source" "copy-file"
        done
        for relative in schema/__init__.py schema/scene.schema.json \
            resolve_plugin/__init__.py resolve_plugin/serializer.py \
            resolve_plugin/scripts/__init__.py \
            resolve_plugin/scripts/stageos_builder.py \
            resolve_plugin/scripts/stageos_launcher.py; do
            source="${REPO_ROOT}/${relative}"
            [ -f "$source" ] || fail "missing ${relative}"
            add_plan "${BASE_PATH}/StageOS/runtime/${relative}" "$source" "copy-file"
        done

        for source in "$REPO_ROOT"/resolve_plugin/fuses/*.fuse; do
            [ -f "$source" ] || continue
            add_plan "${BASE_PATH}/Fuses/StageOS/$(basename "$source")" "$source" "copy-file"
        done
        for source in "$REPO_ROOT"/resolve_plugin/macros/*.setting; do
            [ -f "$source" ] || continue
            add_plan "${BASE_PATH}/Macros/StageOS/$(basename "$source")" "$source" "copy-file"
        done
        for source in "$REPO_ROOT"/resolve_plugin/generators/*.setting; do
            [ -f "$source" ] || continue
            add_plan "${BASE_PATH}/Templates/Edit/Generators/StageOS/$(basename "$source")" \
                "$source" "copy-file"
        done
        add_plan "${BASE_PATH}/Scripts/Utility/StageOS - Build Scene.py" \
            "$REPO_ROOT/resolve_plugin/scripts/stageos_launcher.py" "copy-file"
        add_plan "${BASE_PATH}/Scripts/Comp/StageOS - Build Scene.py" \
            "$REPO_ROOT/resolve_plugin/scripts/stageos_launcher.py" "copy-file"
    fi
}

is_owned() {
    case "$MANIFEST_PATHS" in
        *$'\n'"$1"$'\n'*) return 0 ;;
        *) return 1 ;;
    esac
}

read_manifest() {
    local header="" mode_line="" path source
    [ -e "$MANIFEST" ] || return 0
    [ -f "$MANIFEST" ] || fail "install manifest is not a regular file: $MANIFEST"
    {
        IFS= read -r header || true
        IFS= read -r mode_line || true
    } < "$MANIFEST"
    [ "$header" = "# StageOS installer manifest v1" ] || \
        fail "unrecognized install manifest: $MANIFEST"
    case "$mode_line" in
        mode=*) MANIFEST_MODE="${mode_line#mode=}" ;;
        *) fail "install manifest is missing its mode line: $MANIFEST" ;;
    esac
    MANIFEST_EXISTS=1
    while IFS=$'\t' read -r path source; do
        case "$path" in
            ""|"#"*|mode=*) continue ;;
        esac
        MANIFEST_PATHS="${MANIFEST_PATHS}${path}"$'\n'
    done < "$MANIFEST"
}

parent_is_blocked() {
    local destination="$1" parent
    parent="$(dirname -- "$destination")"
    while [ "$parent" != "/" ] && [ "$parent" != "." ]; do
        if [ -e "$parent" ] && [ ! -d "$parent" ]; then
            printf '%s' "$parent"
            return 0
        fi
        parent="$(dirname -- "$parent")"
    done
    return 1
}

DESCRIBE() {
    case "$1" in
        link-dir) printf 'link   %s -> %s' "$2" "$3" ;;
        link-file) printf 'link   %s -> %s' "$2" "$3" ;;
        copy-runtime) printf 'mkdir  %s (private runtime)' "$2" ;;
        copy-dir) printf 'mkdir  %s' "$2" ;;
        copy-file) printf 'copy   %s -> %s' "$2" "$3" ;;
    esac
}

preflight() {
    local i destination source kind blocked conflicts=0
    for i in "${!PLAN_DESTS[@]}"; do
        destination="${PLAN_DESTS[$i]}"
        source="${PLAN_SOURCES[$i]}"
        kind="${PLAN_KINDS[$i]}"

        [ -e "$source" ] || fail "install source does not exist: $source"
        blocked="$(parent_is_blocked "$destination" || true)"
        if [ -n "$blocked" ]; then
            printf 'conflict: %s is not a directory (needed for %s)\n' \
                "$blocked" "$destination" >&2
            conflicts=$((conflicts + 1))
            continue
        fi

        case "$kind" in
            link-dir|link-file)
                if is_owned "$destination"; then
                    :
                elif [ -L "$destination" ]; then
                    if [ "$(readlink -- "$destination")" != "$source" ]; then
                        printf 'conflict: %s is a symlink to %s, not %s (unrelated destination)\n' \
                            "$destination" "$(readlink -- "$destination")" "$source" >&2
                        conflicts=$((conflicts + 1))
                    fi
                elif [ -e "$destination" ]; then
                    printf 'conflict: %s already exists and is not managed by StageOS (manifest entry missing)\n' \
                        "$destination" >&2
                    conflicts=$((conflicts + 1))
                fi
                ;;
            copy-runtime)
                if is_owned "$destination"; then
                    :
                elif [ -L "$destination" ] || { [ -e "$destination" ] && [ ! -d "$destination" ]; }; then
                    printf 'conflict: %s exists and is not an installer-managed runtime directory\n' \
                        "$destination" >&2
                    conflicts=$((conflicts + 1))
                elif [ -d "$destination" ]; then
                    if [ -n "$(ls -A -- "$destination" 2>/dev/null || true)" ]; then
                        printf 'conflict: runtime directory %s is not empty and is not managed by StageOS\n' \
                            "$destination" >&2
                        conflicts=$((conflicts + 1))
                    fi
                fi
                ;;
            copy-dir)
                if [ -e "$destination" ] && [ ! -d "$destination" ]; then
                    printf 'conflict: %s exists and is not a directory\n' "$destination" >&2
                    conflicts=$((conflicts + 1))
                fi
                ;;
            copy-file)
                if is_owned "$destination"; then
                    :
                elif [ -e "$destination" ] || [ -L "$destination" ]; then
                    if ! { [ -f "$destination" ] && cmp -s -- "$source" "$destination"; }; then
                        printf 'conflict: %s already exists with different content and is not managed by StageOS (manifest entry missing)\n' \
                            "$destination" >&2
                        conflicts=$((conflicts + 1))
                    fi
                fi
                ;;
            *)
                fail "internal error: unknown install kind $kind"
                ;;
        esac
    done
    if [ "$conflicts" -ne 0 ]; then
        fail "$conflicts destination conflict(s); nothing was changed"
    fi
}

show_plan() {
    local i
    for i in "${!PLAN_DESTS[@]}"; do
        DESCRIBE "${PLAN_KINDS[$i]}" "${PLAN_DESTS[$i]}" "${PLAN_SOURCES[$i]}"
        printf '\n'
    done
    printf 'manifest %s\n' "$MANIFEST"
}

install_plan() {
    local i destination source kind parent
    for i in "${!PLAN_DESTS[@]}"; do
        destination="${PLAN_DESTS[$i]}"
        source="${PLAN_SOURCES[$i]}"
        kind="${PLAN_KINDS[$i]}"
        parent="$(dirname -- "$destination")"
        mkdir -p -- "$parent"

        case "$kind" in
            link-dir|link-file)
                rm -f -- "$destination"
                ln -s -- "$source" "$destination"
                ;;
            copy-runtime|copy-dir)
                mkdir -p -- "$destination"
                ;;
            copy-file)
                rm -f -- "$destination"
                cp -- "$source" "$destination"
                ;;
        esac
    done
}

write_manifest() {
    local i temporary
    mkdir -p -- "${BASE_PATH}/StageOS"
    temporary="${MANIFEST}.tmp.$$"
    {
        printf '# StageOS installer manifest v1\n'
        printf 'mode=%s\n' "$MODE"
        for i in "${!PLAN_DESTS[@]}"; do
            printf '%s\t%s\n' "${PLAN_DESTS[$i]}" "${PLAN_SOURCES[$i]}"
        done
    } > "$temporary"
    mv -f -- "$temporary" "$MANIFEST"
}

read_manifest
if [ "$MANIFEST_EXISTS" -eq 1 ] && [ "$MANIFEST_MODE" != "$MODE" ]; then
    fail "this StageOS installation uses mode '$MANIFEST_MODE' but '$MODE' was requested; remove $MANIFEST and its listed files, or rerun with --copy/without --copy to match"
fi

build_plan
preflight

if [ "$DRY_RUN" -eq 1 ]; then
    printf 'StageOS install plan (%s mode, base %s):\n' "$MODE" "$BASE_PATH"
    show_plan
    printf 'dry run complete: no files written\n'
    exit 0
fi

install_plan
write_manifest
printf 'Installed StageOS into %s (%s mode)\n' "$BASE_PATH" "$MODE"
