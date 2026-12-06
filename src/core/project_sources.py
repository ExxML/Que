import fnmatch
import os
import threading
from collections.abc import Collection
from pathlib import Path

SKIPPED_FOLDERS = frozenset(
    {
        "__pycache__",
        "bin",
        "build",
        "coverage",
        "dist",
        "env",
        "node_modules",
        "obj",
        "out",
        "target",
        "venv",
    }
)
SKIPPED_FILES = frozenset(
    {
        "bun.lock",
        "cargo.lock",
        "composer.lock",
        "flake.lock",
        "gemfile.lock",
        "go.sum",
        "gradle.lockfile",
        "mix.lock",
        "npm-shrinkwrap.json",
        "package-lock.json",
        "package.resolved",
        "packages.lock.json",
        "pipfile.lock",
        "pnpm-lock.yaml",
        "podfile.lock",
        "poetry.lock",
        "pubspec.lock",
        "uv.lock",
        "yarn.lock",
    }
)
# Secrets, generated code, temporary copies and binary formats; other binaries are caught when read
SKIPPED_SUFFIXES = (
    ".7z",
    ".backup",
    ".bak",
    ".bin",
    ".bin_pb",
    ".bmp",
    ".class",
    ".dat",
    ".db",
    ".dll",
    ".docx",
    ".exe",
    ".freezed.dart",
    ".g.dart",
    ".gif",
    ".ico",
    ".import",
    ".jar",
    ".jpeg",
    ".jpg",
    ".key",
    ".map",
    ".min.css",
    ".min.js",
    ".mp3",
    ".mp4",
    ".npy",
    ".onnx",
    ".orig",
    ".p12",
    ".parquet",
    ".pb",
    ".pb.cc",
    ".pb.dart",
    ".pb.go",
    ".pb.h",
    ".pbenum.dart",
    ".pbgrpc.dart",
    ".pbjson.dart",
    ".pbserver.dart",
    ".pdf",
    ".pem",
    ".pfx",
    ".pkl",
    ".png",
    ".pyc",
    ".pyd",
    ".so",
    ".sqlite",
    ".sqlite3",
    ".svg",
    ".swp",
    ".tmp",
    ".ttf",
    ".uid",
    ".wav",
    ".webp",
    ".woff",
    ".woff2",
    ".xlsx",
    ".zip",
    "_pb2.py",
    "_pb2.pyi",
    "_pb2_grpc.py",
)
# Data, scene and log formats: a small one is configuration worth reading, a large one is data
DATA_SUFFIXES = (
    ".csv",
    ".json",
    ".jsonl",
    ".log",
    ".ndjson",
    ".tres",
    ".tscn",
    ".tsv",
    ".txt",
    ".xml",
)
MAX_FILE_BYTES = (
    256 * 1024
)  # Larger files are data or generated, not source worth reading
MAX_DATA_BYTES = (
    32 * 1024
)  # The limit for data files and files without an extension, such as a long LICENSE
MAX_FILES = 2000  # Stop walking huge folders; they are far too large to send anyway
CHARS_PER_TOKEN = 4
WRAPPER = '<file path="">\n\n</file>\n'  # The tags format_sources puts around each file

_cache: dict[
    Path, tuple[tuple[tuple[str, int, int], ...], tuple[tuple[str, str], ...]]
] = {}
_cache_lock = threading.Lock()


def source_files(folder: Path) -> tuple[tuple[str, str], ...]:
    """Read a linked folder's text source files, skipping dependencies, generated code, large data, secrets and binaries.

    Files are read again only when one was added, removed or changed since the last call.

    Args:
        folder (Path): The linked folder.

    Returns:
        tuple[tuple[str, str], ...]: Each file's path relative to the folder, with forward slashes, and its text.
    """
    candidates = _candidates(folder)
    stamp = tuple(
        (relative, size, mtime) for relative, _path, size, mtime in candidates
    )
    with _cache_lock:
        cached = _cache.get(folder)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    files = tuple(
        (relative, text)
        for relative, path, _size, _mtime in candidates
        if (text := _read_text(path)) is not None
    )
    with _cache_lock:
        _cache[folder] = (stamp, files)
    return files


