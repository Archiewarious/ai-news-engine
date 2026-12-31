"""Страж границы «общее и тематическое»: в app/ нет пилотных слов в строковых литералах.

Пилотное (типы постов, метки, слаг темы) живёт в topics/ai/. Смотрятся строковые литералы кода, включая части
f-строк; докстринги — документация, их страж пропускает. Слово ищется целиком: «news» в «newsletter» или
«ANTHROPIC_API_KEY» не считается. `import anthropic` и `AsyncAnthropic` — не литералы, их страж не видит.
"""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

PILOT_WORDS = ("news", "tip", "showcase", "integration",   # типы постов пилота
               "anthropic", "openai", "google", "claude",  # метки и компании пилота
               "gemini", "codex", "deepmind",               # продукты компаний пилота
               "reddit", "habr", "hacker",                  # площадки источников пилота
               "ai")                                        # слаг примера темы
_WORD = re.compile(r"(?<![a-z0-9_])(" + "|".join(PILOT_WORDS) + r")(?![a-z0-9_])", re.IGNORECASE)

# Явные исключения: (каталог внутри app/, что вырезать из литерала до проверки).
ALLOWED = [
    ("app/llm/", re.compile(r"claude-[a-z]+-\d+-\d+")),   # id моделей: claude-haiku-5-5, claude-sonnet-5-5
]


def _docstrings(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                ids.add(id(first.value))
    return ids


def pilot_words_in(source: str, rel: str) -> list[str]:
    """Находки вида «строка: слово в 'литерал'» для файла rel (путь от корня репозитория, через /)."""
    tree = ast.parse(source)
    skip = _docstrings(tree)
    found = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)) or id(node) in skip:
            continue
        text = node.value
        for prefix, pattern in ALLOWED:
            if rel.startswith(prefix):
                text = pattern.sub("", text)
        for m in _WORD.finditer(text):
            found.append(f"{rel}:{node.lineno}: {m.group(0)!r} в {node.value[:60]!r}")
    return found


def test_app_has_no_pilot_words():
    found = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        found += pilot_words_in(path.read_text(encoding="utf-8"), path.relative_to(ROOT).as_posix())
    assert not found, "пилотное в общем коде (его место — topics/ai/):\n" + "\n".join(found)


def test_guard_catches_and_skips():
    code = ('"""Докстринг: news и anthropic можно."""\n'
            'TYPES = ["news", "recipe"]\n'
            'KEY = "ANTHROPIC_API_KEY"\n'
            'x = f"topic={slug} ai"\n'
            'm = "claude-haiku-5-5"\n'
            'u = "https://www.reddit.com/r/x"\n')
    found = pilot_words_in(code, "app/pipeline/x.py")
    assert sorted(f.split(": ")[1].split(" ")[0] for f in found) == ["'ai'", "'claude'", "'news'", "'reddit'"]
    assert pilot_words_in('m = "claude-haiku-5-5"\n', "app/llm/costs.py") == []
