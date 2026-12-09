"""Lightweight Milestone 1 foundation sanity tests for Hold Court."""

import importlib
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
APP_DIR = BACKEND_DIR / "app"

EXPECTED_SUBPACKAGES = (
    "api",
    "agents",
    "orchestration",
    "policy",
    "ledger",
    "evidence",
    "database",
    "models",
    "schemas",
    "services",
)

EXPECTED_REQUIREMENTS = [
    "fastapi",
    "uvicorn",
    "pydantic",
    "sqlalchemy",
    "pytest",
    "python-dotenv",
]


def test_root_foundation_files_exist() -> None:
    """Verify required Milestone 1 root files and docs directory exist."""
    expected_paths = [
        ROOT_DIR / "AGENTS.md",
        ROOT_DIR / "README.md",
        ROOT_DIR / "CREDITS.md",
        ROOT_DIR / ".gitignore",
        ROOT_DIR / ".env.example",
        ROOT_DIR / "docs",
        BACKEND_DIR / "requirements.txt",
        BACKEND_DIR / "tests",
    ]
    for path in expected_paths:
        assert path.exists(), f"Missing expected foundation path: {path}"


def test_backend_packages_exist_and_import() -> None:
    """Verify all Milestone 1 backend app subpackages exist and are importable."""
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))

    assert (APP_DIR / "__init__.py").is_file()
    for subpackage in EXPECTED_SUBPACKAGES:
        pkg_dir = APP_DIR / subpackage
        assert pkg_dir.is_dir(), f"Missing package directory: {pkg_dir}"
        assert (pkg_dir / "__init__.py").is_file(), f"Missing __init__.py in {pkg_dir}"
        module = importlib.import_module(f"app.{subpackage}")
        assert module is not None


def test_requirements_exact_milestone_1_list() -> None:
    """Verify requirements.txt contains only the specified Milestone 1 packages."""
    req_path = BACKEND_DIR / "requirements.txt"
    lines = [
        line.strip()
        for line in req_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert lines == EXPECTED_REQUIREMENTS


def test_gitignore_covers_required_exclusions() -> None:
    """Verify .gitignore excludes virtualenvs, cache, .env, SQLite, node, build, IDE files."""
    content = (ROOT_DIR / ".gitignore").read_text(encoding="utf-8")
    required_patterns = [
        "venv/",
        ".venv/",
        "__pycache__/",
        ".env",
        "*.db",
        "*.sqlite",
        "node_modules/",
        "dist/",
        "build/",
        ".vscode/",
        ".idea/",
    ]
    for pattern in required_patterns:
        assert pattern in content, f"Missing .gitignore pattern: {pattern}"


def test_env_example_contains_no_real_secrets() -> None:
    """Verify .env.example exists and uses placeholder values only."""
    env_example = (ROOT_DIR / ".env.example").read_text(encoding="utf-8")
    assert "OPENROUTER_API_KEY=your_openrouter_api_key_here" in env_example
    assert "sk-or-" not in env_example
    assert not (ROOT_DIR / ".env").exists(), "Real .env file should not be created"


def test_agents_md_documents_all_twelve_rules() -> None:
    """Verify AGENTS.md documents rules 1 through 12."""
    agents_text = (ROOT_DIR / "AGENTS.md").read_text(encoding="utf-8")
    for idx in range(1, 13):
        assert f"{idx}. " in agents_text, f"Missing rule {idx} in AGENTS.md"