def source_tokens(folder: Path) -> int:
    """Estimate how many tokens a linked folder's source files take, from their sizes alone.

    Args:
        folder (Path): The linked folder.

    Returns:
        int: The approximate token count of the formatted files.
    """
    characters = sum(
        size + len(relative) + len(WRAPPER)
        for relative, _path, size, _mtime in _candidates(folder)
    )
    return -(-characters // CHARS_PER_TOKEN)


def plan_sources(
    paths: list[str], skipped: Collection[str]
) -> dict[str, tuple[int, bool]]:
    """Decide which linked folders send their source files: every folder not skipped that has any.

    Args:
        paths (list[str]): Every linked file or folder path, in link order.
        skipped (Collection[str]): Folders whose source files are never sent.

    Returns:
        dict[str, tuple[int, bool]]: Each existing folder's estimated tokens and whether it is sent.
    """
    plan: dict[str, tuple[int, bool]] = {}
    for path in paths:
        if path in plan or not Path(path).is_dir():
            continue
        tokens = source_tokens(Path(path))
        plan[path] = (tokens, path not in skipped and tokens > 0)
    return plan


def format_sources(files: tuple[tuple[str, str], ...]) -> str:
    """Wrap each source file in a tag naming its path.

    Args:
        files (tuple[tuple[str, str], ...]): Relative paths and file text.

    Returns:
        str: The files, one tagged block after another.
    """
    return "\n".join(f'<file path="{path}">\n{text}\n</file>' for path, text in files)


def estimate_tokens(text: str) -> int:
    """Estimate a text's token count without a tokenizer.

    Args:
        text (str): The text.

    Returns:
        int: The approximate token count, rounded up.
    """
    return -(-len(text) // CHARS_PER_TOKEN)


def _candidates(folder: Path) -> list[tuple[str, Path, int, int]]:
    """List the files worth reading, without opening them.

    Args:
        folder (Path): The linked folder.

    Returns:
        list[tuple[str, Path, int, int]]: Each file's relative path, full path, size and modification time.
    """
    ignored = _ignore_patterns(folder)
    found: list[tuple[str, Path, int, int]] = []
    pending = [(folder, "")]
    while pending and len(found) < MAX_FILES:
        directory, prefix = pending.pop()
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError:
            continue
        subfolders = []
        for entry in entries:
            relative = f"{prefix}{entry.name}"
            lowered = entry.name.lower()
            if entry.name.startswith(".") or _ignored(relative, entry.name, ignored):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if lowered not in SKIPPED_FOLDERS:
                        subfolders.append((Path(entry.path), f"{relative}/"))
                    continue
                if (
                    not entry.is_file()
                    or lowered in SKIPPED_FILES
                    or lowered.endswith(SKIPPED_SUFFIXES)
                ):
                    continue
                stat = entry.stat()
            except OSError:
                continue
            data = lowered.endswith(DATA_SUFFIXES) or "." not in lowered
            if stat.st_size <= (MAX_DATA_BYTES if data else MAX_FILE_BYTES):
                found.append(
                    (relative, Path(entry.path), stat.st_size, stat.st_mtime_ns)
                )
        pending.extend(reversed(subfolders))  # Depth first, in name order
    return found[:MAX_FILES]


def _ignore_patterns(folder: Path) -> tuple[str, ...]:
    """Read the simple patterns of a folder's top-level .gitignore.

    Args:
        folder (Path): The linked folder.

    Returns:
        tuple[str, ...]: Patterns without negations or comments, stripped of leading and trailing slashes.
    """
    try:
        lines = (folder / ".gitignore").read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return ()
    return tuple(
        line.strip().strip("/")
        for line in lines
        if line.strip() and not line.lstrip().startswith(("#", "!"))
    )


def _ignored(relative: str, name: str, patterns: tuple[str, ...]) -> bool:
    """Check a path against .gitignore patterns, by name or by path from the folder.

    Args:
        relative (str): The path relative to the folder, with forward slashes.
        name (str): The file or folder name.
        patterns (tuple[str, ...]): The folder's ignore patterns.

    Returns:
        bool: Whether a pattern matches.
    """
    return any(
        fnmatch.fnmatch(relative if "/" in pattern else name, pattern)
        for pattern in patterns
    )


def _read_text(path: Path) -> str | None:
    """Read a small UTF-8 text file.

    Args:
        path (Path): The file.

    Returns:
        str | None: The text, or None for binary or unreadable files.
    """
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8192]:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
