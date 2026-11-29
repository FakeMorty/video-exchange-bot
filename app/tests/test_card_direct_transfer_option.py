from app.i18n import language_scope
from app.config import CARD_PAYMENT_NUMBER
from app.user_handlers import _direct_card_transfer_hint


def test_card_transfer_hint_offers_direct_card_payment_with_exact_amount():
    with language_scope("ru"):
        hint = _direct_card_transfer_hint(250)

    assert CARD_PAYMENT_NUMBER.strip()
    assert "250 ₽" in hint
    assert CARD_PAYMENT_NUMBER in hint
    assert "не хотите платить по ссылке" in hint.lower()
    assert "Telegram ID" in hint


def test_card_transfer_hint_is_translated_for_supported_locales():
    for language, expected in (("en", "Don't want to pay"), ("es", "¿No quieres pagar"), ("pt", "Não quer pagar")):
        with language_scope(language):
            hint = _direct_card_transfer_hint(100)
        assert expected in hint
        assert "2200701234326400" in hint
        assert "100 ₽" in hint
