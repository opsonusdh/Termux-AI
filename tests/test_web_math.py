"""Browser Markdown math parsing and local KaTeX integration contracts."""
from __future__ import annotations

from pathlib import Path

from bs4 import BeautifulSoup

from web.rendering import render_markdown_html


ROOT = Path(__file__).resolve().parents[1]


def test_dollar_and_backslash_delimiters_become_math_placeholders():
    html = render_markdown_html(
        r"Inline \(n_1\) and $n_2$."
        "\n\n"
        r"$$\frac{\sin i}{\sin r}=\frac{n_2}{n_1}$$"
        "\n\n"
        r"\[\theta_i+\theta_r=\pi\]"
    )

    elements = BeautifulSoup(html, "html.parser").select(".math")
    assert [element.name for element in elements] == ["span", "span", "div", "div"]
    assert r"\frac{\sin i}{\sin r}" in elements[2].get_text()
    assert r"\theta_i+\theta_r=\pi" in elements[3].get_text()


def test_snell_and_wavefront_proof_source_survives_markdown():
    html = render_markdown_html(
        r"""\[
\begin{aligned}
\frac{\sin i}{\sin r}
&=\frac{BC/AC}{AD/AC}
=\frac{BC}{AD}\\
&=\frac{v_1\tau}{v_2\tau}
=\frac{v_1}{v_2}
=\frac{n_2}{n_1}.
\end{aligned}
\]"""
    )

    math = BeautifulSoup(html, "html.parser").select_one(".math")
    assert math is not None and math.name == "div"
    text = math.get_text()
    for source in (r"\begin{aligned}", r"\frac{BC/AC}{AD/AC}", r"v_1\tau", r"\end{aligned}"):
        assert source in text


def test_currency_code_and_escaped_dollars_are_not_math():
    html = render_markdown_html(
        r"Prices are $5 and $10; US$5 and CA$10; escaped \$x\$; math $y^2$."
        "\n\n" r"`$inline$` and `\(\alpha\)`" "\n\n"
        "```text\n$$x^2$$ and \\[z^2\\]\n```"
    )
    soup = BeautifulSoup(html, "html.parser")

    assert [element.get_text() for element in soup.select(".math")] == [r"\(y^2\)"]
    text = soup.get_text()
    assert "Prices are $5 and $10; US$5 and CA$10" in text
    assert "$inline$" in text and r"\(\alpha\)" in text
    code = soup.select_one("pre code").get_text()
    assert "$$x^2$$" in code
    assert r"\[z^2\]" in code


def test_math_placeholders_remain_sanitized():
    html = render_markdown_html(
        r"$<img src=x onerror=alert(1)>$ <span class=math onclick=alert(1)>bad</span>"
    )

    soup = BeautifulSoup(html, "html.parser")
    assert "<img" not in html and "<script" not in html
    assert not soup.select("[onclick], [onerror]")


def test_katex_is_local_and_wired_into_the_existing_rich_text_hook():
    static = ROOT / "web" / "static"
    assert (static / "vendor" / "katex" / "katex.min.js").is_file()
    assert (static / "vendor" / "katex" / "katex.min.css").is_file()
    assert (static / "vendor" / "katex" / "LICENSE").is_file()
    assert list((static / "vendor" / "katex" / "fonts").glob("*.woff2"))

    index = (ROOT / "web" / "templates" / "index.html").read_text()
    rich_text = (static / "js" / "rich_text.js").read_text()
    assert "vendor/katex/katex.min.js" in index
    assert "vendor/katex/katex.min.css" in index
    assert "window.katex.render(source, element" in rich_text
