"""Тестовая тема demo (tests/unit/fixtures/topics/demo): рецепты, а не пилот — так ловится зашитый в код пилот.

Умолчания — настоящие topics/_defaults.yaml: они общие для всех тем.
"""
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULTS = ROOT / "topics" / "_defaults.yaml"
DEMO_DIR = ROOT / "tests" / "unit" / "fixtures" / "topics" / "demo"
DEMO_YAML = (DEMO_DIR / "passport.yaml").read_text(encoding="utf-8")


def write_topic(tmp_path: Path, passport_yaml: str = DEMO_YAML) -> Path:
    """Копия темы demo в tmp_path/demo с подменённым passport.yaml; возвращает каталог темы."""
    topic = tmp_path / "demo"
    shutil.copytree(DEMO_DIR, topic)
    (topic / "passport.yaml").write_text(passport_yaml, encoding="utf-8")
    return topic
