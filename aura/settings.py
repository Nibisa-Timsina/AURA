"""Central configuration and safety limits for AURA."""

from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PACKAGE_DIR.parent
WORKSPACE_DIR = PROJECT_DIR / "workspace"
REPORTS_DIR = WORKSPACE_DIR / "reports"
SNAPSHOTS_DIR = WORKSPACE_DIR / "snapshots"
TASK_LOGS_DIR = WORKSPACE_DIR / "task_logs"
BACKUPS_DIR = WORKSPACE_DIR / "backups"
STATE_DIR = WORKSPACE_DIR / "state"
STATE_DB_PATH = STATE_DIR / "aura.sqlite3"
STATE_LOCK_PATH = STATE_DIR / "aura.lock"

# Add trusted roots here. A request path outside these roots requires a
# separate, explicit confirmation in the CLI for that exact directory.
APPROVED_ROOTS: tuple[Path, ...] = ()

MODEL_NAME = "gemini-3.5-flash-lite"
API_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
API_KEY_ENV = "GEMINI_API_KEY"
REQUEST_TIMEOUT_SECONDS = 45

MAX_TOOL_CALLS = 20
MAX_TASK_SECONDS = 5 * 60
MAX_FILE_BYTES = 100 * 1024
MAX_TASK_TOKENS = 200_000
MAX_OUTPUT_TOKENS_PER_REQUEST = 8_192

# Conservative preflight estimate; provider-reported usage is authoritative.
ESTIMATED_CHARS_PER_TOKEN = 2.5

IGNORED_DIR_NAMES = {
    ".git", ".hg", ".svn", "__pycache__", ".venv", "venv",
    "env", "node_modules", "dist", "build", ".mypy_cache",
    ".pytest_cache", ".idea", ".vscode",
}

ALLOWED_TEXT_SUFFIXES = {
    ".py", ".pyi", ".md", ".rst", ".txt", ".toml", ".ini",
    ".cfg", ".json", ".yaml", ".yml", ".sh", ".sql", ".html",
    ".css", ".js", ".ts", ".tsx", ".jsx",
}
ALLOWED_SPECIAL_NAMES = {
    "Dockerfile", "Makefile", "LICENSE", "LICENCE", "NOTICE",
    "Procfile", "requirements.txt", "Pipfile", "tox.ini",
    "pytest.ini", "setup.cfg", "setup.py", "pyproject.toml",
}

SECRET_NAME_PARTS = {
    ".env", "secret", "credential", "private", "id_rsa", "id_ed25519",
    "token", "password", "passwd", "keystore", "keyfile",
}
