"""The checked-in dotenv example documents every runtime setting without secrets."""
import ast
from io import StringIO
import re
from pathlib import Path

from dotenv import dotenv_values
from dotenv.parser import parse_stream


ROOT = Path(__file__).resolve().parents[1]
ENV_EXAMPLE = ROOT / ".env.example"
SECTIONS = (
    "Required for Launch (Bothosting / Production)",
    "Bothosting Low-Resource & Startup Options",
    "Optional Guarded Features (Disabled by Default)",
)
_REQUIRED_LAUNCH_SETTINGS = {
    "DISCORD_TOKEN",
    "BOT_TOKEN",
    "OWNER_IDS",
    "PRIMARY_GUILD_ID",
    "STRICT_GUILD_LOCK",
}
_SECRET_SETTINGS = {
    "DISCORD_TOKEN",
    "BOT_TOKEN",
    # [إصلاح F-04] مفاتيح النسخ الاحتياطي والتحديث الذاتي حُذفت من الكود بقرار المالك
    # (zero-disk-backup + لا self-updater) — لم تعد إعدادات أسرار قائمة لفحصها.
}
_ID_SETTINGS = {"OWNER_IDS", "PRIMARY_GUILD_ID", "GUILD_ID", "ALLOWED_GUILD_IDS"}
_ENV_SETTING_HELPERS = {"env_hex_key", "env_ids", "env_int"}
_SKIP_SOURCE_DIRS = {
    ".git", ".venv", "venv", "tests", "__pycache__", "build", "dist", "target",
}
_DECLARATION_RE = re.compile(r"^\s*(?:#\s*)?([A-Z][A-Z0-9_]*)\s*=")
_ACTIVE_ASSIGNMENT_RE = re.compile(r"^\s*([A-Z][A-Z0-9_]*)\s*=")


def _literal_string(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_os_environ(node):
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def _runtime_environment_names():
    """Find literal environment names read by production Python sources."""
    names = set()
    for path in ROOT.rglob("*.py"):
        relative = path.relative_to(ROOT)
        if any(part in _SKIP_SOURCE_DIRS for part in relative.parts):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(relative))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                function = node.func
                if (isinstance(function, ast.Attribute)
                        and function.attr in {"get", "pop", "setdefault"}
                        and _is_os_environ(function.value)
                        and node.args):
                    name = _literal_string(node.args[0])
                    if name:
                        names.add(name)
                elif (isinstance(function, ast.Attribute)
                      and function.attr == "getenv"
                      and isinstance(function.value, ast.Name)
                      and function.value.id == "os"
                      and node.args):
                    name = _literal_string(node.args[0])
                    if name:
                        names.add(name)
                else:
                    helper = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", None)
                    if helper in _ENV_SETTING_HELPERS and node.args:
                        name = _literal_string(node.args[0])
                        if name:
                            names.add(name)
            elif isinstance(node, ast.Subscript) and _is_os_environ(node.value):
                name = _literal_string(node.slice)
                if name:
                    names.add(name)
    return names


def _parse_env_example():
    assert ENV_EXAMPLE.is_file(), "Create .env.example at the repository root"
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    bindings = list(parse_stream(StringIO(text)))
    assert all(not binding.error for binding in bindings), "dotenv syntax errors in .env.example"
    for binding in bindings:
        original = binding.original.string.strip()
        assert (binding.key is not None or not original or original.startswith("#")), (
            f"Unparsed .env.example line: {original!r}")

    keys = [binding.key for binding in bindings if binding.key is not None]
    assert len(keys) == len(set(keys)), "Each environment variable should be declared once"
    values = dotenv_values(stream=StringIO(text))
    assert all(value is not None for value in values.values()), "Use KEY= for intentionally empty values"
    return text, values


def _declared_names(text):
    return {
        match.group(1)
        for line in text.splitlines()
        if (match := _DECLARATION_RE.match(line)) is not None
    }


def _section_names(text):
    sections = {section: set() for section in SECTIONS}
    seen = []
    current = None
    for line in text.splitlines():
        stripped = line.strip()
        for section in SECTIONS:
            if stripped == f"# {section}":
                assert section not in seen, f"Duplicate .env.example section: {section}"
                seen.append(section)
                current = section
                break
        match = _ACTIVE_ASSIGNMENT_RE.match(line)
        if match:
            assert current is not None, f"Setting {match.group(1)} is outside the requested sections"
            sections[current].add(match.group(1))
    assert seen == list(SECTIONS), "All requested sections must appear in order"
    return sections


def test_env_example_parses_and_documents_all_runtime_settings():
    text, values = _parse_env_example()
    active_names = set(values)
    declared_names = _declared_names(text)
    runtime_names = _runtime_environment_names()

    assert active_names <= declared_names
    assert runtime_names == declared_names, (
        f"Missing from or extra in .env.example: {sorted(runtime_names ^ declared_names)}")

    sections = _section_names(text)
    assert set(sections) == set(SECTIONS)
    assert _REQUIRED_LAUNCH_SETTINGS <= sections[SECTIONS[0]]
    assert set().union(*sections.values()) == active_names


def test_env_example_has_no_real_tokens_or_discord_ids():
    text, values = _parse_env_example()
    for name in _SECRET_SETTINGS | _ID_SETTINGS:
        assert name in values
        assert values[name] == "", f"Keep {name} blank in the public example"

    assert not re.search(r"(?<!\d)\d{17,20}(?!\d)", text), "Do not include a real-looking Discord ID"
    assert not re.search(
        r"(?i)(?:mfa\.[A-Za-z0-9_-]{20,}|(?:gh[pousr]_[A-Za-z0-9_]{20,})|"
        r"github_pat_[A-Za-z0-9_]{20,}|[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6,}\."
        r"[A-Za-z0-9_-]{20,})",
        text,
    ), "Do not include a token-shaped secret"
