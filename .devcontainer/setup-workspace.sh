#!/bin/bash
set -e

# Shared helpers; installed next to this script in the image, and alongside it
# in the repo checkout.
# shellcheck disable=SC1091
source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/wrapper-common.sh"

# Ensure uv is in PATH and include user paths and PostgreSQL binaries
export PATH="/workspace/main/.venv/bin:/home/claude/.npm-global/bin:/home/claude/.deno/bin:/home/claude/.local/bin:/root/.local/bin:/usr/lib/postgresql/17/bin:$PATH"

# Role detection: defaults to claude for full setup
CONTAINER_ROLE="${CONTAINER_ROLE:-claude}"
echo "Container role: $CONTAINER_ROLE"

# Backend: wait for workspace, skip Claude-specific setup
if [ "$CONTAINER_ROLE" = "backend" ]; then
    WORKTREE_DIR="/workspace/${WORKTREE_NAME:-main}"
    MAX_WAIT=300
    WAITED=0

    echo "Backend mode: waiting for workspace setup by claude container..."
    while [ ! -f "$WORKTREE_DIR/.venv/.ready" ]; do
        if [ $WAITED -ge $MAX_WAIT ]; then
            echo "ERROR: Timeout waiting for workspace at $WORKTREE_DIR/.venv/.ready"
            echo "       Start the claude container first to set up the workspace."
            exit 1
        fi
        echo "Waiting for workspace setup... ($WAITED/$MAX_WAIT sec)"
        sleep 5
        WAITED=$((WAITED + 5))
    done

    # Verify the venv is usable
    if ! "$WORKTREE_DIR/.venv/bin/python" --version >/dev/null 2>&1; then
        echo "ERROR: Virtual environment exists but is not usable"
        exit 1
    fi

    echo "Workspace ready, starting backend..."
    cd "$WORKTREE_DIR"
    source .venv/bin/activate
    exec "$@"
fi

echo "Starting workspace setup..."

# Create claude user with UID 1001 if needed
if ! id -u claude >/dev/null 2>&1; then
    useradd -m -u 1001 -g 1001 -s /bin/bash claude
fi

# Fix permissions on persistent directories
# The claude-home volume is mounted at /home/claude
# /home/claude/.claude may be a read-only bind mount (docker-compose.multi.yml
# mounts the host's own ~/.claude there), so its ownership fixups must not abort
# this set -e script.
mkdir -p /home/claude/.claude 2>/dev/null || true
chown claude:claude /home/claude
chown -R claude:claude /home/claude/.claude || true
chmod 755 /home/claude
chmod -R 755 /home/claude/.claude || true

# PostgreSQL data directory setup not needed
# - In Kubernetes: PostgreSQL container manages its own data
# - In standalone: Subprocess PostgreSQL uses temporary directories

# Check if /home/claude is a mount point
HOME_IS_MOUNTED=false
if mountpoint -q /home/claude 2>/dev/null || [ -n "$(findmnt -n -o SOURCE --target /home/claude 2>/dev/null)" ]; then
    echo "/home/claude is mounted - will install tools if needed"
    HOME_IS_MOUNTED=true
fi

