#!/usr/bin/env bash
# deploy.sh — sync DragonEyes to Raspberry Pi via rsync
#
# Usage:
#   ./deploy.sh                          # full deploy (uses PI_HOST env var or prompts)
#   ./deploy.sh pi@192.168.1.42          # full deploy
#   PI_HOST=pi@192.168.1.42 ./deploy.sh

set -euo pipefail  # -e: exit on error  -u: error on unset vars  -o pipefail: catch pipe failures

REMOTE="${1:-${PI_HOST:-}}"

if [[ -z "$REMOTE" ]]; then
    read -rp "Pi user@host (e.g. pi@192.168.1.42): " REMOTE
fi

REMOTE_DIR="/opt/Pi_Eyes"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Patterns used for both rsync excludes and single-file guard. Use trailing / for directories (rsync skips the dir entirely).
DEPLOY_EXCLUDED=(
    ".idea/" ".git/" ".claude/" ".gitignore" ".DS_Store" "*.md"
    "venv*/" ".venv*/" "notes/" "mock/" "deploy.sh"
    "*.pyc" "__pycache__/" "*.egg-info/"
    "LICENSE"
)

RSYNC_EXCLUDES=()
for _pattern in "${DEPLOY_EXCLUDED[@]}"; do
    RSYNC_EXCLUDES+=("--exclude=${_pattern}")
done
unset _pattern

# Fail fast if the Pi is unreachable instead of waiting on the OS TCP timeout
SSH_OPTS=(-o ConnectTimeout=10)
RSYNC_SSH="ssh ${SSH_OPTS[*]}"

# Changed .c files from the last dir_diff run; populated for full deploy compile step
CHANGED_C_FILES=()
# Changed .service files from the last dir_diff run; installed to /etc/systemd/system/
CHANGED_SERVICE_FILES=()

compile_c() {
    local f="$1"
    local binary="${REMOTE_DIR}/${f%.c}"
    echo "→ Compiling ${f} on ${REMOTE}..."
    ssh "${SSH_OPTS[@]}" "${REMOTE}" "sudo gcc -O2 -o '${binary}' '${REMOTE_DIR}/${f}' -lpthread -lm -lX11 -lXext"
    echo "✓ Compiled → ${binary}"
}

install_service() {
    local f="$1"
    local filename
    filename="$(basename "$f")"
    echo "→ Installing ${filename} to /etc/systemd/system/..."
    ssh "${SSH_OPTS[@]}" "${REMOTE}" "sudo cp '${REMOTE_DIR}/${f}' '/etc/systemd/system/${filename}'"
    echo "✓ Installed /etc/systemd/system/${filename}"
}

confirm() {
    printf "Type anything + Enter to deploy, or just Enter to cancel: "
    read -r answer
    [[ -n "$answer" ]]
}

