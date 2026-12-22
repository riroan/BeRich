"""Figures that do not fit a phone slot are shortened, never split."""

from src.web.app import _compact_number, _fit, _rsi_text, _tone


def test_compact_number_units():
    assert _compact_number(999, "$") == "$999"
    assert _compact_number(1234, "$") == "$1.2K"
    assert _compact_number(123456, "$") == "$123.5K"
    assert _compact_number(1234567, "$") == "$1.23M"
    assert _compact_number(6703660800) == "6.70B"


def test_compact_number_steps_up_instead_of_printing_a_thousand():
    assert _compact_number(999.6, "$") == "$1.0K"
    assert _compact_number(999_400, "$") == "$999.4K"
    assert _compact_number(999_960, "$") == "$1.00M"


def test_compact_number_sign_sits_outside_the_symbol():
    assert _compact_number(-2137035.51, "$", signed=True) == "-$2.14M"
    assert _compact_number(487700, "$", signed=True) == "+$487.7K"
    assert _compact_number(487700, "$") == "$487.7K"


def test_fit_leaves_a_short_figure_alone():
    assert str(_fit("$12,345", 12345, 7, "$")) == "$12,345"


def test_fit_offers_a_compact_figure_for_phones():
    html = str(_fit("$500,000", 500000, 7, "$"))
    assert '<span class="n-full">$500,000</span>' in html
    assert '<span class="n-short">$500.0K</span>' in html


def test_fit_escapes_its_text():
    assert "<b>" not in str(_fit("<b>1</b>", None, 3))


def test_rsi_text_keeps_the_column_to_four_characters():
    assert _rsi_text(100.0) == "100"
    assert _rsi_text(99.94) == "99.9"
    assert _rsi_text(0) == "0.0"
    assert _rsi_text(None) == "-"


def test_zero_is_neither_gain_nor_loss():
    assert _tone(0) == ""
    assert _tone(0.004) == ""
    assert _tone(-0.004) == ""
    assert _tone(0.01) == "positive"
    assert _tone(-0.01) == "negative"
    assert _tone(None) == ""


def test_counts_take_the_right_noun_form():
    from src.web.app import _plural

    assert _plural(1, "symbol") == "1 symbol"
    assert _plural(22, "symbol") == "22 symbols"
    assert _plural(0, "trade") == "0 trades"
    assert _plural(1500, "trade") == "1,500 trades"
    assert _plural(None, "position") == "0 positions"