# Everything the Dockerfile installs under /home/claude is hidden when the home
# directory is a mounted volume from an older image, so reinstall whatever is
# missing. Keep this list in step with the Dockerfile: a tool the image gains
# but this block does not is simply absent on every existing container, which
# is how deno and agy went missing.
# We check each binary directly rather than with `which`: the wrapper symlinks
# in /usr/local/bin always exist and would falsely report success.
if [ "$HOME_IS_MOUNTED" = "true" ]; then
    NPM_BIN_DIR=/home/claude/.npm-global/bin
    mkdir -p "$NPM_BIN_DIR"
    export NPM_CONFIG_PREFIX=/home/claude/.npm-global

    installed_any=false
    install_npm_tool() {
        local binary="$1"
        local package="$2"
        if [ ! -x "$NPM_BIN_DIR/$binary" ]; then
            echo "Installing $package..."
            npm install -g "$package"
            installed_any=true
        fi
    }

    # Claude Code is exempt from the npm-prefix check above: it self-updates
    # into ~/.local/share/claude and removes its own npm package, so an absent
    # npm-global binary means "migrated", not "missing".
    if ! wrapper_common_claude_bin >/dev/null; then
        echo "Installing @anthropic-ai/claude-code..."
        npm install -g "@anthropic-ai/claude-code"
        installed_any=true
    fi

    # Unpinned on purpose, like the image: agents track latest. This only runs
    # when the binary is absent, so it never downgrades a newer one already in
    # the mounted home.
    install_npm_tool codex "@openai/codex@latest"

    if [ ! -x /home/claude/.deno/bin/deno ]; then
        echo "Installing deno..."
        curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/home/claude/.deno sh
        installed_any=true
    fi

    if [ ! -x /home/claude/.local/bin/agy ]; then
        echo "Installing the Antigravity CLI..."
        curl -fsSL https://antigravity.google/cli/install.sh | bash
        installed_any=true
    fi

    # Playwright browsers live in the mounted cache, so a home volume from an
    # older image can be missing the revision /venv's playwright expects. The
    # image installs them with that same interpreter.
    if [ -n "$PLAYWRIGHT_BROWSERS_PATH" ] && [ -x /venv/bin/python ] &&
        ! compgen -G "$PLAYWRIGHT_BROWSERS_PATH/chromium-*" >/dev/null; then
        echo "Installing Playwright browsers..."
        /venv/bin/python -m playwright install chromium
        installed_any=true
    fi

    # These are checked rather than reinstalled blindly: uv tool install is
    # idempotent but still resolves over the network, and this runs on every
    # container start.
    export PATH="/home/claude/.local/bin:$PATH"
    if [ ! -x /home/claude/.local/bin/llm ]; then
        echo "Installing llm..."
        uv tool install --with llm-gemini --with llm-openrouter --with llm-fragments-github llm
        installed_any=true
    fi
    if [ ! -x /home/claude/.local/bin/poe ]; then
        echo "Installing poethepoet..."
        uv tool install poethepoet
        installed_any=true
    fi

    if [ "$installed_any" = "true" ]; then

        # Ensure proper ownership of installed tools (avoid recursive chown on large dirs)
        # Only chown the bin directory and key files, not the entire node_modules
        chown claude:claude /home/claude/.npm-global
        chown -R claude:claude /home/claude/.npm-global/bin
        [ -d "/home/claude/.local" ] && chown -R claude:claude /home/claude/.local
        [ -d "/home/claude/.deno" ] && chown -R claude:claude /home/claude/.deno

        echo "Tool installation complete"
    fi
fi

# If running as root, ensure proper ownership later
RUNNING_AS_ROOT=false
if [ "$(id -u)" = "0" ]; then
    RUNNING_AS_ROOT=true
fi

# Set up GitHub App authentication
if [ "$RUNNING_AS_ROOT" = "true" ]; then
    runuser -u claude -- /usr/local/bin/setup-git-auth.sh
else
    /usr/local/bin/setup-git-auth.sh
fi

