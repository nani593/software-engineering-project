
from pathlib import Path

# Directories that should not be indexed
IGNORED_DIRECTORIES = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".idea",
    ".vscode",
    "dist",
    "build",
    "coverage",
    ".pytest_cache",
    ".mypy_cache",
}

# Supported source code and documentation files
SUPPORTED_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx",
    ".java", ".cpp", ".c", ".h", ".hpp",
    ".go", ".rs", ".php", ".rb",
    ".html", ".css", ".scss",
    ".sql", ".md", ".txt",
    ".yaml", ".yml", ".json",
    ".toml", ".xml", ".sh",
    ".dockerfile",
}

# Files that should never be ingested
IGNORED_FILES = {
    ".env",
    ".env.local",
    ".env.production",
    "id_rsa",
    "id_ed25519",
}

MAX_FILE_SIZE = 1 * 1024 * 1024  # 1 MB


def _raise_walk_error(error: OSError) -> None:
    raise error


def discover_files(repository_path: str) -> list[Path]:

    root = Path(repository_path).resolve()

    if not root.is_dir():
        raise NotADirectoryError(root)

    discovered_files = []

    for current_path, directories, filenames in root.walk(on_error=_raise_walk_error):

        # Avoid traversing unwanted directories
        directories[:] = [
            directory
            for directory in directories
            if directory.lower() not in IGNORED_DIRECTORIES
            and not (current_path / directory).is_symlink()
        ]

        for filename in filenames:

            file_path = current_path / filename

            # Ignore sensitive filenames
            if (
                filename.lower() in IGNORED_FILES
                or filename.lower().startswith(".env.")
                or filename.lower()
                in {"credentials.json", "secrets.json", "secrets.yaml", "secrets.yml"}
            ):
                continue

            # Ignore symlinks
            if file_path.is_symlink() or not file_path.is_file():
                continue

            # Check supported extensions
            if file_path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue

            # Check file size
            if file_path.stat().st_size > MAX_FILE_SIZE:
                continue

            discovered_files.append(file_path)

    return discovered_files