dir_diff() {
    CHANGED_C_FILES=()
    CHANGED_SERVICE_FILES=()

    # ── Step 1: rsync dry-run for all non-service files ───────────────────────
    printf '  [1/3] rsync dry-run...'
    local rsync_output rsync_changed rsync_status=0
    rsync_output=$(rsync -n --checksum --itemize-changes -azO -e "${RSYNC_SSH}" "${RSYNC_EXCLUDES[@]}" "${SCRIPT_DIR}/" \
        "${REMOTE}:${REMOTE_DIR}/") || rsync_status=$?
    # Exit explicitly: set -e is ignored here because dir_diff runs as an `if` condition
    if [[ "$rsync_status" -ne 0 ]]; then
        echo ""
        echo "✗ rsync dry-run failed (exit ${rsync_status}) — could not compare with ${REMOTE}" >&2
        exit 1
    fi
    rsync_changed=$(printf '%s\n' "$rsync_output" | grep '^[<>]' | awk '{print $2}' || true)

    local files=()
    while IFS= read -r f; do
        [[ -z "$f" || "$f" == *.service ]] && continue
        files+=("$f")
        [[ "$f" == *.c ]] && CHANGED_C_FILES+=("$f")
    done <<< "$rsync_changed"
    echo " ${#files[@]} changed"

    # ── Step 2: check service files against /etc/systemd/system/ (authoritative) ─
    # One SSH call fetches all system hashes at once.
    local local_svcs=()
    local svc_hash_script=""
    while IFS= read -r svc; do
        [[ -z "$svc" ]] && continue
        local_svcs+=("$svc")
        local svcname
        svcname="$(basename "$svc")"
        svc_hash_script+="f='/etc/systemd/system/${svcname}'; "
        svc_hash_script+="[ -f \"\$f\" ] && sha256sum \"\$f\" | awk '{print \$1}' || echo ''; "
    done < <(find "${SCRIPT_DIR}" -name "*.service" -not -path "*/.git/*" \
        | sed "s|${SCRIPT_DIR}/||" | sort)

    local sys_hashes=()
    if [[ -n "$svc_hash_script" ]]; then
        echo "  [2/3] Checking ${#local_svcs[@]} service files against /etc/systemd/system..."
        while IFS= read -r h; do
            sys_hashes+=("$h")
        done < <(ssh "${SSH_OPTS[@]}" "${REMOTE}" "${svc_hash_script}" || true)
    fi

    for i in "${!local_svcs[@]}"; do
        local svc="${local_svcs[$i]}"
        local local_hash
        local_hash=$(shasum -a 256 "${SCRIPT_DIR}/${svc}" | awk '{print $1}')
        local sys_hash="${sys_hashes[$i]:-}"
        if [[ "$local_hash" != "$sys_hash" ]]; then
            CHANGED_SERVICE_FILES+=("$svc")
            files+=("$svc")
        fi
    done

    if [[ ${#files[@]} -eq 0 ]]; then
        echo "✓ Nothing to deploy — all files are up to date"
        return 1
    fi

    # ── Step 3: fetch remote hash+date for diff table ─────────────────────────
    # Service files are compared against /etc/systemd/system/; others against REMOTE_DIR.
    local remote_script=""
    for f in "${files[@]}"; do
        if [[ "$f" == *.service ]]; then
            local svcname
            svcname="$(basename "$f")"
            remote_script+="f='/etc/systemd/system/${svcname}'; "
        else
            remote_script+="f='${REMOTE_DIR}/${f}'; "
        fi
        remote_script+="if [ -f \"\$f\" ]; then "
        remote_script+="  h=\$(sha256sum \"\$f\" | awk '{print \$1}' | cut -c1-12); "
        remote_script+="  d=\$(stat -c '%y' \"\$f\" | cut -d. -f1 | cut -c1-16); "
        remote_script+="  printf '%s|%s|%s\n' '${f}' \"\$h\" \"\$d\"; "
        remote_script+="else printf '%s|(new)|(new)\n' '${f}'; fi; "
    done

    printf '  [3/3] Fetching remote hashes for %d files...' "${#files[@]}"
    local remote_lines=()
    while IFS= read -r line; do
        [[ -n "$line" ]] && remote_lines+=("$line")
    done < <(ssh "${SSH_OPTS[@]}" "${REMOTE}" "${remote_script}" || true)

    local rows=()
    rows+=("file"$'\t'"local sha256"$'\t'"remote sha256"$'\t'"local date"$'\t'"remote date")

    local i
    for i in "${!files[@]}"; do
        local f="${files[$i]}"
        local lhash ldate rhash rdate
        printf '\r\033[K  [3/3] Hashing %d/%d: %s' "$((i + 1))" "${#files[@]}" "$f"
        lhash=$(shasum -a 256 "${SCRIPT_DIR}/${f}" | awk '{print $1}' | cut -c1-12)
        ldate=$(stat -f "%Sm" -t "%Y-%m-%d %H:%M" "${SCRIPT_DIR}/${f}")

        local rline="${remote_lines[$i]:-}"
        IFS='|' read -r _ rhash rdate <<< "${rline:-||}"
        rhash="${rhash:-(?)}"
        rdate="${rdate:-(?)}"

        rows+=("${f}"$'\t'"${lhash}"$'\t'"${rhash}"$'\t'"${ldate}"$'\t'"${rdate}")
    done
    printf '\r\033[K  [3/3] Hashed %d files\n' "${#files[@]}"

    echo ""
    printf '%s\n' "${rows[@]}" | column -t -s $'\t'
    echo ""
    return 0
}

# --- main ---
echo "→ Comparing with ${REMOTE}:${REMOTE_DIR} ..."
if dir_diff; then
    confirm || { echo "Cancelled."; exit 0; }

    echo "→ Deploying to ${REMOTE}:${REMOTE_DIR} ..."
    rsync -avzO --no-perms --progress -e "${RSYNC_SSH}" "${RSYNC_EXCLUDES[@]}" "${SCRIPT_DIR}/" "${REMOTE}:${REMOTE_DIR}/"
    echo "✓ Done — ${REMOTE}:${REMOTE_DIR}"

    if [[ ${#CHANGED_C_FILES[@]} -gt 0 ]]; then
        for _c in "${CHANGED_C_FILES[@]}"; do
            compile_c "${_c}"
        done
        unset _c
    fi

    if [[ ${#CHANGED_SERVICE_FILES[@]} -gt 0 ]]; then
        for _s in "${CHANGED_SERVICE_FILES[@]}"; do
            install_service "${_s}"
        done
        unset _s
        echo "→ Running daemon-reload..."
        ssh "${SSH_OPTS[@]}" "${REMOTE}" "sudo systemctl daemon-reload"
        echo "✓ daemon-reload complete"
    fi
fi
