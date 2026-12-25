"""Regression tests for spoken LaTeX and the browser speech-provider boundary."""
from __future__ import annotations

import os
import re
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import renderer  # noqa: E402
from core import speech as speech_engine  # noqa: E402
from web import speech as web_speech  # noqa: E402


REPORTED = r"$$0°$$ $$n_1 \sin \theta = n_2 \sin\theta_2$$"


def test_reported_formula_is_spoken_without_tex_syntax():
    assert renderer.render_for_voice(REPORTED) == (
        "0 degrees. n 1 sin theta equals n 2 sin theta 2."
    )


def test_bare_trigonometric_names_expand_but_applied_names_do_not():
    source = r"$\cos$; $\cos\theta$; $\sin$; $\sin\theta$; $\tan$; $\tan\theta$"

    assert renderer.render_for_voice(source) == (
        "cosine; cos theta; sine; sin theta; tangent; tan theta"
    )


def test_trigonometric_identities_keep_natural_function_names_and_spacing():
    assert renderer.render_for_voice(r"$$2\sin\theta\cos\theta$$") == (
        "2 sin theta cos theta."
    )
    assert renderer.render_for_voice(r"$$\tan 2\theta/(1+\tan^2\theta)$$") == (
        "tan 2 theta divided by (1 plus tan squared theta)."
    )
    assert renderer.render_for_voice(r"$$\frac{\tan 2\theta}{1+\tan^2\theta}$$") == (
        "tan 2 theta divided by the quantity 1 plus tan squared theta."
    )


def test_trigonometric_powers_also_depend_on_an_argument():
    assert renderer.render_for_voice(r"$\cos^2$ and $\cos^2\theta$") == (
        "cosine squared and cos squared theta"
    )


def test_greek_scripts_fractions_roots_and_relations_are_spoken():
    source = r"$\alpha + x_1^2 + \sqrt[3]{y} + \frac{1}{z} \le \infty$"

    assert renderer.render_for_voice(source) == (
        "alpha plus x 1 squared plus cube root of y plus 1 divided by z "
        "less than or equal to infinity"
    )


def test_large_operator_limits_are_spoken_in_their_semantic_order():
    source = r"$\sum_{i=1}^{n} i^2 + \int_0^1 x\,dx + \lim_{x\to0} x$"

    assert renderer.render_for_voice(source) == (
        "sum from i equals 1 to n i squared plus integral from 0 to 1 x dx "
        "plus limit as x approaches 0 x"
    )


def test_multiline_display_math_gets_sentence_boundaries():
    dollars = renderer.render_for_voice("Before\n$$\nx^2+y^2\n=z^2\n$$\nAfter")
    brackets = renderer.render_for_voice("Before\n\\[\nx^2+y^2\n=z^2\n\\]\nAfter")

    assert dollars == "Before\nx squared plus y squared; equals z squared.\nAfter"
    assert brackets == dollars


def test_currency_escaped_dollars_and_inline_code_are_not_reinterpreted():
    source = r"Prices are $5 and $10; escaped \$x\$; code `$z^2$`; math $y^2$."

    assert renderer.render_for_voice(source) == (
        "Prices are $5 and $10; escaped $x$; code $z^2$; math y squared."
    )


def test_fenced_code_is_not_rewritten_as_math():
    source = "```text\n$$x^2$$\n```\n\n$y^2$"

    assert renderer.render_for_voice(source) == "$$x^2$$\n\ny squared"


def test_plain_and_malformed_text_is_not_swallowed():
    plain = "ordinary prose, [brackets], (parentheses), and $100"
    unmatched = "Unmatched $x^2 stays"

    assert renderer.render_for_voice(plain) == plain
    assert renderer.render_for_voice(unmatched) == unmatched


def test_deep_math_and_placeholder_like_input_degrade_safely():
    sources = (
        "$" + "{" * 1000 + "x" + "}" * 1000 + "$",
        "$" + r"\sqrt" * 400 + "x$",
    )

    for source in sources:
        output = renderer.render_for_voice(source)
        assert "x" in output
        assert "\x00" not in output
    assert renderer.render_for_voice("A \x00V0\x00 `$x$` B") == "A V0 $x$ B"


def test_valid_math_has_no_delimiters_commands_or_script_syntax():
    sources = (
        REPORTED,
        r"$\frac{a+b}{c+d} + \sqrt{x^2} + \theta_1 + e^{i\pi}$",
        r"$\forall x \in \mathbb{R}, x^2 \ge 0 \Rightarrow x \ge 0$",
    )

    for source in sources:
        output = renderer.render_for_voice(source)
        assert re.search(r"\$\$|\\[A-Za-z]+|[_^]", output) is None


def _prepare_with_fake_settings(monkeypatch, mode: str):
    monkeypatch.setattr(web_speech.app_config, "load_config", lambda: {})
    monkeypatch.setattr(
        web_speech.speech_engine,
        "get_speech_settings",
        lambda _config: {"mode": mode, "edge_voice": "test-voice", "routes": []},
    )


def test_cloud_provider_receives_spoken_math_not_latex(monkeypatch):
    _prepare_with_fake_settings(monkeypatch, "cloud")
    seen = []

    class FakeResponse:
        headers = {"Content-Type": "audio/mpeg"}
        closed = False

        def close(self):
            self.closed = True

    response = FakeResponse()
    opened = speech_engine.OpenedSpeech(
        response,
        {"provider_id": "test", "name": "voice", "response_format": "mp3"},
        "test-voice",
        b"audio",
    )

    def open_speech(text, _config):
        seen.append(text)
        return opened

    monkeypatch.setattr(web_speech.speech_engine, "open_speech", open_speech)
    prepared = web_speech.prepare_speech(REPORTED)
    expected = renderer.render_for_voice(REPORTED)

    assert prepared.chunks == [expected]
    assert seen == [expected]
    assert "$$" not in seen[0]
    assert "\\sin" not in seen[0]
    prepared.opened.close()
    assert response.closed is True


def test_edge_provider_receives_the_same_spoken_math(monkeypatch):
    _prepare_with_fake_settings(monkeypatch, "edge-tts")
    monkeypatch.setattr(web_speech.importlib.util, "find_spec", lambda _name: object())
    prepared = web_speech.prepare_speech(REPORTED)
    seen = []

    class FakeCommunicate:
        def __init__(self, text, voice):
            self.text = text
            seen.append((text, voice))

        async def stream(self):
            yield {"type": "audio", "data": self.text.encode()}

    monkeypatch.setitem(
        sys.modules, "edge_tts", SimpleNamespace(Communicate=FakeCommunicate)
    )
    audio = b"".join(web_speech._edge_stream(prepared.chunks, prepared.edge_voice))
    expected = renderer.render_for_voice(REPORTED)

    assert prepared.chunks == [expected]
    assert seen == [(expected, "test-voice")]
    assert audio == expected.encode()