(flock -x 200

# Handle migration to worktree structure
if [ -d "/workspace/.git" ] && [ -z $(ls "/workspace/main") ]; then
    echo "Migrating to worktree-enabled structure..."

    # Create main directory
    mkdir -p /workspace/main

    # Move all files to main (excluding the main directory itself)
    find /workspace -maxdepth 1 -mindepth 1 ! -name 'main' \
         -exec mv {} /workspace/main/ \;

    echo "Migration complete - repository now at /workspace/main"
fi

# Change to worktree directory
WORKTREE_DIR="/workspace/${WORKTREE_NAME:-main}"
mkdir -p "$WORKTREE_DIR"
cd "$WORKTREE_DIR"
echo "Moving to ${WORKTREE_DIR}"

# Clone repository if CLAUDE_PROJECT_REPO is set and .git doesn't exist
if [ -n "$CLAUDE_PROJECT_REPO" ] && [ ! -d "${WORKTREE_DIR}/.git" ]; then
    echo "🔍 Git clone debug:"
    echo "   CLAUDE_PROJECT_REPO: '$CLAUDE_PROJECT_REPO'"
    echo "   CLAUDE_PROJECT_BRANCH: '${CLAUDE_PROJECT_BRANCH:-main}'"
    echo "   Target branch: '${CLAUDE_PROJECT_BRANCH:-main}'"
    echo
    
    echo "Cloning repository from $CLAUDE_PROJECT_REPO (branch: ${CLAUDE_PROJECT_BRANCH:-main})..."
    
    # Use GitHub token if available
    if [ -n "$GITHUB_TOKEN" ]; then
        # Extract repo path from URL
        REPO_PATH=$(echo "$CLAUDE_PROJECT_REPO" | sed -E 's|https://github.com/||; s|\.git$||')
        AUTHED_URL="https://${GITHUB_TOKEN}@github.com/${REPO_PATH}.git"
        echo "   Running: git clone --branch '${CLAUDE_PROJECT_BRANCH:-main}' [AUTHED_URL] ."
        git clone --branch "${CLAUDE_PROJECT_BRANCH:-main}" "$AUTHED_URL" .
    else
        echo "   Running: git clone --branch '${CLAUDE_PROJECT_BRANCH:-main}' '$CLAUDE_PROJECT_REPO' ."
        git clone --branch "${CLAUDE_PROJECT_BRANCH:-main}" "$CLAUDE_PROJECT_REPO" .
    fi
    
    # Verify clone was successful and show actual branch
    if [ -d ".git" ]; then
        ACTUAL_BRANCH=$(git rev-parse --abbrev-ref HEAD)
        echo "   ✅ Repository cloned successfully"
        echo "   📋 Requested branch: '${CLAUDE_PROJECT_BRANCH:-main}'"
        echo "   📋 Actual branch: '$ACTUAL_BRANCH'"
        
        # Check if we got the right branch
        if [ "$ACTUAL_BRANCH" != "${CLAUDE_PROJECT_BRANCH:-main}" ]; then
            echo "   ⚠️  WARNING: Cloned branch '$ACTUAL_BRANCH' differs from requested '${CLAUDE_PROJECT_BRANCH:-main}'"
        fi
    else
        echo "   ❌ Repository clone failed"
        if [ "$ONESHOT_MODE" = "true" ]; then
            echo "   ONESHOT MODE: Cannot continue without repository"
            exit 1
        fi
    fi
    
    # Ensure claude owns the worktree if running as root
    if [ "$RUNNING_AS_ROOT" = "true" ]; then
        chown -R claude:claude "$WORKTREE_DIR"
    fi
elif [ -d ".git" ]; then
    echo "Workspace already exists, updating dependencies..."
elif [ "$ONESHOT_MODE" = "true" ]; then
    echo "❌ ONESHOT MODE: No repository available and CLAUDE_PROJECT_REPO not set"
    echo "   Cannot run oneshot mode without a git repository"
    echo "   Please ensure the source directory contains a git repository"
    exit 1
fi

) 200>/workspace/setup.lock

rm /workspace/setup.lock

# Check if we're in a Python project
if [ -f "pyproject.toml" ]; then
    echo "Python project detected. Setting up virtual environment..."
    
    # Create virtual environment if it doesn't exist
    if [ ! -d ".venv" ] || [ ! -f ".venv/bin/python" ]; then
        echo "Creating fresh virtual environment..."
        rm -rf .venv
        uv venv .venv
    else
        echo "Virtual environment already exists, checking if it's valid..."
        # Verify the venv works
        if .venv/bin/python --version >/dev/null 2>&1; then
            echo "Existing virtual environment is valid"
        else
            echo "Existing virtual environment is broken, recreating..."
            rm -rf .venv
            uv venv .venv
        fi
    fi
    
    # Activate the virtual environment
    source .venv/bin/activate
    
    # Install dependencies using uv sync to respect lock file
    echo "Installing Python dependencies..."
    uv sync --extra dev && touch .venv/.ready

    uv pip install poethepoet pytest-xdist pre-commit

    # Symlink basedpyright-langserver as pyright-langserver for the Claude Code pyright-lsp plugin
    if [ -f ".venv/bin/basedpyright-langserver" ] && [ ! -f ".venv/bin/pyright-langserver" ]; then
        ln -s basedpyright-langserver .venv/bin/pyright-langserver
    fi
    
    # Install pre-commit hooks if available (skip if running as root or in CI)
    if [ -f ".pre-commit-config.yaml" ] && [ "$RUNNING_AS_ROOT" != "true" ] && [ "$IS_CI_CONTAINER" != "true" ]; then
        echo "Installing pre-commit hooks..."
        .venv/bin/pre-commit install || true
    fi
fi

# Skip Node dependencies in CI (not needed for tests)
if [ "$IS_CI_CONTAINER" != "true" ]; then
    # Install Node dependencies if package.json exists
    if [ -f "package.json" ]; then
        echo "Installing Node.js dependencies..."
        npm install
    fi

    # Install frontend dependencies
    if [ -f "frontend/package.json" ]; then
        echo "Installing frontend dependencies..."
        (cd frontend && npm install)
    fi
