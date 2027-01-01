#!/bin/sh
# gh-widgets — install the renderers and their shared modules.
#
# The five renderers share ghwidgets_common.py and assert its COMMON_VERSION
# at startup, so they must be deployed together. Copying one without the other
# leaves a working-looking install that refuses to run (by design). render-
# impact.py also loads impact_loc.py beside itself. The EXIT trap rolls back
# an interrupted or failed commit: when the trap can run, the result is the
# complete prior set or the complete verified new set, never a mixed set.
# Each same-filesystem mv is atomic, but the file set is not one atomic
# operation: SIGKILL or power loss cannot run a shell trap and can still leave
# a mixed set during commit. Re-running this installer repairs that state.
#
#   ./install.sh                    # -> /usr/local/bin
#   ./install.sh /opt/gh-widgets    # -> anywhere else
#
# Note the rename: render.py installs as render-gh-widgets.py, which is the
# name the systemd units use. The scripts locate the shared module relative to
# their own file, so the rename is safe.
set -eu

# --units additionally installs the systemd units from units/ and reloads
# systemd. It is opt-in because installing the renderers is useful on any box,
# while the units carry this deployment's paths and schedule and need root.
WITH_UNITS=0
while [ $# -gt 0 ]; do
    case "$1" in
        --units) WITH_UNITS=1; shift ;;
        --)      shift; break ;;
        -*)      echo "install.sh: unknown option $1" >&2; exit 2 ;;
        *)       break ;;
    esac
done

DEST="${1:-/usr/local/bin}"
SRC="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
UNIT_DIR=/etc/systemd/system
UNITS="gh-widgets.service gh-widgets.timer gh-widgets-resync.service gh-widgets-resync.timer"

# The commit lists contain target paths, one per line; newlines in DEST are
# unsupported. Keep backups until every requested verification has passed.
committed=""
staged=""
rollback_needed=0
unit_commit_started=0
timer_enable_attempted=0
timer_state_snapshot=""
finalizing=0

cleanup_install() {
    saved_status=$?
    trap - EXIT INT TERM || :

    if [ "$rollback_needed" -eq 1 ] && [ "$finalizing" -eq 0 ]; then
        while IFS= read -r target || [ -n "$target" ]; do
            [ -n "$target" ] || continue
            target_dir=${target%/*}
            target_name=${target##*/}
            backup="$target_dir/.$target_name.old"
            new_file="$target_dir/.$target_name.new"
            if [ -e "$backup" ]; then
                if mv -- "$backup" "$target"; then :; fi
            elif [ ! -e "$new_file" ]; then
                rm -f -- "$target" || :
            fi
        done <<EOF
$committed
EOF

        # Reload restored units and undo only timer enables introduced by this
        # install. Every command is best-effort so set -e cannot stop rollback.
        if [ "$unit_commit_started" -eq 1 ]; then
            systemctl daemon-reload >/dev/null 2>&1 || :
            if [ "$timer_enable_attempted" -eq 1 ] &&
                    [ -n "$timer_state_snapshot" ]; then
                for timer_snapshot in $timer_state_snapshot; do
                    case "$timer_snapshot" in
                        *:disabled|*:not-found)
                            timer=${timer_snapshot%:*}
                            systemctl disable --now "$timer" >/dev/null 2>&1 || :
                            ;;
                    esac
                done
            fi
        fi
    elif [ "$finalizing" -eq 1 ]; then
        # Verification has committed the new set. If interrupted while old
        # backups are being discarded, keep the complete new set in place.
        while IFS= read -r target || [ -n "$target" ]; do
            [ -n "$target" ] || continue
            target_dir=${target%/*}
            target_name=${target##*/}
            rm -f -- "$target_dir/.$target_name.old" || :
        done <<EOF
$committed
EOF
    fi

    while IFS= read -r staged_file || [ -n "$staged_file" ]; do
        [ -n "$staged_file" ] || continue
        rm -f -- "$staged_file" || :
    done <<EOF
$staged
EOF
    exit "$saved_status"
}

finish_install() {
    # Mark the verified set committed before deleting backups. An interrupt
    # during backup cleanup must keep the complete new set, not try to roll
    # back from an already-partly-deleted previous set.
    finalizing=1
    while IFS= read -r target || [ -n "$target" ]; do
        [ -n "$target" ] || continue
        target_dir=${target%/*}
        target_name=${target##*/}
        rm -f -- "$target_dir/.$target_name.old" || :
    done <<EOF
$committed
EOF
    rollback_needed=0
    committed=""
    finalizing=0
}

