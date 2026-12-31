"""Подпись канала в посте: код ставит её один раз и снимает, когда пост возвращается автору."""
from app.pipeline.checks import split_signature, with_signature

POST = "<b>🍲 Борщ</b>\n\nТекст поста."


def test_signature_added_once():
    signed = with_signature(POST, "@demo_ru")
    assert signed.endswith("\n\n@demo_ru") and with_signature(signed, "@demo_ru") == signed
    assert split_signature(signed, "@demo_ru") == (POST, True)


def test_no_signature_on_post_or_channel():
    assert split_signature(POST, "@demo_ru") == (POST, False)
    assert split_signature(POST + "\n", None) == (POST, True) and with_signature(POST, None) == POST
