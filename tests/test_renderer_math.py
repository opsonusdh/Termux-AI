"""Regression tests for terminal Markdown math rendering."""

from __future__ import annotations

import os
import sys
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import renderer  # noqa: E402


def plain(value: str) -> str:
    return renderer.ANSI_ESCAPE.sub("", value)


def render(source: str, width: int = 100) -> str:
    with patch.object(renderer, "_term_size", return_value=(width, 24)):
        return plain(renderer.render_markdown_terminal(source, highlight_code_blocks=False))


def test_reported_bracket_display_formula_is_rendered():
    output = render(
        "\\[\n"
        "\\min\\left(10,\\;2+2(1-e^{-\\max(0,t-2)/4})\\right)\n"
        "\\]"
    )

    assert "min(10" in output
    assert "e^(-max(0,t-2)/4)" in output
    for artifact in ("\\[", "\\]", "\\min", "\\max", "\\left", "\\right", "\\;", "{", "}"):
        assert artifact not in output


def test_inline_parentheses_and_dollars():
    output = render(r"For \(x^2+\alpha\) and $y_0 \le z$, stop.")

    assert "x²+α" in output
    assert "y₀ ≤ z" in output
    assert "\\(" not in output
    assert "\\)" not in output
    assert "$" not in output


def test_display_dollars_nested_fraction_sqrt_and_greek():
    output = render(r"$$\frac{a+b}{2} \le \sqrt{x^2+\alpha}$$")

    assert "a+b" in output
    assert "≤" in output
    assert "√(x²+α)" in output
    for artifact in ("$$", "\\frac", "\\le", "\\sqrt", "\\alpha", "{", "}"):
        assert artifact not in output


def test_currency_and_escaped_dollars_are_not_math():
    output = render(r"Prices are $5 and $10; US$5 and CA$10; escaped \$x\$; math $y^2$.")

    assert "Prices are $5 and $10" in output
    assert "US$5 and CA$10" in output
    assert "escaped $x$" in output
    assert "math y²" in output


def test_math_inside_inline_code_stays_verbatim():
    output = render(r"`$x^2$` and `\(\alpha\)` but $y^2$")

    assert "`$x^2$`" in output
    assert r"`\(\alpha\)`" in output
    assert "y²" in output


def test_math_inside_fenced_code_stays_verbatim():
    source = "```text\n$$x^2$$\n\\[y^2\\]\n$z^2$ and \\(a+b\\)\n```"
    output = render(source)

    assert "$$x^2$$" in output
    assert r"\[y^2\]" in output
    assert r"$z^2$ and \(a+b\)" in output


def test_multiline_display_blocks():
    dollars = render("Before\n$$\na+b\n=c+d\n$$\nAfter")
    brackets = render("Before\n\\[\nx^2+y^2\n=z^2\n\\]\nAfter")

    for output in (dollars, brackets):
        assert "Before" in output
        assert "After" in output
        assert "$$" not in output
        assert "\\[" not in output
        assert "\\]" not in output
    assert "a+b\n" in dollars and "=c+d" in dollars
    assert "x²+y²\n" in brackets and "=z²" in brackets


def test_unmatched_and_empty_delimiters_do_not_eat_text():
    assert "Unmatched $x^2 stays" in render("Unmatched $x^2 stays")
    assert "Unmatched \\(x^2 stays" in render(r"Unmatched \(x^2 stays")
    assert "$$$$" in render("$$$$")
    assert "a $ b $ c" in render("a $ b $ c")


def test_scripts_keep_grouping_when_unicode_superscript_is_impossible():
    output = render(r"$e^{-\max(0,t-2)/4} + x^{n+1} + q^{\alpha}$")

    assert "e^(-max(0,t-2)/4)" in output
    assert "xⁿ⁺¹" in output
    assert "q^(α)" in output


def test_operator_limits_and_nested_fractions():
    output = render(r"$\sum_{i=1}^{n} i^2 + \frac{1}{1+\frac{x}{2}}$")

    assert "∑ᵢ₌₁ⁿ" in output
    assert "i²" in output
    assert "1/(1+x/2)" in output
    assert "\\frac" not in output


def test_roots_delimiters_text_and_special_letters():
    output = render(
        r"$\sqrt[3]{x+1} + \sqrt{y};\ \left\{z\right\};"
        r"\ \text{for } z>0;\ \mathbb{R};\ \Im$"
    )

    assert "∛(x+1)" in output
    assert "√y" in output
    assert "{z}" in output
    assert "for z>0" in output
    assert "ℝ" in output
    assert "ℑ" in output


def test_matrix_environment_is_linear_and_loses_no_cells():
    output = render(r"$$\begin{pmatrix}a&b\\c&d\end{pmatrix}$$")

    for cell in ("a", "b", "c", "d"):
        assert cell in output
    assert "\\begin" not in output
    assert "\\end" not in output
    assert "&" not in output


def test_math_works_in_markdown_structures():
    output = render(
        "# Heading $x^2$\n\n"
        "> quote $\\alpha$\n\n"
        "- item $y_0$\n\n"
        "| Math | Value |\n| --- | --- |\n| $z^2$ | $\\beta$ |"
    )

    for expected in ("x²", "α", "y₀", "z²", "β"):
        assert expected in output
    assert "$" not in output


def test_math_wrap_preserves_every_non_space_character():
    value = "α+β+γ+δ+ε+ζ+η+θ+abcdefghijk"
    lines = renderer._wrap_math_by_width(value, 5)

    assert all(renderer.display_width(line) <= 5 for line in lines)
    assert "".join(lines).replace(" ", "") == value.replace(" ", "")


