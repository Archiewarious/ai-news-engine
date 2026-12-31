"""Правило «есть ли на странице что показать». Без playwright: тесты
(tests/unit/test_postcard.py) подключают этот файл напрямую.

Скриншот делаем ради того, что на нём видно: таблица цифр, код, график или интерфейс, запись изменений с метками.
Сплошной текст и юридические формулировки (проспект, оговорки, условия) — никогда: мелкий серый текст в ленте
не прочитать. Числа по блоку вокруг фразы собирает STATS_JS в браузере, решает `shot_verdict` по ним.
"""
import re

LEGAL = re.compile(r"prospectus|forward-looking|registration statement|securities|all rights reserved|"
                   r"terms of (use|service)|privacy policy|cookie|disclaimer", re.I)
PROSE_MAX = 60     # слов сплошного текста в блоке: больше — снимать нечего, кроме текста
CHIPS_MIN = 3      # меток интерфейса (теги, кнопки) в записи изменений
CHIPS_PROSE = 40   # и не больше стольких слов текста рядом с ними

# Ближайший предок фразы не меньше 500×90 (запись, а не весь экран) и подъём до родителя почти той же высоты, но шире
# (колонка с датой рядом с текстом). Прямоугольник — в координатах документа.
BLOCK_JS = """el => { let e = el;
  while (e.parentElement && e.parentElement !== document.body) { const r = e.getBoundingClientRect();
    if (r.width >= 500 && r.height >= 90) break; e = e.parentElement; }
  const h = e.getBoundingClientRect().height;
  while (e.parentElement && e.parentElement !== document.body) { const r = e.parentElement.getBoundingClientRect();
    if (r.height > h * 1.1 || r.width > 1100) break; e = e.parentElement; }
  return e; }"""

# Числа по блоку: слова сплошного текста, таблицы, код, картинки и графики, «чипы» (теги, кнопки) и сам прямоугольник.
STATS_JS = """el => {
  const words = s => (s.trim().match(/\\S+/g) || []).length;
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const chip = e => { const c = getComputedStyle(e); return vis(e) && e.children.length === 0 && words(e.innerText || '') <= 4
    && (c.backgroundColor !== 'rgba(0, 0, 0, 0)') && parseFloat(c.borderTopLeftRadius) >= 3; };
  const chips = [...el.querySelectorAll('*')].filter(chip);
  const chipWords = chips.reduce((n, e) => n + words(e.innerText), 0);
  const tables = [...el.querySelectorAll('table')].filter(t => t.rows.length >= 3 && /\\d/.test(t.innerText));
  const code = [...el.querySelectorAll('pre')].filter(p => (p.innerText.match(/\\n/g) || []).length >= 2);
  const media = [...el.querySelectorAll('img, canvas, svg, video')].filter(m => { const r = m.getBoundingClientRect();
    return r.width >= 300 && r.height >= 150 && !m.closest('header, nav, footer'); });
  const text = el.innerText || '';
  const nonProse = chipWords + tables.reduce((n, t) => n + words(t.innerText), 0) + code.reduce((n, p) => n + words(p.innerText), 0);
  const r = el.getBoundingClientRect();
  return {words_prose: Math.max(words(text) - nonProse, 0), chips: chips.length, tables: tables.length,
          code: code.length, media: media.length, video: el.querySelectorAll('video').length, text: text.slice(0, 4000),
          box: {x: r.left + scrollX, y: r.top + scrollY, w: r.width, h: r.height}};
}"""


def shot_verdict(s: dict) -> tuple[bool, str]:
    """(стоит ли снимать этот блок, почему да или нет) по числам STATS_JS."""
    if LEGAL.search(s["text"]):
        return False, "в блоке юридический текст (проспект, оговорки, условия)"
    if s["words_prose"] > PROSE_MAX:
        return False, f"сплошной текст: {s['words_prose']} слов вокруг фразы"
    if s["tables"]:
        return True, f"таблица с цифрами ({s['tables']})"
    if s["code"]:
        return True, f"блок кода ({s['code']})"
    if s["media"]:
        return True, f"график, изображение или интерфейс в блоке ({s['media']})"
    if s["chips"] >= CHIPS_MIN and s["words_prose"] <= CHIPS_PROSE:
        return True, f"запись изменений с метками ({s['chips']} меток, {s['words_prose']} слов)"
    note = "видео на странице не снимается" if s["video"] else "нечего показать, кроме текста"
    return False, f"{note} ({s['words_prose']} слов, меток {s['chips']})"