trap cleanup_install EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# source -> installed name
set -- \
    "scripts/run-gh-widgets.sh:run-gh-widgets.sh" \
    "src/render.py:render-gh-widgets.py" \
    "src/render-impact.py:render-impact.py" \
    "src/impact_loc.py:impact_loc.py" \
    "src/render-responsiveness.py:render-responsiveness.py" \
    "src/render-stars.py:render-stars.py" \
    "src/render-popularity.py:render-popularity.py" \
    "src/ghwidgets_common.py:ghwidgets_common.py" \
    "src/ghwidgets_cache.py:ghwidgets_cache.py" \
    "src/ghwidgets_journal.py:ghwidgets_journal.py" \
    "src/ghwidgets_cards.py:ghwidgets_cards.py" \
    "src/ghwidgets_share.py:ghwidgets_share.py" \
    "src/impact_clone.py:impact_clone.py" \
    "src/impact_pins.py:impact_pins.py" \
    "ghwidgets_data.py:ghwidgets_data.py"

# Verify every source exists BEFORE touching the destination, so a missing
# file aborts the whole install rather than half-applying it.
for pair in "$@"; do
    src="${pair%%:*}"
    if [ ! -f "$SRC/$src" ]; then
        echo "install.sh: missing $SRC/$src — refusing a partial install" >&2
        exit 1
    fi
done

if [ ! -d "$DEST" ]; then
    echo "install.sh: $DEST is not a directory" >&2
    exit 1
fi

# Stage under temporary names in the destination filesystem, then mv into
# place: mv within one filesystem is atomic, so no renderer ever observes a
# half-written file.
for pair in "$@"; do
    src="${pair%%:*}"
    dst="${pair#*:}"
    staged_file="$DEST/.$dst.new"
    if [ -n "$staged" ]; then staged="$staged
$staged_file"; else staged="$staged_file"; fi
    cp -- "$SRC/$src" "$staged_file"
    chmod 0755 "$staged_file"
done

rollback_needed=1
for pair in "$@"; do
    dst="${pair#*:}"
    target="$DEST/$dst"
    if [ -n "$committed" ]; then committed="$committed
$target"; else committed="$target"; fi
    if [ -e "$target" ]; then
        mv -- "$target" "$DEST/.$dst.old"
    fi
    mv -- "$DEST/.$dst.new" "$target"
    echo "installed $target"
done

staged=""

# Prove the install is coherent rather than assuming it: every entry point
# loads the shared module and checks its version on startup, so --help
# exercises exactly the failure this script exists to prevent.
for dst in render-gh-widgets.py render-impact.py render-responsiveness.py render-stars.py render-popularity.py; do
    if ! PYTHONDONTWRITEBYTECODE=1 "$DEST/$dst" --help >/dev/null 2>&1; then
        echo "install.sh: $DEST/$dst failed to start after install" >&2
        exit 1
    fi
done
if ! PYTHONDONTWRITEBYTECODE=1 \
        PYTHONPATH="$DEST${PYTHONPATH:+:$PYTHONPATH}" \
        python3 -c 'import ghwidgets_data, ghwidgets_cache, ghwidgets_journal, ghwidgets_cards, ghwidgets_share, impact_clone, impact_pins' \
        >/dev/null 2>&1; then
    echo "install.sh: a shared module failed to import after install" >&2
    exit 1
fi
echo "verified: all renderers start and all shipped modules import"

# In bare mode this is the complete transaction. --units keeps these backups
# until the unit files also pass systemd's load check.
if [ "$WITH_UNITS" -eq 0 ]; then
    finish_install
fi

# Probe the optional git-fame build here and on each unit's interpreter.
fame_scope="git-fame is needed only for GH_WIDGETS_BLAME_METHOD=fame or both. The default (targeted) uses Git alone."
if command -v git-fame >/dev/null 2>&1; then
    # git-fame, NOT `git fame`: `git <cmd> --help` is rewritten by git into
    # `man git-<cmd>`, which reports no manual entry and hides the option.
    if ! git-fame --help 2>/dev/null | grep -q -- '--jobs'; then
        echo "install.sh: WARNING - installed git-fame has no --jobs. Its blame pass runs serially." >&2
        echo "                     $fame_scope See CLAUDE.md for the pin." >&2
    fi
else
    echo "install.sh: WARNING - git-fame is not installed. $fame_scope" >&2
fi

[ "$WITH_UNITS" -eq 1 ] || exit 0

# ---- systemd units -------------------------------------------------------
# One hourly unit renders every SVG through the runner; one weekly unit reruns the
# same five renderers, passing --resync only to the two that accept it.
if [ "$(id -u)" -ne 0 ]; then
    echo "install.sh: --units needs root to write $UNIT_DIR" >&2
    exit 1
fi
if ! command -v systemctl >/dev/null 2>&1; then
    echo "install.sh: --units given but systemctl is not available" >&2
    exit 1
fi