def test_inline_math_does_not_reset_surrounding_bold_style():
    rendered = renderer.render_inline("**before $x^2$ after**")

    assert plain(rendered) == "before x² after"
    assert renderer.RESET not in renderer.render_inline_math("x^2")


def test_empty_and_plain_input_unchanged():
    assert render("") == ""
    assert render("ordinary prose, [brackets], (parentheses), and $100") == (
        "ordinary prose, [brackets], (parentheses), and $100"
    )


def test_plain_paragraph_wraps_at_terminal_width_without_losing_text():
    source = (
        "Ordinary prose wraps cleanly at the terminal width while keeping "
        "every word and punctuation mark intact."
    )

    output = render(source, width=24)
    lines = output.splitlines()

    assert len(lines) > 1
    assert all(renderer.display_width(line) <= 24 for line in lines)
    assert " ".join(output.split()) == source


def test_paragraph_wrap_hard_breaks_words_and_preserves_ansi_sequences():
    source = (
        "**bold prose** $x^2$ "
        "https://example.com/abcdefghijklmnopqrstuvwxyz0123456789 "
        "[a linked label](https://example.org) and `inline code`"
    )
    inline = renderer.render_inline(source)
    with patch.object(renderer, "_term_size", return_value=(18, 24)):
        raw = renderer.render_markdown_terminal(source, highlight_code_blocks=False)

    assert len(raw.splitlines()) > 1
    assert all(renderer.display_width(line) <= 18 for line in raw.splitlines())
    assert renderer.ANSI_ESCAPE.findall(raw) == renderer.ANSI_ESCAPE.findall(inline)
    assert "".join(plain(raw).split()) == "".join(plain(inline).split())


def test_paragraph_wrap_leaves_other_block_layouts_unchanged():
    long_text = "a deliberately long line that must not use paragraph wrapping"

    for source in (
        f"# {long_text}",
        f"> {long_text}",
        f"- {long_text}",
        f"1. {long_text}",
    ):
        assert "\n" not in render(source, width=16)

    code = render(f"```text\n{long_text}\n```", width=16)
    assert long_text in code
    assert code.count("\n") == 2


def test_untrusted_terminal_controls_are_neutralized_everywhere():
    sources = (
        "visible \x07bell",
        "\x1b]0;title\x07",
        "\x1b]0;title\x1b\\",
        "cursor\x1b[2Jclear",
        "```text\nvisible \x1b[31mred\x07\n```",
    )

    for source in sources:
        with patch.object(renderer, "_term_size", return_value=(60, 24)):
            raw = renderer.render_markdown_terminal(source, highlight_code_blocks=False)
        # Remove only the renderer's own trusted ANSI/OSC decorations.  No
        # source C0/C1 control may survive in what remains.
        undecorated = renderer.ANSI_ESCAPE.sub("", raw)
        assert renderer._TERMINAL_CONTROL_RE.search(undecorated) is None


def test_link_destinations_cannot_inject_terminal_controls():
    raw = renderer.render_inline("[label](https://example.invalid/\x1b[31m)")

    assert "\x1b[31m" not in raw
    assert "\x07" not in raw
    assert plain(raw) == "label"
    undecorated = renderer.ANSI_ESCAPE.sub("", raw)
    assert renderer._TERMINAL_CONTROL_RE.search(undecorated) is None


def test_source_cannot_forge_internal_stash_tokens():
    source = "A \x00M0\x00 \x00C1\x00 \x00L2\x00 \x00U3\x00 B"

    assert renderer.render_inline(source) == "A M0 C1 L2 U3 B"
    assert "\x00" not in render(source)


def test_deeply_nested_latex_degrades_without_recursion_errors():
    sources = (
        "$" + "{" * 1000 + "x" + "}" * 1000 + "$",
        "$" + r"\sqrt" * 400 + "x$",
    )

    for source in sources:
        output = render(source, width=40)
        assert "x" in output
        assert "\x00" not in output


def test_links_and_images_keep_balanced_parentheses_and_malformed_text():
    link = renderer.render_inline("[x](a(b(c)d)e)")
    image = renderer.render_inline("![diagram](https://example.invalid/a(b)c)")

    assert plain(link) == "x"
    assert "a(b(c)d)e" in link
    assert plain(image) == "diagram"
    assert "https://example.invalid/a(b)c" in image
    malformed = "[x](a(b)c"
    assert plain(renderer.render_inline(malformed)) == malformed


def test_many_inline_stashes_restore_completely_without_placeholder_leaks():
    output = renderer.render_inline("$x$" * 2000)

    assert output.count("x") == 2000
    assert "\x00" not in output
    assert plain(output) == "x" * 2000


def test_unmatched_nested_link_openers_stay_linear_and_verbatim():
    source = "[" * 6000 + "](x"

    assert renderer.render_inline(source) == source


def test_thought_blocks_keep_trusted_styles_without_source_control_leaks():
    with patch.object(renderer, "_term_size", return_value=(60, 24)):
        raw = renderer.render_markdown_terminal(
            "<thought>why $x^2$\x07</thought>", highlight_code_blocks=False
        )

    assert renderer.MAG in raw
    assert renderer.GRAY in raw
    assert "[35m" not in plain(raw)
    assert "[90m" not in plain(raw)
    assert "\x07" not in raw
    assert "\x00" not in raw
    assert "why $x^2$" in plain(raw)