fi

# Install Playwright browsers if needed
# In CI, they should already be pre-installed, but ensure they're available
if [ -f "pyproject.toml" ] && grep -q "playwright" pyproject.toml; then
    # Ensure playwright cache directory has correct permissions
    # The volume mount may have created it with wrong ownership
    # Note: This block requires running as root to work.
    # Current docker-compose configuration runs as user 1001.
    PLAYWRIGHT_CACHE="${PLAYWRIGHT_BROWSERS_PATH:-/home/claude/.cache/playwright-browsers}"
    if [ "$RUNNING_AS_ROOT" = "true" ]; then
        mkdir -p "$PLAYWRIGHT_CACHE"
        chown -R claude:claude "$(dirname "$PLAYWRIGHT_CACHE")"
    fi

    if [ "$IS_CI_CONTAINER" = "true" ]; then
        echo "Verifying Playwright browsers are installed..."
        # Just verify they exist, don't re-download (using rebrowser-playwright)
        .venv/bin/python -m rebrowser_playwright install chromium --dry-run || .venv/bin/python -m rebrowser_playwright install chromium || true
    else
        echo "Installing Playwright browsers for Python environment..."
        if [ "$RUNNING_AS_ROOT" = "true" ]; then
            runuser -u claude -- .venv/bin/python -m rebrowser_playwright install chromium || echo "Failed to install browsers"
        else
            .venv/bin/python -m rebrowser_playwright install chromium || echo "Failed to install browsers"
        fi
    fi
fi

# Copy Claude configuration if provided
# Copy settings.local.json if it exists in the container
if [ -f "/opt/claude-settings/settings.local.json" ]; then
    echo "Copying default Claude settings..."
    mkdir -p .claude
    cp /opt/claude-settings/settings.local.json .claude/
fi

# Override with user's settings if provided
if [ -f "/home/claude/.claude/settings.local.json" ]; then
    mkdir -p .claude
    cp /home/claude/.claude/settings.local.json .claude/
fi

# Copy user's CLAUDE.local.md if provided
if [ -f "/home/claude/.claude/CLAUDE.local.md" ]; then
    mkdir -p .claude
    cp /home/claude/.claude/CLAUDE.local.md .claude/
fi

# Install the dev container guide as the user-level CLAUDE.md so agents running
# in here know how this environment works. Skipped when /home/claude/.claude is
# read-only, which is how docker-compose.multi.yml mounts the host's own
# ~/.claude — writing there would clobber the user's personal global memory.
# Only written when absent. The default claude-home mount persists across
# restarts and may hold the user's own global memory, which must not be
# truncated; edit the file in the container to override the shipped guide.
# The write is attempted rather than probed with [ -w ]: a read-only bind mount
# is enforced by the mount layer, which the permission bits do not reflect, and
# root bypasses those bits anyway.
if [ -f "/opt/claude-settings/CLAUDE.devcontainer.md" ]; then
    if [ -e /home/claude/.claude/CLAUDE.md ]; then
        echo "Keeping existing /home/claude/.claude/CLAUDE.md"
    elif mkdir -p /home/claude/.claude 2>/dev/null &&
        cp /opt/claude-settings/CLAUDE.devcontainer.md /home/claude/.claude/CLAUDE.md 2>/dev/null; then
        echo "Installed dev container guide to /home/claude/.claude/CLAUDE.md"
    else
        echo "Skipping dev container guide: /home/claude/.claude is read-only."
    fi
fi