# Same discipline as the renderers: verify every source before touching the
# destination, so a missing file aborts rather than half-applying.
for u in $UNITS; do
    if [ ! -f "$SRC/units/$u" ]; then
        echo "install.sh: missing $SRC/units/$u — refusing a partial unit install" >&2
        exit 1
    fi
done

# Capture and validate the textual enablement state before changing any unit
# files. systemctl reports "disabled" with status 1 and "not-found" with
# status 4 when a timer is not installed yet. Enabled timers report "enabled"
# or "enabled-runtime" with status 0. Unknown output or query errors abort the
# units phase while renderer backups are still available.
for timer in gh-widgets.timer gh-widgets-resync.timer; do
    timer_state=""
    if timer_state=$(systemctl is-enabled "$timer" 2>/dev/null); then
        case "$timer_state" in
            enabled|enabled-runtime) ;;
            *)
                echo "install.sh: could not determine whether $timer was enabled" >&2
                exit 1
                ;;
        esac
    else
        timer_status=$?
        case "$timer_status:$timer_state" in
            1:disabled|4:not-found) ;;
            *)
                echo "install.sh: could not determine whether $timer was enabled" >&2
                exit 1
                ;;
        esac
    fi
    if [ -n "$timer_state_snapshot" ]; then
        timer_state_snapshot="$timer_state_snapshot $timer:$timer_state"
    else
        timer_state_snapshot="$timer:$timer_state"
    fi
done

for u in $UNITS; do
    staged_file="$UNIT_DIR/.$u.new"
    if [ -n "$staged" ]; then staged="$staged
$staged_file"; else staged="$staged_file"; fi
    cp -- "$SRC/units/$u" "$staged_file"
    chmod 0644 "$staged_file"
done
unit_commit_started=1
for u in $UNITS; do
    target="$UNIT_DIR/$u"
    if [ -n "$committed" ]; then committed="$committed
$target"; else committed="$target"; fi
    if [ -e "$target" ]; then
        mv -- "$target" "$UNIT_DIR/.$u.old"
    fi
    mv -- "$UNIT_DIR/.$u.new" "$target"
    echo "installed $target"
done
staged=""

systemctl daemon-reload
timer_enable_attempted=1
systemctl enable --now gh-widgets.timer gh-widgets-resync.timer >/dev/null

# Prove the units are loadable rather than assuming it: a unit with a typo
# installs fine and only fails when its timer next fires, which may be an hour
# of silence away.
for u in $UNITS; do
    if ! systemctl cat "$u" >/dev/null 2>&1; then
        echo "install.sh: $u did not load after daemon-reload" >&2
        exit 1
    fi
done
echo "verified: units loaded; timers enabled"

# Each service unit's GH_WIDGETS_PYTHON is the interpreter the runner starts
# every renderer with (python3 when unset), and its scripts directory supplies
# git-fame: prove both against the installed set before keeping it.
for u in gh-widgets.service gh-widgets-resync.service; do
    py=$(sed -n 's/^Environment=GH_WIDGETS_PYTHON=//p' "$UNIT_DIR/$u")
    py=${py:-python3}
    if ! version=$("$py" -c 'import sys; print(sys.version.split()[0])' 2>/dev/null); then
        echo "install.sh: $u selects $py, which does not run" >&2
        exit 1
    fi
    for dst in render-gh-widgets.py render-impact.py render-responsiveness.py render-stars.py render-popularity.py; do
        if ! PYTHONDONTWRITEBYTECODE=1 "$py" "$DEST/$dst" --help >/dev/null 2>&1; then
            echo "install.sh: $DEST/$dst failed to start on $u's $py" >&2
            exit 1
        fi
    done
    if ! PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$DEST${PYTHONPATH:+:$PYTHONPATH}" \
            "$py" -c 'import ghwidgets_data, ghwidgets_cache, ghwidgets_journal, ghwidgets_cards, ghwidgets_share, impact_clone, impact_pins' \
            >/dev/null 2>&1; then
        echo "install.sh: a shared module failed to import on $u's $py" >&2
        exit 1
    fi
    scripts=$("$py" -c 'import sysconfig; print(sysconfig.get_path("scripts"))')
    if ! "$py" -c 'import gitfame' >/dev/null 2>&1 ||
            ! "$scripts/git-fame" --help 2>/dev/null | grep -q -- '--jobs'; then
        echo "install.sh: WARNING - $py has no git-fame with --jobs. $fame_scope" >&2
        echo "                     For parallel blame, install the CLAUDE.md pin with $py -m pip install --force-reinstall <pin>" >&2
    fi
    echo "verified: $u starts every renderer on Python $version ($py)"
done
finish_install
systemctl list-timers gh-widgets.timer gh-widgets-resync.timer --no-pager 2>/dev/null | head -4