# Preserve at least 6 calendar months (185 days) of local coding-agent history
# in /home/claude without shortening any longer user setting. Skips read-only
# bind mounts (e.g., docker-compose.multi.yml) gracefully.
_ensure_agent_history_retention() {
    python3 - <<'PY'
import json, os, re, tempfile, tomllib
from pathlib import Path

MIN_DAYS = 185
DURATION_RE = re.compile(r"^\s*(\d+)\s*([hdw])\s*$", re.IGNORECASE)
HOME = Path("/home/claude")


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def duration_days(val):
    if not isinstance(val, str):
        return None
    m = DURATION_RE.match(val)
    if not m:
        return None
    n, u = int(m.group(1)), m.group(2).lower()
    return n / 24.0 if u == "h" else (float(n) if u == "d" else float(n * 7))


try:
    claude_settings = HOME / ".claude/settings.json"
    data = json.loads(claude_settings.read_text()) if claude_settings.exists() else {}
    days = data.get("cleanupPeriodDays")
    if isinstance(days, bool) or not isinstance(days, int) or days < MIN_DAYS:
        data["cleanupPeriodDays"] = MIN_DAYS
        write_atomic(claude_settings, json.dumps(data, indent=2) + "\n")
except OSError:
    pass

try:
    agy_settings = HOME / ".gemini/antigravity-cli/settings.json"
    agy_data = json.loads(agy_settings.read_text()) if agy_settings.exists() else {}
    if agy_data.get("historySize") != -1:
        agy_data["historySize"] = -1
        write_atomic(agy_settings, json.dumps(agy_data, indent=2) + "\n")
except OSError:
    pass

try:
    gemini_settings = HOME / ".gemini/settings.json"
    if gemini_settings.exists():
        gdata = json.loads(gemini_settings.read_text())
        general = gdata.get("general")
        if not isinstance(general, dict):
            general = {}
            gdata["general"] = general
        retention = general.get("sessionRetention")
        if not isinstance(retention, dict):
            retention = {}
            general["sessionRetention"] = retention
        if retention.get("enabled") is not False:
            cur = duration_days(retention.get("maxAge"))
            changed = False
            if "maxCount" in retention:
                del retention["maxCount"]
                changed = True
            if cur is None or cur < MIN_DAYS:
                retention["enabled"] = True
                retention["maxAge"] = f"{MIN_DAYS}d"
                changed = True
            elif changed and retention.get("enabled") is not True:
                retention["enabled"] = True
            if changed:
                write_atomic(gemini_settings, json.dumps(gdata, indent=2) + "\n")
except OSError:
    pass

try:
    codex_cfg = HOME / ".codex/config.toml"
    if codex_cfg.exists():
        raw = codex_cfg.read_text()
        tomllib.loads(raw)  # Validate before editing
        in_history = False
        saw_history = False
        out_lines = []
        for line in raw.splitlines():
            if re.match(r"^\s*\[history\]\s*(#.*)?$", line):
                in_history = True
                saw_history = True
                out_lines.append(line)
            elif re.match(r"^\s*\[", line):
                in_history = False
                out_lines.append(line)
            elif in_history and re.match(r"^\s*max_bytes\s*=", line):
                continue
            elif (not in_history) and re.match(r"^\s*history\.max_bytes\s*=", line):
                saw_history = True
                continue
            elif in_history and re.match(r"^\s*persistence\s*=\s*[\"']none[\"']", line):
                out_lines.append(
                    re.sub(r'^(\s*persistence\s*=\s*)["\']none["\']', r'\1"save-all"', line)
                )
            elif (not in_history) and re.match(r"^\s*history\.persistence\s*=", line):
                saw_history = True
                out_lines.append(
                    re.sub(
                        r'^(\s*history\.persistence\s*=\s*)["\']none["\']',
                        r'\1"save-all"',
                        line,
                    )
                )
            else:
                out_lines.append(line)
        body = "\n".join(out_lines)
        if not saw_history:
            updated = (
                f'{body.rstrip(chr(10))}\n\n[history]\npersistence = "save-all"\n'
                if body.strip()
                else '[history]\npersistence = "save-all"\n'
            )
        else:
            updated = f"{body}\n" if body else ""
        if updated != raw:
            tomllib.loads(updated)
            write_atomic(codex_cfg, updated)
    else:
        write_atomic(codex_cfg, '[history]\npersistence = "save-all"\n')
except (OSError, tomllib.TOMLDecodeError):
    pass
PY
}

if command -v python3 >/dev/null 2>&1; then
    if [ "$(id -u)" -eq 0 ] && id -u claude >/dev/null 2>&1; then
        runuser -u claude -- bash -c "$(declare -f _ensure_agent_history_retention); _ensure_agent_history_retention" || true
    else
        _ensure_agent_history_retention || true
    fi
fi

# One Shot Mode Configuration
if [ "$ONESHOT_MODE" = "true" ]; then
    echo "🎯 ONE SHOT MODE ACTIVE"
    echo "🔍 Debug: Container environment:"
    echo "   HOME=$HOME"
    echo "   CLAUDE_HOME_DIR=$CLAUDE_HOME_DIR"
    echo "   WORKSPACE_DIR=$WORKSPACE_DIR"
    echo "   PWD=$(pwd)"
    echo "   User: $(whoami) ($(id))"
    
    # Merge oneshot settings with existing settings
    mkdir -p .claude
    
    # Determine base settings file
    if [ -f "/home/claude/.claude/settings.local.json" ]; then
        BASE_SETTINGS="/home/claude/.claude/settings.local.json"
    elif [ -f "/opt/claude-settings/settings.local.json" ]; then
        BASE_SETTINGS="/opt/claude-settings/settings.local.json"
    else
        echo '{}' > /tmp/empty_settings.json
        BASE_SETTINGS="/tmp/empty_settings.json"
    fi
    
    # Merge settings using jsonmerge Python library for proper array concatenation
    if [ -f "/opt/oneshot-config/settings-oneshot.json" ]; then
        # Use dedicated merge script for clean, maintainable JSON merging
        if /venv/bin/python /usr/local/bin/merge-settings.py "$BASE_SETTINGS" "/opt/oneshot-config/settings-oneshot.json" > .claude/settings.local.json; then
            echo "   Settings merged using jsonmerge - permissions arrays concatenated"
        else
            echo "   ❌ Settings merge failed, falling back to base settings only"
            cp "$BASE_SETTINGS" .claude/settings.local.json
        fi
    else
        cp "$BASE_SETTINGS" .claude/settings.local.json
        echo "   No oneshot settings found, using base settings only"
    fi
    
    # Add oneshot instructions to CLAUDE.local.md
    if [ -f "/opt/oneshot-config/CLAUDE.oneshot.md" ]; then
        echo "" >> CLAUDE.local.md
        cat "/opt/oneshot-config/CLAUDE.oneshot.md" >> CLAUDE.local.md
    fi
    
    echo "One shot mode configuration complete"
    echo "  • Settings merged with oneshot permissions"
    echo "  • Instructions added to CLAUDE.local.md"
    echo "  • Strict stop hook installed"
    echo ""
fi

# Configure MCP servers for Claude
echo "Configuring MCP servers..."
cd "$WORKTREE_DIR"

# Find full paths for executables
DENO_PATH=$(which deno 2>/dev/null || echo "/home/claude/.deno/bin/deno")
UVX_PATH=$(which uvx 2>/dev/null || echo "uvx")
NPX_PATH=$(which npx 2>/dev/null || echo "npx")

# Configure MCP servers with full paths (bypass wrapper to avoid git pull)
if ! CLAUDE_BIN=$(wrapper_common_claude_bin); then
    echo "ERROR: no Claude Code binary found; cannot configure MCP servers" >&2
    exit 1
fi
# Remove existing servers if any exist
# Filter out status messages like "Checking MCP server health..." by only matching lines
# that look like server entries (start with alphanumeric, no spaces before colon)
MCP_SERVERS=$($CLAUDE_BIN mcp list 2>/dev/null | grep -E '^[a-zA-Z0-9_-]+:' | cut -d: -f1 || true)
if [ -n "$MCP_SERVERS" ]; then
    for server in $MCP_SERVERS; do
        $CLAUDE_BIN mcp remove --scope user "$server" || true
    done
fi
$CLAUDE_BIN mcp add --scope user context7 $(which npx) -- -y -q @upstash/context7-mcp
$CLAUDE_BIN mcp add --scope user playwright $(which npx) -- -y -q @playwright/mcp@latest --no-sandbox --allowed-origins "localhost:8000;localhost:5173;localhost:8001;unpkg.com;cdn.jsdelivr.net;cdnjs.cloudflare.com;cdn.simplecss.org;devcontainer-backend-1" --headless --isolated --browser chromium
# $CLAUDE_BIN mcp add --scope user github -t http https://api.githubcopilot.com/mcp/ -H "Authorization: Bearer $GITHUB_TOKEN"

# Configure Claude plugin marketplace from public GitHub repo
echo "Setting up Claude plugin marketplace..."
# Remove old marketplaces to avoid duplicates
$CLAUDE_BIN plugin marketplace remove claude-code-plugins 2>/dev/null || true
$CLAUDE_BIN plugin marketplace remove werdnum-plugins 2>/dev/null || true
# Add the marketplace directly from GitHub (repo is now public)
$CLAUDE_BIN plugin marketplace add werdnum/claude-code-plugins
echo "Claude plugin marketplace configured from GitHub"

# Ensure proper ownership if running as root
if [ "$RUNNING_AS_ROOT" = "true" ]; then
    # Ensure claude owns the entire workspace
    chown -R claude:claude /workspace
fi

echo "Workspace setup complete!"

# Execute the command passed to the container
exec "$@"

