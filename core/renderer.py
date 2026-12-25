import os
import re
import shutil
import textwrap
import unicodedata
from typing import List, Sequence, Tuple

# -----------------------------
# ANSI colour / style codes
# -----------------------------

RESET  = "\033[0m"

BOLD   = "\033[1m"
ITALIC = "\033[3m"
DIM    = "\033[2m"
UNDER  = "\033[4m"

RED    = "\033[31m"
GREEN  = "\033[32m"
YELLOW = "\033[33m"
BLUE   = "\033[34m"
MAG    = "\033[35m"
CYAN   = "\033[36m"
GRAY   = "\033[90m"

# Fine-grained attribute reset codes — used instead of RESET to preserve
# parent styles when closing a nested inline span.
COLOR_RESET = "\033[39m"   # Default foreground colour (keeps bold/italic active)
BOLD_OFF    = "\033[22m"   # Normal intensity — turns off bold and dim
ITALIC_OFF  = "\033[23m"   # Italic off
UNDER_OFF   = "\033[24m"   # Underline off
STRIKE_CODE = "\033[9m"    # Crossed-out / strikethrough ON
STRIKE_OFF  = "\033[29m"   # Crossed-out / strikethrough OFF

# -----------------------------
# Regex patterns
# -----------------------------

ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[mK]|\x1b\][^\x1b]*(?:\x1b\\|\x07)")

# Untrusted Markdown must never be able to move the cursor, ring the bell,
# change the terminal title, or forge this module's NUL-based stash tokens.
# Newlines and tabs remain layout input; CRLF/CR are normalized first.  The
# renderer adds its own trusted ANSI/OSC sequences only after this pass.
_TERMINAL_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _sanitize_terminal_text(value: str) -> str:
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    return _TERMINAL_CONTROL_RE.sub("", text)

BOLD_RE        = re.compile(r"(?<!\\)\*\*(.+?)\*\*")
ITALIC_RE      = re.compile(r"(?<!\\)(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)")
INLINE_CODE_RE = re.compile(r"(?<!\\)`([^`]+)`")
STRIKE_RE      = re.compile(r"(?<!\\)~~(.+?)~~")
IMAGE_RE       = re.compile(r"(?<!\\)!\[([^\]]*)\]\(([^)]+)\)")
LINK_RE        = re.compile(r"(?<!\\)\[([^\]]+)\]\(([^)]+)\)")
# Bare https?:// URLs — trailing sentence punctuation excluded from the match.
INLINE_URL_RE  = re.compile(r"https?://[^\s\x00<>\[\]\"']+(?<![.,;:!?])")

TABLE_SEP_CELL_RE = re.compile(r"^\s*:?-+:?\s*$")
DIVIDER_RE        = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
FENCE_RE          = re.compile(r"^\s*(`{3,}|~{3,})\s*(.*?)\s*$")
SETEXT_H1_RE      = re.compile(r"^\s*=+\s*$")
SETEXT_H2_RE      = re.compile(r"^\s*-+\s*$")
LIST_ITEM_RE      = re.compile(r"^(\s*)[-*+•]\s+(.+)$")
ORDERED_LIST_RE   = re.compile(r"^(\s*)((?:\d+|[A-Za-z]|[IVXLCDMivxlcdm]+)[.)])\s+(.+)$")
TASK_ITEM_RE      = re.compile(r"^\[([ xX])\]\s+(.+)$")
ESCAPED_MD_RE     = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|>~$])")

# Voice renderer regex
_STRIKE_RE_VOICE    = re.compile(r"~~(.+?)~~")
_IMAGE_RE_VOICE     = re.compile(r"!\[([^\]]*)\]\([^\)]*\)")
_LINK_RE_VOICE      = re.compile(r"\[([^\]]+)\]\([^\)]*\)")
_BARE_URL_RE        = re.compile(r"https?://\S+")
_TABLE_ROW_RE       = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_ROW_NOPIPE_RE = re.compile(r"^\s*[^|].*[^|]\s*$")

# -----------------------------
# Math rendering regex & constants
# -----------------------------

# Math delimiters are scanned instead of matched with one large regex.  This
# lets the renderer distinguish escaped/currency dollars and skip code spans.
MATH_COLOR = CYAN
MATH_BOLD = BOLD

# -----------------------------
# Voice renderer config
# -----------------------------

_VOICE_SHORT_LINES = 3
_VOICE_SHORT_CHARS  = 200

_CODE_PLACEHOLDER = "You can see the code in our conversation history."
_TEXT_PLACEHOLDER = "You can see the text in our conversation history."
_TABLE_PLACEHOLDER = "See the table in our conversation history."

_TEXT_FENCE_LABELS = {"text", "txt", ""}


# ============================================================
# Math Rendering (LaTeX → Unicode for terminal)
# ============================================================

# LaTeX command → Unicode mapping
_LATEX_UNICODE_MAP: dict[str, str] = {
    # Greek letters
    r"\alpha": "α", r"\beta": "β", r"\gamma": "γ", r"\delta": "δ",
    r"\epsilon": "ε", r"\varepsilon": "ε", r"\zeta": "ζ", r"\eta": "η",
    r"\theta": "θ", r"\vartheta": "ϑ", r"\iota": "ι", r"\kappa": "κ",
    r"\lambda": "λ", r"\mu": "μ", r"\nu": "ν", r"\xi": "ξ",
    r"\omicron": "ο", r"\pi": "π", r"\varpi": "ϖ", r"\rho": "ρ",
    r"\varrho": "ϱ", r"\sigma": "σ", r"\varsigma": "ς", r"\tau": "τ",
    r"\upsilon": "υ", r"\phi": "φ", r"\varphi": "φ", r"\chi": "χ",
    r"\psi": "ψ", r"\omega": "ω",
    r"\Gamma": "Γ", r"\Delta": "Δ", r"\Theta": "Θ", r"\Lambda": "Λ",
    r"\Xi": "Ξ", r"\Pi": "Π", r"\Sigma": "Σ", r"\Upsilon": "Υ",
    r"\Phi": "Φ", r"\Psi": "Ψ", r"\Omega": "Ω",

    # Binary operators & relations
    r"\pm": "±", r"\mp": "∓", r"\times": "×", r"\div": "÷",
    r"\cdot": "·", r"\ast": "∗", r"\star": "⋆", r"\circ": "∘",
    r"\bullet": "•", r"\oplus": "⊕", r"\ominus": "⊖", r"\otimes": "⊗",
    r"\oslash": "⊘", r"\odot": "⊙", r"\cap": "∩", r"\cup": "∪",
    r"\sqcap": "⊓", r"\sqcup": "⊔", r"\vee": "∨", r"\wedge": "∧",
    r"\setminus": "∖", r"\wr": "≀",

    # Relations
    r"\le": "≤", r"\leq": "≤", r"\ge": "≥", r"\geq": "≥",
    r"\ll": "≪", r"\gg": "≫", r"\prec": "≺", r"\succ": "≻",
    r"\preceq": "⪯", r"\succeq": "⪰", r"\subset": "⊂", r"\supset": "⊃",
    r"\subseteq": "⊆", r"\supseteq": "⊇", r"\sqsubset": "⊏", r"\sqsupset": "⊐",
    r"\in": "∈", r"\notin": "∉", r"\ni": "∋", r"\owns": "∋",
    r"\mid": "∣", r"\nmid": "∤", r"\parallel": "∥", r"\nparallel": "∦",
    r"\sim": "∼", r"\simeq": "≃", r"\approx": "≈", r"\cong": "≅",
    r"\equiv": "≡", r"\propto": "∝", r"\neq": "≠", r"\ne": "≠",
    r"\not\equiv": "≢", r"\models": "⊧", r"\vdash": "⊢", r"\dashv": "⊣",

    # Arrows
    r"\to": "→", r"\rightarrow": "→", r"\leftarrow": "←",
    r"\Rightarrow": "⇒", r"\Leftarrow": "⇐", r"\Leftrightarrow": "⇔",
    r"\iff": "⇔", r"\implies": "⇒", r"\impliedby": "⇐",
    r"\mapsto": "↦", r"\longmapsto": "⟼",
    r"\uparrow": "↑", r"\downarrow": "↓", r"\updownarrow": "↕",
    r"\Uparrow": "⇑", r"\Downarrow": "⇓", r"\Updownarrow": "⇕",

    # Set / logic
    r"\emptyset": "∅", r"\varnothing": "∅", r"\infty": "∞",
    r"\forall": "∀", r"\exists": "∃", r"\nexists": "∄",
    r"\neg": "¬", r"\lnot": "¬", r"\land": "∧", r"\lor": "∨",
    r"\top": "⊤", r"\bot": "⊥", r"\models": "⊧", r"\vdash": "⊢",

    # Calculus / analysis
    r"\partial": "∂", r"\nabla": "∇", r"\int": "∫", r"\oint": "∮",
    r"\iint": "∬", r"\iiint": "∭", r"\oint": "∮", r"\sum": "∑",
    r"\prod": "∏", r"\coprod": "∐", r"\lim": "lim", r"\limsup": "lim sup",
    r"\liminf": "lim inf", r"\sup": "sup", r"\inf": "inf",
    r"\max": "max", r"\min": "min", r"\det": "det", r"\deg": "deg",
    r"\log": "log", r"\ln": "ln", r"\exp": "exp", r"\sin": "sin",
    r"\cos": "cos", r"\tan": "tan", r"\cot": "cot", r"\sec": "sec",
    r"\csc": "csc", r"\arcsin": "arcsin", r"\arccos": "arccos",
    r"\arctan": "arctan", r"\sinh": "sinh", r"\cosh": "cosh",
    r"\tanh": "tanh", r"\operatorname": "",  # handled specially

    # Brackets / delimiters
    r"\langle": "⟨", r"\rangle": "⟩", r"\lceil": "⌈", r"\rceil": "⌉",
    r"\lfloor": "⌊", r"\rfloor": "⌋", r"\lbrace": "{", r"\rbrace": "}",
    r"\lbrack": "[", r"\rbrack": "]", r"\vert": "|", r"\Vert": "‖",

    # Accents (combining - handled in post-processing)
    r"\hat": "^", r"\widehat": "^", r"\tilde": "~", r"\widetilde": "~",
    r"\bar": "¯", r"\overline": "¯", r"\underline": "_",
    r"\vec": "→", r"\overrightarrow": "→", r"\overleftarrow": "←",
    r"\dot": "̇", r"\ddot": "̈", r"\dddot": "⃛", r"\ddddot": "⃜",

    # Misc symbols
    r"\cdots": "⋯", r"\ldots": "…", r"\vdots": "⋮", r"\ddots": "⋱",
    r"\pm": "±", r"\mp": "∓", r"\times": "×", r"\div": "÷",
    r"\aleph": "ℵ", r"\beth": "ℶ", r"\gimel": "ℷ", r"\daleth": "ℸ",
    r"\hbar": "ℏ", r"\hslash": "ℏ", r"\imath": "ı", r"\jmath": "ȷ",
    r"\ell": "ℓ", r"\wp": "℘", r"\Re": "ℜ", r"\Im": "ℑ",
    r"\nabla": "∇", r"\partial": "∂", r"\triangle": "△",
    r"\triangleleft": "◁", r"\triangleright": "▷",
    r"\square": "□", r"\blacksquare": "■",
    r"\diamond": "◇", r"\Diamond": "◇",
    r"\clubsuit": "♣", r"\diamondsuit": "♦",
    r"\heartsuit": "♥", r"\spadesuit": "♠",
    r"\angle": "∠", r"\measuredangle": "∡", r"\sphericalangle": "∢",
    r"\perp": "⟂", r"\parallel": "∥", r"\nparallel": "∦",
    r"\because": "∵", r"\therefore": "∴", r"\ratio": "∶",
    r"\propto": "∝", r"\sim": "∼", r"\approx": "≈",
    r"\cong": "≅", r"\simeq": "≃", r"\equiv": "≡",
    r"\neq": "≠", r"\ne": "≠", r"\le": "≤", r"\leq": "≤",
    r"\ge": "≥", r"\geq": "≥", r"\ll": "≪", r"\gg": "≫",
    r"\subset": "⊂", r"\supset": "⊃", r"\subseteq": "⊆",
    r"\supseteq": "⊇", r"\in": "∈", r"\notin": "∉",
    r"\ni": "∋", r"\owns": "∋", r"\mid": "∣", r"\nmid": "∤",
    r"\vdash": "⊢", r"\dashv": "⊣", r"\models": "⊧",
    r"\parallel": "∥", r"\nparallel": "∦",

    # Script / blackboard / fraktur (common math alphabets)
    r"\mathbb{R}": "ℝ", r"\mathbb{C}": "ℂ", r"\mathbb{N}": "ℕ",
    r"\mathbb{Z}": "ℤ", r"\mathbb{Q}": "ℚ", r"\mathbb{H}": "ℍ",
    r"\mathbb{P}": "ℙ", r"\mathbb{E}": "𝔼", r"\mathbb{F}": "𝔽",
    r"\mathcal{A}": "𝒜", r"\mathcal{B}": "ℬ", r"\mathcal{C}": "𝒞",
    r"\mathcal{D}": "𝒟", r"\mathcal{E}": "ℰ", r"\mathcal{F}": "ℱ",
    r"\mathcal{G}": "𝒢", r"\mathcal{H}": "ℋ", r"\mathcal{I}": "ℐ",
    r"\mathcal{L}": "ℒ", r"\mathcal{M}": "ℳ", r"\mathcal{N}": "𝒩",
    r"\mathcal{O}": "𝒪", r"\mathcal{P}": "𝒫", r"\mathcal{Q}": "𝒬",
    r"\mathcal{R}": "ℛ", r"\mathcal{S}": "𝒮", r"\mathcal{T}": "𝒯",
    r"\mathcal{U}": "𝒰", r"\mathcal{V}": "𝒱", r"\mathcal{W}": "𝒲",
    r"\mathcal{X}": "𝒳", r"\mathcal{Y}": "𝒴", r"\mathcal{Z}": "𝒵",
    r"\mathfrak{a}": "𝔞", r"\mathfrak{b}": "𝔟", r"\mathfrak{g}": "𝔤",
    r"\mathfrak{h}": "𝔥", r"\mathfrak{m}": "𝔪", r"\mathfrak{n}": "𝔫",
    r"\mathfrak{p}": "𝔭", r"\mathfrak{q}": "𝔮", r"\mathfrak{r}": "𝔯",
    r"\mathfrak{A}": "𝔄", r"\mathfrak{B}": "𝔅", r"\mathfrak{G}": "𝔊",
    r"\mathfrak{H}": "ℌ", r"\mathfrak{M}": "𝔐", r"\mathfrak{N}": "𝔑",
    r"\mathfrak{P}": "𝔓", r"\mathfrak{Q}": "𝔔", r"\mathfrak{R}": "ℜ",
    r"\mathfrak{X}": "𝔛", r"\mathfrak{Y}": "𝔜",

    # Spacing
    r"\,": " ", r"\;": "  ", r"\:": " ", r"\!": "",
    r"\quad": "    ", r"\qquad": "        ",
}

# Sub/superscript character maps.  A script is converted inline only when
# every character has a faithful Unicode form; otherwise explicit grouping is
# retained so e^{x/2} never becomes the misleading ex/2.
_SUBSCRIPT_MAP = str.maketrans(
    "0123456789+-=()aeioruvx",
    "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑᵢₒᵣᵤᵥₓ",
)
_SUPERSCRIPT_MAP = str.maketrans(
    "0123456789+-=()abcdefghijklmnoprstuvwxyz",
    "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻ",
)

_STYLE_ALPHABETS: dict[str, dict[str, str]] = {}
for _command, _unicode in _LATEX_UNICODE_MAP.items():
    _style_match = re.fullmatch(
        r"\\(mathbb|mathcal|mathfrak)\{([^{}])\}", _command
    )
    if _style_match:
        _STYLE_ALPHABETS.setdefault(_style_match.group(1), {})[
            _style_match.group(2)
        ] = _unicode


def _format_script(value: str, superscript: bool) -> str:
    """Return a readable script without dropping significant grouping."""
    value = value.strip()
    marker = "^" if superscript else "_"
    if not value:
        return marker
    table = _SUPERSCRIPT_MAP if superscript else _SUBSCRIPT_MAP
    if all(ord(char) in table for char in value):
        return value.translate(table)
    return f"{marker}({value})"


def _simple_math_atom(value: str) -> bool:
    return bool(re.fullmatch(r"[^\s+*/=<>≤≥,;:−-]+", value))


def _fraction_term(value: str) -> str:
    value = value.strip()
    if _simple_math_atom(value):
        return value
    if len(value) >= 2 and value[0] == "(" and value[-1] == ")":
        return value
    return f"({value})"


_MAX_LATEX_NESTING = 80


class _LatexParser:
    """Small balanced parser for presentation-oriented LaTeX math.

    It deliberately does not try to evaluate math.  It preserves the expression
    while replacing common TeX constructs with terminal-friendly Unicode.
    """

    def __init__(self, source: str):
        self.source = source
        self.pos = 0
        self.depth = 0

    def parse(self, in_group: bool = False) -> str:
        output: list[str] = []
        while self.pos < len(self.source):
            char = self.source[self.pos]
            if char == "}":
                if in_group:
                    break
                self.pos += 1
                continue
            if char == "{":
                output.append(self._braced_group())
                continue
            if char == "\\":
                output.append(self._parse_command())
                continue
            if char in "^_":
                self.pos += 1
                output.append(self._script(self._argument(), char == "^"))
                continue
            if char == "&":
                output.append(" ")
                self.pos += 1
                continue
            if char == "~":
                output.append(" ")
                self.pos += 1
                continue
            output.append(char)
            self.pos += 1
        return "".join(output)

    def _script(self, value: str, superscript: bool) -> str:
        """Format a script; speech rendering overrides this without changing display math."""
        return _format_script(value, superscript)

    def _braced_group(self) -> str:
        """Consume a braced group, degrading to raw text at the depth limit."""
        if self.depth >= _MAX_LATEX_NESTING:
            # _raw_group() scans iteratively, so adversarial nesting cannot
            # exhaust Python's call stack.  The untouched inner expression is
            # more useful than crashing or silently discarding it.
            return self._raw_group()
        self.pos += 1
        self.depth += 1
        try:
            value = self.parse(in_group=True)
        finally:
            self.depth -= 1
        if self.pos < len(self.source) and self.source[self.pos] == "}":
            self.pos += 1
        return value

    def _skip_spaces(self) -> None:
        while self.pos < len(self.source) and self.source[self.pos].isspace():
            self.pos += 1

    def _argument(self) -> str:
        self._skip_spaces()
        if self.pos >= len(self.source):
            return ""
        if self.source[self.pos] == "{":
            return self._braced_group()
        if self.source[self.pos] == "\\":
            return self._parse_command()
        value = self.source[self.pos]
        self.pos += 1
        return value

    def _raw_group(self) -> str:
        """Consume one balanced braced group without converting its contents."""
        self._skip_spaces()
        if self.pos >= len(self.source) or self.source[self.pos] != "{":
            return self._argument()
        self.pos += 1
        start = self.pos
        depth = 1
        while self.pos < len(self.source):
            char = self.source[self.pos]
            if char == "\\":
                self.pos = min(len(self.source), self.pos + 2)
                continue
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    value = self.source[start:self.pos]
                    self.pos += 1
                    return value
            self.pos += 1
        return self.source[start:]

    def _optional_index(self) -> str | None:
        self._skip_spaces()
        if self.pos >= len(self.source) or self.source[self.pos] != "[":
            return None
        self.pos += 1
        start = self.pos
        depth = 1
        while self.pos < len(self.source):
            char = self.source[self.pos]
            if char == "\\":
                self.pos = min(len(self.source), self.pos + 2)
                continue
            if char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
                if depth == 0:
                    value = self.source[start:self.pos]
                    self.pos += 1
                    return _latex_to_unicode(value)
            self.pos += 1
        return _latex_to_unicode(self.source[start:])

    def _environment(self, environment: str) -> str:
        environment = environment.strip()
        end_pattern = re.compile(
            r"\\end\s*\{\s*" + re.escape(environment) + r"\s*\}"
        )
        end_match = end_pattern.search(self.source, self.pos)
        if end_match:
            body = self.source[self.pos:end_match.start()]
            self.pos = end_match.end()
        else:
            body = self.source[self.pos:]
            self.pos = len(self.source)

        rows = body.split(r"\\")
        converted_rows = [
            [_latex_to_unicode(cell) for cell in row.split("&")]
            for row in rows
        ]
        matrix_delimiters = {
            "matrix": ("", ""),
            "pmatrix": ("(", ")"),
            "bmatrix": ("[", "]"),
            "Bmatrix": ("{", "}"),
            "vmatrix": ("|", "|"),
            "Vmatrix": ("‖", "‖"),
            "smallmatrix": ("", ""),
        }
        if environment in matrix_delimiters:
            left, right = matrix_delimiters[environment]
            body_text = "; ".join(
                ", ".join(cell for cell in row if cell) for row in converted_rows
            )
            return f"{left}{body_text}{right}"
        if environment == "cases":
            body_text = "; ".join(
                ", ".join(cell for cell in row if cell) for row in converted_rows
            )
            return "{" + body_text
        if environment in {"aligned", "align", "alignat", "gathered", "gather", "split"}:
            return "\n".join("".join(row) for row in converted_rows)
        return "\n".join(", ".join(row) for row in converted_rows)

    def _parse_command(self) -> str:
        if self.source[self.pos] == "\\":
            self.pos += 1
        if self.pos >= len(self.source):
            return "\\"

        char = self.source[self.pos]
        if char == "\\":
            self.pos += 1
            return "\n"
        if char in "{}$%#&_":
            self.pos += 1
            return char
        if char in ",;:!":
            self.pos += 1
            return "" if char == "!" else " "
        if not char.isalpha():
            self.pos += 1
            return _LATEX_UNICODE_MAP.get("\\" + char, char)

        start = self.pos
        while self.pos < len(self.source) and self.source[self.pos].isalpha():
            self.pos += 1
        name = self.source[start:self.pos]
        command = "\\" + name

        if name in {"left", "right"}:
            if self.pos < len(self.source) and self.source[self.pos] == ".":
                self.pos += 1
            return ""
        if name in {"displaystyle", "textstyle", "scriptstyle", "scriptscriptstyle", "limits", "nolimits"}:
            return ""
        if name == "begin":
            return self._environment(self._raw_group())
        if name == "end":
            self._raw_group()
            return ""
        if name in {"frac", "dfrac", "tfrac", "nicefrac"}:
            numerator = self._argument()
            denominator = self._argument()
            return f"{_fraction_term(numerator)}/{_fraction_term(denominator)}"
        if name == "sqrt":
            index = self._optional_index()
            argument = self._argument()
            value = argument if _simple_math_atom(argument) else f"({argument})"
            if index is None:
                return "√" + value
            if index == "3":
                return "∛" + value
            if index == "4":
                return "∜" + value
            return f"√[{index}]" + value
        if name == "binom":
            top = self._argument()
            bottom = self._argument()
            return f"({top} choose {bottom})"
        if name in {"text", "textrm", "textit", "textbf", "textsf", "texttt", "operatorname"}:
            if self.pos < len(self.source) and self.source[self.pos] == "*":
                self.pos += 1
            return self._argument()
        if name in {"mathrm", "mathbf", "mathit", "mathsf", "mathtt", "mathnormal", "boldsymbol", "bm"}:
            return self._argument()
        if name in _STYLE_ALPHABETS:
            argument = self._argument()
            alphabet = _STYLE_ALPHABETS[name]
            return "".join(alphabet.get(char, char) for char in argument)
        if name in {"hat", "widehat", "tilde", "widetilde", "bar", "overline", "underline", "vec", "overrightarrow", "overleftarrow", "dot", "ddot", "dddot", "ddddot"}:
            argument = self._argument()
            combining = {
                "hat": "\u0302", "widehat": "\u0302",
                "tilde": "\u0303", "widetilde": "\u0303",
                "bar": "\u0304", "overline": "\u0305", "underline": "\u0332",
                "vec": "\u20d7", "overrightarrow": "\u20d7", "overleftarrow": "\u20d6",
                "dot": "\u0307", "ddot": "\u0308", "dddot": "\u20db", "ddddot": "\u20dc",
            }[name]
            return "".join(char + combining for char in argument)
        if name == "not":
            if self.pos < len(self.source) and self.source[self.pos] == "\\":
                value = self._parse_command()
            else:
                value = self._argument()
            return {
                "=": "≠", "≡": "≢", "∈": "∉", "∋": "∌",
                "⊂": "⊄", "⊃": "⊅", "⊆": "⊈", "⊇": "⊉",
                "≈": "≉", "∼": "≁", "≅": "≇", "∣": "∤", "∥": "∦",
            }.get(value, "¬" + value)
        if name in {"hspace", "vspace", "label", "tag"}:
            self._argument()
            return ""
        if command in _LATEX_UNICODE_MAP:
            return _LATEX_UNICODE_MAP[command]
        # Unknown commands remain legible instead of taking their argument or
        # surrounding text with them.  The slash is TeX syntax, not the name.
        return name


def _latex_to_unicode(latex_str: str) -> str:
    """Convert common LaTeX math to readable Unicode without evaluating it."""
    if not latex_str:
        return ""
    source = _sanitize_terminal_text(latex_str).strip()
    try:
        rendered = _LatexParser(source).parse()
    except RecursionError:
        # Commands such as a long chain of ``\sqrt\sqrt…`` recurse without
        # braced groups.  Keep the expression legible rather than allowing
        # untrusted model output to crash the interface.
        rendered = source
    rendered = re.sub(r"[\t\r\f\v ]+", " ", rendered)
    rendered = re.sub(r" *\n *", "\n", rendered)
    return rendered.strip()


def render_inline_math(latex_str: str) -> str:
    """Render inline math without resetting a surrounding bold/italic span."""
    unicode_math = _latex_to_unicode(latex_str)
    return f"{MATH_COLOR}{unicode_math}{COLOR_RESET}"


def _wrap_math_by_width(text: str, width: int) -> List[str]:
    """Wrap math losslessly by display width, preferring operator boundaries."""
    width = max(1, width)
    if text == "":
        return [""]

    output: list[str] = []
    break_characters = " +-−=≤≥<>→←⇒⇐,;"
    for logical_line in text.split("\n"):
        remaining = logical_line
        if not remaining:
            output.append("")
            continue
        while display_width(remaining) > width:
            prefix = truncate_to_width(remaining, width)
            if not prefix:  # A narrow column cannot fit even one wide glyph.
                prefix = remaining[0]
            cut = len(prefix)
            operator = max(prefix.rfind(char) for char in break_characters)
            if operator >= max(1, cut // 2):
                cut = operator + 1
            output.append(remaining[:cut].rstrip())
            remaining = remaining[cut:].lstrip()
        output.append(remaining)
    return output or [""]


def render_display_math(latex_str: str, term_width: int) -> List[str]:
    """Render and centre display math, wrapping without discarding content."""
    unicode_math = _latex_to_unicode(latex_str)
    lines = _wrap_math_by_width(unicode_math, max(1, term_width))
    centered: list[str] = []
    for line in lines:
        padding = max(0, (term_width - display_width(line)) // 2)
        centered.append(" " * padding + f"{MATH_COLOR}{MATH_BOLD}{line}{RESET}")
    return centered


def _is_escaped(text: str, index: int) -> bool:
    backslashes = 0
    index -= 1
    while index >= 0 and text[index] == "\\":
        backslashes += 1
        index -= 1
    return backslashes % 2 == 1


def _math_span_at(text: str, start: int) -> tuple[int, str, bool] | None:
    """Return ``(end, content, display)`` for math beginning at *start*."""
    if _is_escaped(text, start):
        return None
    if text.startswith(r"\(", start):
        opener_length, closer, display = 2, r"\)", False
    elif text.startswith(r"\[", start):
        opener_length, closer, display = 2, r"\]", True
    elif text.startswith("$$", start):
        opener_length, closer, display = 2, "$$", True
    elif text.startswith("$", start):
        opener_length, closer, display = 1, "$", False
    else:
        return None

    content_start = start + opener_length
    if content_start >= len(text):
        return None
    if not display and text[content_start].isspace():
        return None

    search = content_start
    while search < len(text):
        end = text.find(closer, search)
        if end < 0:
            return None
        if _is_escaped(text, end):
            search = end + len(closer)
            continue
        # A single-dollar span closes at the first valid dollar, even when
        # the next character opens an adjacent span ("$x$$x$").  A true
        # display opener was already recognized by the "elif" above.
        content = text[content_start:end]
        if not display and "\n" in content:
            return None
        if not content.strip():
            return None
        if closer == "$":
            if end == content_start or text[end - 1].isspace():
                search = end + 1
                continue
            # Pandoc's currency guard: a dollar immediately before a digit is
            # much more likely to start a price than to close inline math.
            if end + 1 < len(text) and text[end + 1].isdigit():
                search = end + 1
                continue
            # An unescaped dollar inside the candidate content would itself
            # have closed the span; matching past it glues separate dollar
            # segments together ($5 and $10; US$5 ... must never be math).
            if any(
                not _is_escaped(text, pos)
                for pos in range(content_start, end)
                if text[pos] == "$"
            ):
                search = end + 1
                continue
        return end + len(closer), content, display
    return None


def _stash_inline_math(text: str) -> tuple[str, list[str]]:
    """Stash math spans, leaving malformed and escaped delimiters untouched."""
    output: list[str] = []
    stash: list[str] = []
    index = 0
    while index < len(text):
        span = _math_span_at(text, index)
        if span is None:
            # An unmatched opener is stashed verbatim so the later escape
            # pass cannot eat its backslash: a model writing "\(" meant
            # math that never closed, and "(\" would hide the intent.
            opener = next(
                (
                    candidate
                    for candidate in (r"\(", r"\[", "$$", "$")
                    if text.startswith(candidate, index)
                    and not _is_escaped(text, index)
                ),
                None,
            )
            if opener is None:
                output.append(text[index])
                index += 1
            else:
                stash.append(opener)
                output.append(f"\x00M{len(stash) - 1}\x00")
                index += len(opener)
            continue
        end, content, _ = span
        token = f"\x00M{len(stash)}\x00"
        stash.append(render_inline_math(content))
        output.append(token)
        index = end
    return "".join(output), stash


def _display_math_block(lines: Sequence[str], start: int) -> tuple[str, int] | None:
    """Read a standalone display block and return its content and next line."""
    first = lines[start].lstrip()
    remaining = "\n".join([first, *lines[start + 1:]])
    span = _math_span_at(remaining, 0)
    if span is None:
        return None
    end, content, display = span
    if not display:
        return None
    same_line_tail = remaining[end:].split("\n", 1)[0]
    if same_line_tail.strip():
        return None
    consumed_newlines = remaining[:end].count("\n")
    return content, start + consumed_newlines + 1


# ============================================================
# Syntax Highlighting (Pygments)
# ============================================================

# Cache pygments imports and formatters for performance
_pygments_available = None
_pygments_lexers = {}
_pygments_formatters = {}

def _get_pygments():
    """Lazy-load pygments modules."""
    global _pygments_available
    if _pygments_available is not None:
        return _pygments_available
    
    try:
        from pygments import highlight
        from pygments.lexers import get_lexer_by_name, guess_lexer, TextLexer
        from pygments.formatters import Terminal256Formatter
        from pygments.styles import get_style_by_name
        from pygments.util import ClassNotFound
        
        _pygments_available = {
            'highlight': highlight,
            'get_lexer_by_name': get_lexer_by_name,
            'guess_lexer': guess_lexer,
            'TextLexer': TextLexer,
            'Terminal256Formatter': Terminal256Formatter,
            'get_style_by_name': get_style_by_name,
            'ClassNotFound': ClassNotFound,
        }
        return _pygments_available
    except ImportError:
        _pygments_available = False
        return False


def _get_lexer(lang: str):
    """Get pygments lexer for language, with fallback."""
    pyg = _get_pygments()
    if not pyg:
        return None
    
    lang = (lang or "").strip().lower()
    if not lang:
        return pyg['TextLexer'](stripnl=False, ensurenl=False)

    # Check cache
    if lang in _pygments_lexers:
        return _pygments_lexers[lang]

    # Common language aliases
    aliases = {
        'py': 'python',
        'py3': 'python',
        'js': 'javascript',
        'ts': 'typescript',
        'sh': 'bash',
        'shell': 'bash',
        'yml': 'yaml',
        'md': 'markdown',
        'rs': 'rust',
        'go': 'golang',
        'cpp': 'cpp',
        'c++': 'cpp',
        'cs': 'csharp',
        'rb': 'ruby',
        'pl': 'perl',
        'pm': 'perl',
    }

    lexer_name = aliases.get(lang, lang)

    try:
        lexer = pyg['get_lexer_by_name'](lexer_name, stripnl=False, ensurenl=False)
        _pygments_lexers[lang] = lexer
        return lexer
    except pyg['ClassNotFound']:
        try:
            # Try guessing
            lexer = pyg['guess_lexer'](f"# {lexer_name}\n", stripnl=False, ensurenl=False)
            _pygments_lexers[lang] = lexer
            return lexer
        except Exception:
            pass

    # Fallback to text lexer
    return pyg['TextLexer'](stripnl=False, ensurenl=False)


def _get_formatter(style: str = 'monokai'):
    """Get cached Terminal256Formatter."""
    if style not in _pygments_formatters:
        pyg = _get_pygments()
        if not pyg:
            return None
        try:
            _pygments_formatters[style] = pyg['Terminal256Formatter'](style=style)
        except Exception:
            _pygments_formatters[style] = pyg['Terminal256Formatter'](style='monokai')
    return _pygments_formatters[style]


def highlight_code(code: str, lang: str = '', style: str = 'monokai') -> str:
    """
    Highlight code using pygments.
    Returns ANSI-colored code string.
    """
    code = _sanitize_terminal_text(code)
    pyg = _get_pygments()
    if not pyg:
        return code

    try:
        lexer = _get_lexer(lang)
        formatter = _get_formatter(style)
        if not formatter:
            return code

        highlighted = pyg['highlight'](code, lexer, formatter)
        # Preserve leading and trailing blank lines 1:1 with the input; only
        # drop a single trailing newline if Pygments added one that wasn't there.
        if not code.endswith('\n') and highlighted.endswith('\n'):
            highlighted = highlighted[:-1]
        return highlighted
    except Exception:
        return code


# ============================================================
# Language detection
# ============================================================

#: File extension → pygments lexer name.  This is how a file's *own* contents
#: are highlighted: the extension of the file that was read or written decides
#: the lexer, instead of guessing from the text.
_EXTENSION_LANGUAGES: dict[str, str] = {
    ".py": "python", ".pyi": "python", ".pyw": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript",
    ".json": "json", ".jsonc": "json",
    ".sh": "bash", ".bash": "bash", ".zsh": "bash", ".ksh": "bash",
    ".yaml": "yaml", ".yml": "yaml", ".toml": "toml",
    ".ini": "ini", ".cfg": "ini", ".conf": "ini",
    ".html": "html", ".htm": "html", ".xml": "xml", ".css": "css",
    ".scss": "scss", ".sass": "sass", ".less": "less",
    ".md": "markdown", ".markdown": "markdown", ".rst": "rst",
    ".txt": "text", ".log": "text", ".csv": "csv", ".tsv": "csv",
    ".sql": "sql", ".php": "php", ".rb": "ruby", ".java": "java",
    ".kt": "kotlin", ".kts": "kotlin", ".swift": "swift", ".scala": "scala",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp",
    ".hpp": "cpp", ".hh": "cpp", ".cs": "csharp", ".go": "go", ".rs": "rust",
    ".dart": "dart", ".lua": "lua", ".pl": "perl", ".pm": "perl",
    ".r": "r", ".ps1": "powershell", ".bat": "batch", ".cmd": "batch",
    ".diff": "diff", ".patch": "diff", ".vue": "vue", ".svelte": "svelte",
    ".graphql": "graphql", ".gql": "graphql", ".proto": "protobuf",
    ".tf": "terraform", ".mk": "makefile", ".cmake": "cmake",
}

#: Extension-less files that are still worth a lexer of their own.
_FILENAME_LANGUAGES: dict[str, str] = {
    "makefile": "makefile", "gnumakefile": "makefile",
    "dockerfile": "docker", "containerfile": "docker",
    "cmakelists.txt": "cmake",
    ".bashrc": "bash", ".bash_profile": "bash", ".zshrc": "bash",
    ".profile": "bash", ".env": "bash",
}


def language_for_path(path: str) -> str:
    """Return the pygments language name for *path*.

    The extension of the file decides the lexer; a handful of well-known
    extension-less files (Makefile, Dockerfile, .bashrc) are recognised by
    name.  An unknown path returns ``""`` — the highlighter then renders the
    text plainly instead of guessing wrong.
    """
    if not path:
        return ""
    name = os.path.basename(str(path).strip().rstrip("/\\"))
    if not name:
        return ""
    lowered = name.lower()
    if lowered in _FILENAME_LANGUAGES:
        return _FILENAME_LANGUAGES[lowered]
    ext = os.path.splitext(lowered)[1]
    return _EXTENSION_LANGUAGES.get(ext, "")


def highlight_lines(code: str, lang: str = "") -> List[str]:
    """Highlight *code* and return it as a list of ANSI-coloured lines.

    The line count matches the input — Pygments neither merges nor splits
    lines — so a caller can zip the result with its own per-line metadata.
    """
    if not code:
        return []
    return highlight_code(code, lang).split("\n")


# ============================================================
# Width helpers
# ============================================================

def term_size() -> Tuple[int, int]:
    """Current terminal size as ``(columns, rows)``, with an 80x24 fallback.

    Public so the terminal-chrome layer (``core/ui.py``) can size its panels
    and banners against the same source of truth the markdown renderer uses.
    """
    return shutil.get_terminal_size((80, 24))


def _term_size() -> Tuple[int, int]:
    return term_size()


def visible_len(s: str) -> int:
    """Length after removing ANSI escape sequences."""
    return len(ANSI_ESCAPE.sub("", s))


def display_width(s: str) -> int:
    """
    Best-effort display width.
    Uses wcwidth if available, otherwise falls back to visible_len().
    """
    try:
        from wcwidth import wcswidth  # type: ignore
        width = wcswidth(ANSI_ESCAPE.sub("", s))
        return max(0, width) if width is not None else visible_len(s)
    except Exception:
        return visible_len(s)


def truncate_to_width(text: str, width: int) -> str:
    """Truncate text to a given display width."""
    if width <= 0:
        return ""
    try:
        from wcwidth import wcwidth  # type: ignore
        out = []
        used = 0
        for ch in text:
            w = wcwidth(ch)
            if w is None:
                w = 1
            if used + w > width:
                break
            out.append(ch)
            used += w
        return "".join(out)
    except Exception:
        return text[:width]


def truncate_with_ellipsis(text: str, width: int) -> str:
    """Truncate text to width, reserving room for an ASCII ellipsis."""
    if display_width(text) <= width:
        return text
    if width <= 3:
        return truncate_to_width(text, width)
    return truncate_to_width(text, width - 3).rstrip() + "..."


def _plain_for_measurement(text: str) -> str:
    """
    Remove markdown markers for width measurement.
    Not a full parser, but enough to keep layout sane.
    """
    text = LINK_RE.sub(r"\1", text)
    text = STRIKE_RE.sub(r"\1", text)
    text = INLINE_CODE_RE.sub(r"\1", text)
    text = BOLD_RE.sub(r"\1", text)
    text = ITALIC_RE.sub(r"\1", text)
    return text


def _visible_measure(text: str) -> int:
    return display_width(text)


def make_divider(term_width: int) -> str:
    term_width = max(1, term_width)

    line_len = max(1, int(term_width * 0.8))
    line_len = min(line_len, term_width)

    padding = max(0, (term_width - line_len) // 2)

    return (
        " " * padding +
        "─" * line_len +
        " " * (term_width - padding - line_len)
    )

# ============================================================
# Inline rendering
# ============================================================

def _stash(pattern: re.Pattern, text: str, formatter, prefix: str = "") -> tuple:
    """Replace all *pattern* matches with opaque placeholder tokens.

    *prefix* disambiguates tokens from different stash passes so they never
    collide when multiple stashes are active simultaneously (e.g. code, link,
    and URL stashes all live in the same text at the same time).
    """
    stash: list[str] = []

    def repl(match):
        token = f"\x00{prefix}{len(stash)}\x00"
        stash.append(formatter(match))
        return token

    return pattern.sub(repl, text), stash


def _restore_stash(text: str, stash: Sequence[str], prefix: str = "") -> str:
    """Restore one stash in a single pass, without token-replacement cascades."""
    if not stash:
        return text
    token_re = re.compile(r"\x00" + re.escape(prefix) + r"([0-9]+)\x00")

    def repl(match: re.Match) -> str:
        index = int(match.group(1))
        return stash[index] if index < len(stash) else match.group(0)

    return token_re.sub(repl, text)


def _apply_emphasis(text: str) -> str:
    """Resolve bold and italic markers using targeted off-codes instead of
    RESET, so parent styles survive when a nested span closes.

    Correctly handled cases:
        **bold *italic* still bold**    → bold / bold+italic / bold
        *italic **bold** still italic*  → italic / italic+bold / italic
        ***triple*** → bold+italic together
    """
    if not text:
        return text

    # Combined strong+emphasis — must run first so *** isn't split into ** + *
    text = re.sub(
        r"(?<!\\)\*\*\*(.+?)\*\*\*",
        lambda m: f"{BOLD}{ITALIC}{m.group(1)}{ITALIC_OFF}{BOLD_OFF}",
        text,
    )

    # Iterate until stable: each pass resolves one additional nesting level.
    prev = None
    while prev != text:
        prev = text
        text = BOLD_RE.sub(lambda m: f"{BOLD}{m.group(1)}{BOLD_OFF}", text)
        text = ITALIC_RE.sub(lambda m: f"{ITALIC}{m.group(1)}{ITALIC_OFF}", text)

    return text


def _osc8_link(url: str, text: str) -> str:
    """Wrap *text* in an OSC 8 terminal hyperlink pointing at *url*.

    Supported by most modern terminals (kitty, WezTerm, iTerm2, Windows
    Terminal, GNOME Terminal ≥ 3.26, Termux with its VTE backend, etc.).
    Falls back gracefully in terminals that do not support OSC 8 — only the
    plain styled text is shown, without the click handler.

    Wire format:
        ESC ] 8 ; params ; uri  ST  <visible text>  ESC ] 8 ; ;  ST
    where ST is the String Terminator  ESC \\ (\\033\\\\).

    Usage:
        _osc8_link("https://google.com", "\\033[4;34mhttps://google.com\\033[0m")
        _osc8_link("https://example.com", "Example Site")
    """
    safe_url = _sanitize_terminal_text(url).replace("\n", "").replace("\t", "")
    return f"\033]8;;{safe_url}\033\\{text}\033]8;;\033\\"


def _delimiter_pairs(text: str, opener: str, closer: str) -> dict[int, int]:
    """Return balanced, unescaped delimiter offsets in one linear scan."""
    pairs: dict[int, int] = {}
    stack: list[int] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            index += 2
            continue
        if char == opener:
            stack.append(index)
        elif char == closer and stack:
            pairs[stack.pop()] = index
        index += 1
    return pairs


def _markdown_link_at(
    text: str,
    start: int,
    bracket_pairs: dict[int, int] | None = None,
    paren_pairs: dict[int, int] | None = None,
) -> tuple[int, str, str, bool] | None:
    """Parse one inline link/image with balanced labels and destinations."""
    image = text.startswith("![", start)
    if not image and not text.startswith("[", start):
        return None
    if _is_escaped(text, start):
        return None

    if bracket_pairs is None:
        bracket_pairs = _delimiter_pairs(text, "[", "]")
    if paren_pairs is None:
        paren_pairs = _delimiter_pairs(text, "(", ")")

    label_open = start + 1 if image else start
    label_end = bracket_pairs.get(label_open)
    if label_end is None or not text.startswith("](", label_end):
        return None
    destination_open = label_end + 1
    destination_end = paren_pairs.get(destination_open)
    if destination_end is None:
        return None
    return (
        destination_end + 1,
        text[label_open + 1:label_end],
        text[destination_open + 1:destination_end],
        image,
    )


def _stash_markdown_links(text: str, image: bool) -> tuple[str, list[str]]:
    """Stash links without truncating nested parentheses or malformed input."""
    if ("![" if image else "[") not in text:
        return text, []
    bracket_pairs = _delimiter_pairs(text, "[", "]")
    paren_pairs = _delimiter_pairs(text, "(", ")")
    output: list[str] = []
    stash: list[str] = []
    prefix = "I" if image else "L"
    index = 0
    while index < len(text):
        candidate = text.startswith("![", index) if image else text.startswith("[", index)
        parsed = (
            _markdown_link_at(text, index, bracket_pairs, paren_pairs)
            if candidate else None
        )
        if parsed is None or parsed[3] != image:
            output.append(text[index])
            index += 1
            continue
        end, label, destination, _ = parsed
        if image:
            value = _osc8_link(
                destination,
                f"{MAG}{UNDER}{label.strip() or 'image'}{UNDER_OFF}{COLOR_RESET}",
            )
        else:
            value = _osc8_link(
                destination,
                f"{UNDER}{BLUE}{label}{UNDER_OFF}{COLOR_RESET}",
            )
        stash.append(value)
        output.append(f"\x00{prefix}{len(stash) - 1}\x00")
        index = end
    return "".join(output), stash

def render_inline(text: str) -> str:
    """Apply inline markdown formatting for terminal output.

    Architecture — five-stash pipeline:
      M (math)  — inline math $...$ and \\(...)\\), rendered to Unicode.
      C (code)  — backtick spans, stashed verbatim before any processing.
      I (image) — ``![alt](url)`` turned into a linked image label.
      L (link)  — ``[display](url)`` turned into an OSC 8 hyperlink.
      U (url)   — bare ``https?://`` URLs turned into OSC 8 hyperlinks.

    Each stash uses a distinct single-letter prefix so their placeholder
    tokens (``\\x00M0\\x00``, ``\\x00C0\\x00``, ``\\x00L0\\x00``, ``\\x00U0\\x00``, …) never
    collide, fixing the original single-namespace collision bug.

    Nesting — bold / italic close with targeted off-codes (\\033[22m /
    \\033[23m) instead of a global RESET, so a nested span does not kill its
    parent style when it closes:

        **outer *inner* still outer**  →  bold  bold+italic  bold

    Strikethrough uses actual ANSI crossed-out (\\033[9m / \\033[29m) plus
    GRAY colour, avoiding the DIM-vs-bold intensity conflict of the old code.
    """
    if not text:
        return ""
    text = _sanitize_terminal_text(text)
    if not text:
        return ""

    # ── 0. Code spans — literal; stash before math so `$x$` in code stays literal ───
    text, code_stash = _stash(
        INLINE_CODE_RE,
        text,
        lambda m: f"{YELLOW}`{m.group(1)}`{COLOR_RESET}",
        prefix="C",
    )

    # ── 1. Inline math $...$ and \(...\) — render to Unicode ────────────────
    text, math_stash = _stash_inline_math(text)

    # ── 2. Markdown images ![alt](url) → compact linked image label ────────
    text, image_stash = _stash_markdown_links(text, image=True)

    # ── 3. Markdown links [display](url) → pretty name + OSC 8 hyperlink ───
    text, link_stash = _stash_markdown_links(text, image=False)

    # ── 4. Bare https?:// URLs not already covered by a link stash ──────────
    text, url_stash = _stash(
        INLINE_URL_RE,
        text,
        lambda m: _osc8_link(
            m.group(0),
            f"{UNDER}{BLUE}{m.group(0)}{UNDER_OFF}{COLOR_RESET}",
        ),
        prefix="U",
    )

    # ── 5. Remaining inline styles — targeted off-codes, not global RESET ───
    text = STRIKE_RE.sub(
        lambda m: f"{GRAY}{STRIKE_CODE}{m.group(1)}{STRIKE_OFF}{COLOR_RESET}",
        text,
    )
    text = _apply_emphasis(text)
    text = ESCAPED_MD_RE.sub(r"\1", text)

    # ── 6. Restore all stashes in reverse stash order ───────────────────────
    text = _restore_stash(text, url_stash,  prefix="U")
    text = _restore_stash(text, link_stash, prefix="L")
    text = _restore_stash(text, image_stash, prefix="I")
    text = _restore_stash(text, math_stash, prefix="M")
    text = _restore_stash(text, code_stash, prefix="C")

    return text


# ============================================================
# Table helpers
# ============================================================

def split_md_table_row(line: str) -> List[str]:
    """Split a markdown table row on unescaped pipes."""
    s = line.strip()
    has_outer_pipes = s.startswith("|") and s.endswith("|")
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]

    cells = []
    cur = []
    escaped = False

    for ch in s:
        if escaped:
            # Keep the escape pair verbatim; render_inline's escape pass
            # un-escapes it (so \| becomes a literal pipe in the cell).
            cur.append("\\")
            cur.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "|":
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)

    if escaped:
        cur.append("\\")
    cells.append("".join(cur).strip())

    # For no-outer-pipe tables, preserve the split only if it actually looks tabular.
    if not has_outer_pipes and len(cells) < 2:
        return [line.rstrip()]

    return cells


def is_table_separator_row(cells: Sequence[str]) -> bool:
    return len(cells) >= 2 and all(TABLE_SEP_CELL_RE.match(cell or "") for cell in cells)


def _is_table_block_start(lines: Sequence[str], i: int) -> bool:
    """
    Detect:
    1) standard pipe tables
    2) no-outer-pipe tables

    Requires a separator row directly after the header row.
    """
    if i + 1 >= len(lines):
        return False

    row1 = split_md_table_row(lines[i])
    row2 = split_md_table_row(lines[i + 1])

    if not is_table_separator_row(row2):
        return False

    return len(row1) >= 2 and len(row1) == len(row2)


def _table_row_looks_valid(row: Sequence[str]) -> bool:
    return len(row) >= 2


def _wrap_plain_by_width(text: str, width: int) -> List[str]:
    """
    Wrap plain text by display width.
    This is used for tables after markdown markers have been stripped for layout.
    """
    width = max(1, width)
    if not text:
        return [""]

    words = text.split()
    if not words:
        return [""]

    lines: List[str] = []
    cur = ""

    def cur_w(s: str) -> int:
        return display_width(s)

    for word in words:
        candidate = word if not cur else f"{cur} {word}"
        if cur_w(candidate) <= width:
            cur = candidate
            continue

        if cur:
            lines.append(cur)
            cur = ""

        # Word itself too long, break hard by display width.
        if cur_w(word) <= width:
            cur = word
        else:
            chunk = ""
            for ch in word:
                if cur_w(chunk + ch) <= width:
                    chunk += ch
                else:
                    if chunk:
                        lines.append(chunk)
                    chunk = ch
            cur = chunk

    if cur:
        lines.append(cur)

    return lines or [""]


def _wrap_rendered_by_width(text: str, width: int) -> List[str]:
    """Word-wrap rendered prose without splitting ANSI control sequences.

    Inline Markdown has already been rendered when this helper runs, so layout
    is based on terminal display width rather than Markdown or LaTeX source
    length.  Words wider than the column are hard-broken without losing text.
    """
    width = max(1, width)
    if not text or display_width(text) <= width:
        return [text]

    lines: List[str] = []
    current = ""

    for word in re.findall(r"\S+", text):
        candidate = word if not current else f"{current} {word}"
        if display_width(candidate) <= width:
            current = candidate
            continue

        if current:
            lines.append(current)
            current = ""

        if display_width(word) <= width:
            current = word
            continue

        # Hard-break an over-long word.  Escape sequences are appended whole
        # and contribute zero columns; visible characters never get discarded.
        chunk = ""
        chunk_width = 0
        index = 0
        while index < len(word):
            escape = ANSI_ESCAPE.match(word, index)
            if escape:
                chunk += escape.group(0)
                index = escape.end()
                continue

            char = word[index]
            char_width = display_width(char)
            if chunk_width and chunk_width + char_width > width:
                lines.append(chunk)
                chunk = ""
                chunk_width = 0
                continue

            chunk += char
            chunk_width += char_width
            index += 1

        current = chunk

    if current:
        lines.append(current)

    return lines or [""]


def pad_ansi_string(s: str, width: int, align: str = "left") -> str:
    """Pad a string containing ANSI escape codes to a visible width."""
    vis_len = display_width(s)
    if vis_len >= width:
        return s

    needed = width - vis_len
    if align == "center":
        left = needed // 2
        right = needed - left
        return " " * left + s + " " * right
    if align == "right":
        return " " * needed + s
    return s + " " * needed


def make_border(col_widths: Sequence[int], left: str, mid: str, right: str, line_char: str = "─") -> str:
    parts = [line_char * (w + 2) for w in col_widths]
    return f"{left}{mid.join(parts)}{right}"


def fit_column_widths(max_widths: Sequence[int], term_width: int, min_col_width: int = 3) -> List[int]:
    """
    Fit columns into terminal width.
    Keeps things sane in narrow terminals instead of pretending every terminal is a cathedral.
    """
    num_cols = len(max_widths)
    if num_cols == 0:
        return []

    overhead = 3 * num_cols + 1  # borders + padding + separators
    available = max(1, term_width - overhead)

    widths = [max(min_col_width, w) for w in max_widths]
    total = sum(widths)

    if total > available:
        excess = total - available
        while excess > 0:
            shrinkable = [i for i, w in enumerate(widths) if w > min_col_width]
            if not shrinkable:
                break
            i = max(shrinkable, key=lambda idx: widths[idx])
            widths[i] -= 1
            excess -= 1
    elif total < available:
        extra = available - total
        i = 0
        while extra > 0 and num_cols > 0:
            widths[i % num_cols] += 1
            extra -= 1
            i += 1

    return widths


def _code_block_frame(code_lines: Sequence[str], lang_str: str, term_width: int) -> List[str]:
    """Draw the open-right gutter box around *code_lines*.

    The lines are taken as they are — highlighted or not.  Splitting the frame
    out of the highlighter lets a caller colour the code first (the file
    reader strips the ``12| `` line-number prefixes before the lexer sees the
    source) and still get exactly the same box.
    """
    clean_lang = (lang_str or "").strip()

    max_line_width = max((display_width(x) for x in code_lines), default=20)

    # Compute header/footer width bounded by terminal size
    max_bar_width = max(10, term_width - 2)
    bar_width = max(20, min(max_bar_width, max_line_width + 4))

    label_part = f" {clean_lang} " if clean_lang else ""
    remaining_dashes = max(2, bar_width - display_width(label_part) - 3)

    top = f"{GRAY}╭──{CYAN}{label_part}{GRAY}{'─' * remaining_dashes}{RESET}"
    bottom = f"{GRAY}╰{'─' * bar_width}{RESET}"

    rendered = [top]
    for code_line in code_lines:
        rendered.append(f"{GRAY}│{RESET} {code_line}")
    rendered.append(bottom)
    return rendered


def _render_code_block(code_lines: Sequence[str], lang_str: str, term_width: int, highlight: bool = True) -> List[str]:
    """
    Render a fenced code block using a modern CLI open-right gutter style.
    Anchored with top (╭── lang ──) and bottom (╰──) borders with a left accent bar (│ ),
    allowing clean line rendering without rigid right-border clipping or double-box distortion.

    Now supports syntax highlighting via pygments when available.
    """
    clean_lang = (lang_str or "").strip()
    code_text = "\n".join(code_lines)

    # Apply syntax highlighting if enabled and pygments available
    if highlight:
        highlighted = highlight_code(code_text, clean_lang)
        if highlighted != code_text:
            code_lines = highlighted.split('\n')

    return _code_block_frame(code_lines, clean_lang, term_width)


def render_code_snippet(code: str, lang: str = "", term_width: int | None = None) -> List[str]:
    """Render a standalone code snippet the way the markdown renderer draws a
    fenced code block: syntax-highlighted, inside the open-right gutter box,
    labelled with the language.

    This is the display path used by the tool viewer and by the permission
    prompt, so a shell command or a file's contents look the same wherever
    they are shown.
    """
    if code is None:
        return []
    text = str(code)
    if not text.strip():
        return []
    width = term_width if term_width else term_size()[0]
    return _render_code_block(text.split("\n"), (lang or "").strip(), width, highlight=True)


def render_code_block_lines(lines: Sequence[str], lang: str = "", term_width: int | None = None) -> List[str]:
    """Frame *already highlighted* lines in the same gutter box.

    Used when the caller has to transform the code before it is coloured — the
    file reader strips the ``12| `` line-number prefixes so the lexer sees the
    real source, and puts them back afterwards.
    """
    width = term_width if term_width else term_size()[0]
    return _code_block_frame(list(lines), (lang or "").strip(), width)


def render_tool_code(code: str, lang: str = "") -> List[str]:
    """Highlight *code* for the tool viewer — the colour, but no frame.

    The gutter frame (``╭── lang ──`` … ``╰──``) belongs to the *markdown*
    renderer: there a fenced code block is a self-contained object, and the
    frame tells the reader where it starts and ends.

    In the tool viewer the code is part of the running transcript — a command
    between ``[EXEC]`` and ``[OUTPUT]``, a file's source under
    ``[READING FILE]`` — and a frame around every single one of them is
    noise: it repeats on every call and it hides the indentation the
    highlighter is trying to show.  So the tool viewer gets the colour and
    not the box.

    ``render_code_snippet`` / ``render_code_block_lines`` stay as they are:
    they are the markdown path.
    """
    if code is None:
        return []
    text = str(code)
    if not text.strip():
        return []
    return highlight_lines(text, lang)


def render_table(raw_rows: List[List[str]], term_width: int, header_color: str = BOLD + CYAN, border_color: str = GRAY) -> str:
    """Render a markdown table cleanly in the terminal."""
    if not raw_rows:
        return ""

    num_cols = max(len(row) for row in raw_rows)
    if num_cols == 0:
        return ""

    rows = [row[:] + [""] * (num_cols - len(row)) for row in raw_rows]

    has_header = False
    alignments = ["left"] * num_cols

    if len(rows) >= 2 and is_table_separator_row(rows[1]) and len(rows[0]) == len(rows[1]):
        has_header = True
        for i, cell in enumerate(rows[1]):
            c = cell.strip()
            if c.startswith(":") and c.endswith(":"):
                alignments[i] = "center"
            elif c.endswith(":"):
                alignments[i] = "right"
            else:
                alignments[i] = "left"

    headers = rows[0] if has_header else None
    data_rows = rows[2:] if has_header else rows

    # Measure visible content width.
    max_widths = [0] * num_cols
    content_rows = data_rows + ([headers] if headers else [])
    for row in content_rows:
        for i, cell in enumerate(row):
            plain = _plain_for_measurement(cell)
            cell_width = max((display_width(part) for part in plain.splitlines()), default=0)
            max_widths[i] = max(max_widths[i], cell_width)

    # Tiny terminal fallback: stacked layout.
    overhead = 3 * num_cols + 1
    if term_width < 30 or term_width - overhead < num_cols * 3:
        lines = []
        if headers:
            for r_idx, row in enumerate(data_rows):
                if r_idx > 0:
                    lines.append(f"{border_color}{'-' * max(5, min(term_width, 20))}{RESET}")
                for c_idx, cell in enumerate(row):
                    label = render_inline(headers[c_idx])
                    value = render_inline(cell)
                    lines.append(f"{header_color}{label}{RESET}: {value}")
        else:
            for row in data_rows:
                for c_idx, cell in enumerate(row):
                    lines.append(f"{CYAN}{c_idx + 1}.{RESET} {render_inline(cell)}")
                lines.append("")
        return "\n".join(line.rstrip() for line in lines).rstrip()

    col_widths = fit_column_widths(max_widths, term_width, min_col_width=3)
    output = [f"{border_color}{make_border(col_widths, '┌', '┬', '┐')}{RESET}"]

    def format_row(cells: Sequence[str], is_header: bool = False) -> str:
        # Render each cell after measuring/wrapping by plain text.
        wrapped_cells: List[List[str]] = []
        for cell, width in zip(cells, col_widths):
            plain = _plain_for_measurement(cell)
            wrapped_plain = _wrap_plain_by_width(plain, width)
            wrapped_cells.append(wrapped_plain)

        line_count = max((len(w) for w in wrapped_cells), default=1)
        row_lines = []

        for line_idx in range(line_count):
            parts = []
            for col_idx, width in enumerate(col_widths):
                cell_lines = wrapped_cells[col_idx]
                raw_text = cell_lines[line_idx] if line_idx < len(cell_lines) else ""
                formatted = render_inline(raw_text)
                if is_header:
                    formatted = f"{header_color}{formatted}{RESET}"
                padded = pad_ansi_string(formatted, width, alignments[col_idx])
                parts.append(f" {padded} ")

            sep = f"{border_color}│{RESET}"
            row_lines.append(f"{border_color}│{RESET}{sep.join(parts)}{border_color}│{RESET}")

        return "\n".join(row_lines)

    if headers is not None:
        output.append(format_row(headers, is_header=True))
        output.append(f"{border_color}{make_border(col_widths, '├', '┼', '┤')}{RESET}")

    for row in data_rows:
        output.append(format_row(row, is_header=False))

    output.append(f"{border_color}{make_border(col_widths, '└', '┴', '┘')}{RESET}")
    return "\n".join(output)


# ============================================================
# Markdown terminal renderer
# ============================================================

# Matches a leading emoji/symbol cluster and/or a common numbering token
# (1.  I.  a.  (1)  [I]  I]  etc.) at the very start of a heading body.
# Used by _split_heading_prefix to separate undecorated prefix from the
# part of the heading that should receive the underline.
_HEADING_PREFIX_RE = re.compile(
    r"^("
    # ① Optional emoji / special-symbol cluster (absorbs trailing whitespace)
    r"(?:["
    r"\U0001F300-\U0001FAFF"   # misc symbols & pictographs, emoticons
    r"\U0001F1E6-\U0001F1FF"   # regional indicators
    r"\U00002600-\U000026FF"   # misc symbols
    r"\U00002700-\U000027BF"   # dingbats
    r"\u2B50\u2605\u2606"      # ⭐ ★ ☆
    r"\ufe0f\u200d"            # variation selector-16 / ZWJ
    r"]+\s*)?"                 # cluster optional; \s* absorbs trailing space
    # ② Optional numbering token + mandatory gap
    #    \s+ is placed AFTER a wrapper group so it applies to every alternative,
    #    not just the last one.
    r"(?:"                     # outer nc — the whole ② group
    r"(?:"                     # inner nc — one of the token shapes
    r"\(\d{1,4}\)"             # (1) … (9999)
    r"|\[[A-Za-z0-9]{1,5}\]"  # [I]  [ii]  [1]  [A2]
    r"|[A-Za-z0-9]{1,5}\]"    # I]   ii]   1]   (at most 5 chars before ])
    r"|(?:\d{1,4}"             # digits:  1.  12.  1)
    r"|[IVXLCDMivxlcdm]{1,8}" # Roman:   I.  IV.  xii.
    r"|[a-zA-Z]{1,2}"         # letters: a.  A.   ab.
    r")[.)]"
    r")"                       # close inner nc (token shapes)
    r"\s+)?"                   # mandatory gap after ANY token; outer nc optional
    r")",                      # close outer capturing group 1
    re.UNICODE,
)


def _split_heading_prefix(text: str) -> tuple:
    """Split a heading body into ``(prefix, body)``.

    *prefix* — any leading emoji cluster and/or numbering token
               (``1.``, ``I.``, ``a.``, ``(1)``, ``[I]``, ``I]``, …).
               Receives bold + colour but **no underline**.
    *body*   — the actual heading words that receive the underline.

    Returns ``("", text)`` when no recognisable prefix is found.
    """
    m = _HEADING_PREFIX_RE.match(text)
    if m:
        prefix = m.group(1) or ""
        body = text[len(prefix):]
        if prefix and body:      # need a non-empty body to split
            return prefix, body
    return "", text


def _render_heading(level: int, body_text: str) -> str:
    pfx, body = _split_heading_prefix(body_text)
    if level == 1:
        return f"{BOLD}{BLUE}{pfx}{UNDER}{render_inline(body)}{UNDER_OFF}{RESET}"
    if level == 2:
        return f"{BOLD}{CYAN}{pfx}{UNDER}{render_inline(body)}{UNDER_OFF}{RESET}"
    if level == 3:
        return f"{BOLD}{MAG}{pfx}{UNDER}{render_inline(body)}{UNDER_OFF}{RESET}"
    if level == 4:
        return f"{BOLD}{GREEN}{pfx}{UNDER}{render_inline(body)}{UNDER_OFF}{RESET}"
    if level == 5:
        return f"{BOLD}{YELLOW}{pfx}{UNDER}{render_inline(body)}{UNDER_OFF}{RESET}"
    return f"{BOLD}{pfx}{UNDER}{render_inline(body)}{UNDER_OFF}{RESET}"


def _indent_level(raw_indent: str) -> int:
    return len(raw_indent.replace("\t", "    ")) // 2


def _render_list_line(indent: str, marker: str, body: str, ordered: bool = False) -> str:
    prefix = "  " * _indent_level(indent)
    task = TASK_ITEM_RE.match(body)
    if task:
        checked = task.group(1).lower() == "x"
        symbol = "☑" if checked else "☐"
        color = GREEN if checked else GRAY
        return f"{prefix}{color}{symbol}{RESET} {render_inline(task.group(2))}"
    color = CYAN if ordered else GREEN
    return f"{prefix}{color}{marker}{RESET} {render_inline(body)}"


def _render_thinking_block(block_text: str, term_width: int) -> List[str]:
    """Render an explicit XML thinking block (<thought) as a styled terminal blob."""
    lines = block_text.strip().splitlines()
    if not lines:
        return []
    
    header = f"{MAG}{BOLD}Thinking Process:{RESET}"
    rendered = [header]
    for l in lines:
        rendered.append(f"{GRAY}│ {l}{RESET}")
    rendered.append(f"{GRAY}└{'─' * min(40, max(10, term_width - 4))}{RESET}")
    return rendered


def render_markdown_terminal(text: str, highlight_code_blocks: bool = True) -> str:
    """Transform markdown into ANSI-coloured terminal output, rendering <thought> blobs distinctly.
    
    Args:
        text: Markdown text to render
        highlight_code_blocks: Whether to apply syntax highlighting to code blocks (default: True)
    """
    text = _sanitize_terminal_text(text)
    term_width, _ = _term_size()

    # Display math ($$...$$ / \[...\]) is detected per-line in the loop below,
    # after the code-fence check, so fenced code containing "$$" is never
    # rewritten as math.
    # Pre-render thought blocks behind NUL tokens.  Source NULs were removed
    # above, so only these trusted tokens can select the generated ANSI blocks.
    thought_blocks: List[List[str]] = []

    def _repl_think(m):
        content = m.group(1) or m.group(2) or ""
        thought_blocks.append(_render_thinking_block(content, term_width))
        return f"\n\x00T{len(thought_blocks) - 1}\x00\n"

    text = re.sub(r"<(?:thought|think)>\s*(.*?)\s*</(?:thought|think)>", _repl_think, text, flags=re.DOTALL)

    lines = text.splitlines()
    rendered: List[str] = []
    in_code = False
    code_lines: List[str] = []
    code_lang = "code"

    i = 0
    num_lines = len(lines)

    while i < num_lines:
        line = lines[i]
        stripped = line.strip()

        thought_token = re.fullmatch(r"\x00T([0-9]+)\x00", stripped)
        if thought_token:
            rendered.extend(thought_blocks[int(thought_token.group(1))])
            i += 1
            continue

        # Code block open / close. Supports backtick and tilde fences.
        fence = FENCE_RE.match(line)
        if fence:
            if in_code:
                rendered.extend(_render_code_block(code_lines, code_lang, term_width, highlight=highlight_code_blocks))
                code_lines = []
                in_code = False
                code_lang = "code"
            else:
                in_code = True
                content = fence.group(2).strip()
                code_lang = content.split()[0] if content else "code"
            i += 1
            continue

        if in_code:
            code_lines.append(line.rstrip())
            i += 1
            continue

        # Standalone display math ($$...$$ or \[...\]) — rendered centred on
        # its own lines.  The startswith gate keeps long documents O(n): only
        # candidate openers pay for the join-and-scan.
        if stripped.startswith("$$") or stripped.startswith("\\["):
            display_block = _display_math_block(lines, i)
            if display_block is not None:
                content, next_i = display_block
                rendered.extend(render_display_math(content, term_width))
                i = next_i
                continue

        # Setext headings. Must run before divider detection because --- can
        # be either a level-2 heading underline or a horizontal rule.
        if stripped and i + 1 < num_lines:
            next_stripped = lines[i + 1].strip()
            if SETEXT_H1_RE.match(next_stripped):
                rendered.append(_render_heading(1, stripped))
                i += 2
                continue
            if SETEXT_H2_RE.match(next_stripped):
                rendered.append(_render_heading(2, stripped))
                i += 2
                continue

        # Table block
        if _is_table_block_start(lines, i):
            table_lines: List[str] = []
            j = i
            while j < num_lines and re.search(r"(?<!\\)\|", lines[j]):
                table_lines.append(lines[j])
                j += 1

            raw_rows = [split_md_table_row(t_line) for t_line in table_lines]
            rendered_table = render_table(raw_rows, term_width)
            rendered.extend(rendered_table.splitlines())
            i = j
            continue

        # Divider
        if DIVIDER_RE.match(stripped) or stripped in ("---", "***", "___", "- - -", "* * *", "_ _ _"):
            rendered.append(f"{GRAY}{make_divider(term_width)}{RESET}")
            i += 1
            continue

        # Headings — prefix (emoji / numbering) gets bold+colour only;
        # the body text alone is underlined.
        if stripped.startswith("# "):
            rendered.append(_render_heading(1, stripped[2:]))
            i += 1
            continue
        if stripped.startswith("## "):
            rendered.append(_render_heading(2, stripped[3:]))
            i += 1
            continue
        if stripped.startswith("### "):
            rendered.append(_render_heading(3, stripped[4:]))
            i += 1
            continue
        if stripped.startswith("#### "):
            rendered.append(_render_heading(4, stripped[5:]))
            i += 1
            continue
        if stripped.startswith("##### "):
            rendered.append(_render_heading(5, stripped[6:]))
            i += 1
            continue
        if stripped.startswith("###### "):
            rendered.append(_render_heading(6, stripped[7:]))
            i += 1
            continue

        # Blockquote, including nested >> quotes.
        quote = re.match(r"^(>+)\s?(.*)$", stripped)
        if quote:
            prefix = " ".join("│" for _ in quote.group(1)) + " "
            rendered.append(f"{DIM}{prefix}{render_inline(quote.group(2).lstrip())}{RESET}")
            i += 1
            continue

        # Bullet and task lists
        bullet = LIST_ITEM_RE.match(line)
        if bullet:
            rendered.append(_render_list_line(bullet.group(1), "•", bullet.group(2)))
            i += 1
            continue

        # Numbered lists
        numbered = ORDERED_LIST_RE.match(line)
        if numbered:
            rendered.append(_render_list_line(numbered.group(1), numbered.group(2), numbered.group(3), ordered=True))
            i += 1
            continue

        # Empty line
        if stripped == "":
            rendered.append("")
            i += 1
            continue

        # Normal prose wraps to the terminal after inline rendering.  Other
        # block types keep their own layout rules (or deliberate no-wrap rule).
        rendered.extend(_wrap_rendered_by_width(render_inline(line), term_width))
        i += 1

    # Unclosed code block safety net
    if in_code and code_lines:
        rendered.extend(_render_code_block(code_lines, code_lang, term_width, highlight=highlight_code_blocks))

    return "\n".join(rendered)


render_for_printing = render_markdown_terminal

# ============================================================
# Voice / TTS sanitiser
# ============================================================

# Spoken math deliberately uses English words instead of relying on a speech
# provider's inconsistent pronunciation of Greek letters, scripts and symbols.
_SPOKEN_FUNCTION_NAMES = {
    "sin": "sine",
    "cos": "cosine",
    "tan": "tangent",
    "cot": "cotangent",
    "sec": "secant",
    "csc": "cosecant",
}

_SPOKEN_COMMAND_WORDS = {
    "log": "log",
    "ln": "natural logarithm",
    "exp": "exponential",
    "max": "maximum",
    "min": "minimum",
    "sup": "supremum",
    "inf": "infimum",
    "det": "determinant",
    "deg": "degree",
}

_SPOKEN_LIMIT_OPERATORS = {
    "sum": "sum",
    "prod": "product",
    "coprod": "coproduct",
    "int": "integral",
    "oint": "contour integral",
    "iint": "double integral",
    "iiint": "triple integral",
    "lim": "limit",
    "limsup": "limit superior",
    "liminf": "limit inferior",
}

# A trigonometric command followed by one of these is being named on its own,
# not applied to an argument: ``\cos = ...`` is "cosine equals", while
# ``\cos\theta`` is intentionally "cos theta".
_SPOKEN_NON_ARGUMENT_COMMANDS = {
    "right", "end", "pm", "mp", "times", "div", "cdot", "ast",
    "le", "leq", "ge", "geq", "neq", "ne", "approx", "equiv",
    "to", "rightarrow", "implies", "impliedby", "iff", "in", "notin",
    "subset", "subseteq", "supset", "supseteq", "cap", "cup",
    "wedge", "vee", "land", "lor", "mid", "parallel", "perp",
    "propto", "sim", "simeq", "cong", "because", "therefore",
}

_SPOKEN_MATH_SYMBOLS = {
    # Greek letters.
    "α": "alpha", "β": "beta", "γ": "gamma", "δ": "delta",
    "ε": "epsilon", "ζ": "zeta", "η": "eta", "θ": "theta",
    "ϑ": "theta", "ι": "iota", "κ": "kappa", "λ": "lambda",
    "μ": "mu", "ν": "nu", "ξ": "xi", "ο": "omicron",
    "π": "pi", "ϖ": "pi", "ρ": "rho", "ϱ": "rho",
    "σ": "sigma", "ς": "sigma", "τ": "tau", "υ": "upsilon",
    "φ": "phi", "χ": "chi", "ψ": "psi", "ω": "omega",
    "Γ": "gamma", "Δ": "delta", "Θ": "theta", "Λ": "lambda",
    "Ξ": "xi", "Π": "pi", "Σ": "sigma", "Υ": "upsilon",
    "Φ": "phi", "Ψ": "psi", "Ω": "omega",
    # Arithmetic, relations and arrows.
    "+": "plus", "-": "minus", "−": "minus", "=": "equals",
    "/": "divided by", "*": "times", "×": "times", "÷": "divided by",
    "·": "times", "∗": "times", "±": "plus or minus",
    "∓": "minus or plus", "<": "less than", ">": "greater than",
    "≤": "less than or equal to", "≥": "greater than or equal to",
    "≠": "not equal to", "≈": "approximately equal to",
    "≃": "approximately equal to", "≅": "congruent to",
    "≡": "equivalent to", "∝": "proportional to", "→": "approaches",
    "←": "approaches from", "⇒": "implies", "⇐": "is implied by",
    "⇔": "if and only if", "↦": "maps to", "∞": "infinity",
    "°": "degrees", "∘": "composed with", "%": "percent",
    # Sets and logic.
    "∈": "is an element of", "∉": "is not an element of", "∋": "contains",
    "⊂": "is a subset of", "⊆": "is a subset of or equal to",
    "⊃": "is a superset of", "⊇": "is a superset of or equal to",
    "∅": "the empty set", "∀": "for all", "∃": "there exists",
    "∄": "there does not exist", "¬": "not", "∧": "and", "∨": "or",
    "∩": "intersection", "∪": "union", "⊕": "circled plus",
    "⊗": "tensor product", "⊥": "is perpendicular to", "∥": "is parallel to",
    "∴": "therefore", "∵": "because",
    # Calculus and large operators (also covers literal Unicode math input).
    "∂": "partial", "∇": "nabla", "√": "square root of",
    "∛": "cube root of", "∜": "fourth root of", "∫": "integral",
    "∮": "contour integral", "∬": "double integral", "∭": "triple integral",
    "∑": "sum", "∏": "product", "…": "and so on", "⋯": "and so on",
    "⋮": "and so on", "⋱": "and so on",
    # Last-resort cleanup for malformed or depth-limited TeX. Valid scripts
    # have already been handled semantically by _SpokenLatexParser.
    "_": "subscript", "^": "to the power of", "\\": "", "{": "", "}": "",
}


class _SpokenLatexParser(_LatexParser):
    """Reuse the balanced TeX parser, changing only its spoken presentation."""

    def _peek_command_name(self) -> str:
        match = re.match(r"\\([A-Za-z]+)", self.source[self.pos:])
        return match.group(1) if match else ""

    def _consume_command_name(self, name: str) -> None:
        self.pos += len(name) + 1

    def _script(self, value: str, superscript: bool) -> str:
        value = value.strip()
        if superscript:
            if value in {"°", "∘"}:
                return " degrees"
            if value == "2":
                return " squared"
            if value == "3":
                return " cubed"
            return f" to the power of {value}" if value else ""
        if not value:
            return ""
        if re.search(r"[+\-*/=<>(),;:\[\]{}]|\s", value):
            return f" subscript {value}"
        return f" {value}"

    def _consume_scripts(self) -> dict[str, str]:
        """Consume operator/function limits without eating following whitespace."""
        scripts: dict[str, str] = {}
        while True:
            start = self.pos
            self._skip_spaces()
            if self.pos >= len(self.source) or self.source[self.pos] not in "^_":
                self.pos = start
                break
            marker = self.source[self.pos]
            self.pos += 1
            scripts[marker] = self._argument().strip()
        return scripts

    def _has_function_argument(self) -> bool:
        """Look ahead without consuming the argument that the main parse will read."""
        position = self.pos
        while position < len(self.source):
            while position < len(self.source) and (
                self.source[position].isspace() or self.source[position] == "~"
            ):
                position += 1
            if any(self.source.startswith(mark, position) for mark in (r"\,", r"\;", r"\:", r"\!")):
                position += 2
                continue
            break
        if position >= len(self.source):
            return False

        char = self.source[position]
        if char == "\\":
            if self.source.startswith("\\\\", position):
                return False
            match = re.match(r"\\([A-Za-z]+)", self.source[position:])
            if match:
                return match.group(1) not in _SPOKEN_NON_ARGUMENT_COMMANDS
            return True
        if char == ".":
            return position + 1 < len(self.source) and self.source[position + 1].isdigit()
        return char not in "}-+=*/<>,;:!?)]}&"

    def _limit_operator(self, name: str) -> str:
        scripts = self._consume_scripts()
        lower = scripts.get("_", "").strip()
        upper = scripts.get("^", "").strip()
        result = _SPOKEN_LIMIT_OPERATORS[name]
        if name in {"lim", "limsup", "liminf"}:
            if lower:
                result += f" as {lower}"
            if upper:
                result += f" to {upper}"
        else:
            if lower:
                result += f" from {lower}"
            if upper:
                result += f" to {upper}"
        return result + " "

    def _parse_command(self) -> str:
        name = self._peek_command_name()
        if name in _SPOKEN_FUNCTION_NAMES:
            self._consume_command_name(name)
            scripts = self._consume_scripts()
            has_argument = self._has_function_argument()
            spoken_name = name if has_argument else _SPOKEN_FUNCTION_NAMES[name]
            result = f" {spoken_name}"
            if "_" in scripts:
                result += self._script(scripts["_"], superscript=False)
            if "^" in scripts:
                result += self._script(scripts["^"], superscript=True)
            return result + (" " if has_argument else "")

        if name in _SPOKEN_LIMIT_OPERATORS:
            self._consume_command_name(name)
            return " " + self._limit_operator(name)

        if name in _SPOKEN_COMMAND_WORDS:
            self._consume_command_name(name)
            return f" {_SPOKEN_COMMAND_WORDS[name]} "

        if name in {"frac", "dfrac", "tfrac", "nicefrac"}:
            self._consume_command_name(name)
            numerator = self._argument().strip()
            denominator = self._argument().strip()
            if re.search(r"[+\-*/=<>≤≥]", denominator):
                denominator = f"the quantity {denominator}"
            return f" {numerator} divided by {denominator} "

        if name == "sqrt":
            self._consume_command_name(name)
            index = self._optional_index()
            argument = self._argument().strip()
            if index is None:
                label = "square root"
            elif index.strip() == "3":
                label = "cube root"
            elif index.strip() == "4":
                label = "fourth root"
            else:
                label = f"{index.strip()}th root"
            return f" {label} of {argument} "

        if name == "binom":
            self._consume_command_name(name)
            top = self._argument().strip()
            bottom = self._argument().strip()
            return f" {top} choose {bottom} "

        return super()._parse_command()


def _latex_to_speech(latex_str: str) -> str:
    """Return deterministic English speech for common presentation LaTeX."""
    source = _sanitize_terminal_text(latex_str).strip()
    if not source:
        return ""
    try:
        rendered = _SpokenLatexParser(source).parse()
    except RecursionError:
        # Keep adversarial nesting legible without allowing it to crash speech.
        rendered = source
    rendered = unicodedata.normalize("NFKC", rendered)
    output: list[str] = []
    for char in rendered:
        replacement = _SPOKEN_MATH_SYMBOLS.get(char)
        output.append(char if replacement is None else f" {replacement} ")
    text = "".join(output)
    text = re.sub(r"\s*\n\s*", "; ", text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    text = re.sub(r"\(\s+", "(", text)
    text = re.sub(r"\s+\)", ")", text)
    text = re.sub(r"\[\s+", "[", text)
    text = re.sub(r"\s+\]", "]", text)
    return text.strip()


def _voice_equation_sentence(value: str) -> str:
    value = value.strip()
    return value + "." if value and value[-1] not in ".!?" else value


def _convert_voice_math(text: str) -> str:
    """Convert valid math spans while preserving escaped dollars and plain text."""
    output: list[str] = []
    index = 0
    while index < len(text):
        span = _math_span_at(text, index)
        if span is None:
            output.append(text[index])
            index += 1
            continue
        end, content, display = span
        spoken = _latex_to_speech(content)
        output.append(_voice_equation_sentence(spoken) if display else spoken)
        index = end
    return "".join(output)


def _preprocess_voice_display_math(text: str) -> str:
    """Convert standalone/multiline display equations, skipping fenced code."""
    lines = text.splitlines()
    output: list[str] = []
    in_code = False
    index = 0
    while index < len(lines):
        line = lines[index]
        if FENCE_RE.match(line):
            output.append(line)
            in_code = not in_code
            index += 1
            continue
        if in_code:
            output.append(line)
            index += 1
            continue
        stripped = line.strip()
        if stripped.startswith("$$") or stripped.startswith(r"\["):
            block = _display_math_block(lines, index)
            if block is not None:
                content, next_index = block
                output.append(_voice_equation_sentence(_latex_to_speech(content)))
                index = next_index
                continue
        output.append(line)
        index += 1
    return "\n".join(output)


def _is_short_content(lines: List[str]) -> bool:
    joined = " ".join(lines).strip()
    return len(lines) <= _VOICE_SHORT_LINES and len(joined) <= _VOICE_SHORT_CHARS


def _shorten_url(url: str) -> str:
    try:
        from urllib.parse import urlparse
        host = urlparse(url).netloc
        return host if host else url
    except Exception:
        return url


def _strip_inline(text: str) -> str:
    """Strip Markdown and convert math without rewriting inline code."""
    text, code_stash = _stash(
        INLINE_CODE_RE, text, lambda match: match.group(1), prefix="V"
    )
    text = _IMAGE_RE_VOICE.sub(lambda m: m.group(1) or "image", text)
    text = _LINK_RE_VOICE.sub(r"\1", text)
    text = _BARE_URL_RE.sub(lambda m: _shorten_url(m.group(0)), text)
    text = _convert_voice_math(text)
    text = _STRIKE_RE_VOICE.sub(r"\1", text)
    text = BOLD_RE.sub(r"\1", text)
    text = ITALIC_RE.sub(r"\1", text)
    text = ESCAPED_MD_RE.sub(r"\1", text)
    return _restore_stash(text, code_stash, prefix="V")


def _is_table_row(line: str) -> bool:
    s = line.rstrip()
    return bool(_TABLE_ROW_RE.match(s) or ("|" in s and _TABLE_ROW_NOPIPE_RE.match(s)))


def _preprocess_tables(text: str) -> str:
    """
    Replace markdown tables with a short spoken placeholder before line-by-line processing.
    Uses the same broad table detection as the terminal renderer.
    """
    lines = text.splitlines(keepends=True)
    result = []
    buf = []

    def flush():
        if len(buf) >= 2:
            result.append(_TABLE_PLACEHOLDER + "\n")
        else:
            result.extend(buf)
        buf.clear()

    for line in lines:
        if _is_table_row(line):
            buf.append(line)
        else:
            if buf:
                flush()
            result.append(line)

    if buf:
        flush()

    return "".join(result)


def render_for_voice(text: str) -> str:
    """Sanitise Markdown and speak LaTeX math instead of passing TeX to TTS."""
    text = _sanitize_terminal_text(text)
    text = _preprocess_tables(text)
    text = _preprocess_voice_display_math(text)

    # Leading emoji / symbol clusters often appear in generated headings.
    # Remove them only at the start of heading content, not everywhere.
    LEADING_EMOJI_RE = re.compile(
        r"^(?:[\s"
        r"\U0001F300-\U0001FAFF"  # misc emoji blocks
        r"\U0001F1E6-\U0001F1FF"  # regional indicators
        r"\U00002600-\U000026FF"  # misc symbols
        r"\U00002700-\U000027BF"  # dingbats
        r"\ufe0f"                 # variation selector
        r"\u200d"                 # zero width joiner
        r"]+)"
    )

    def strip_leading_heading_emoji(s: str) -> str:
        s = LEADING_EMOJI_RE.sub("", s)
        return s.lstrip(" -–—:|•*#")

    lines = text.splitlines()
    output: List[str] = []
    in_code = False
    fence_lang = ""
    code_lines: List[str] = []

    for line in lines:
        stripped = line.strip()

        fence = FENCE_RE.match(line)
        if fence:
            if in_code:
                if fence_lang in _TEXT_FENCE_LABELS:
                    clean = [l.strip() for l in code_lines if l.strip()]
                    if _is_short_content(clean):
                        content = " ".join(clean)
                        if content:
                            output.append(content)
                    else:
                        output.append(_TEXT_PLACEHOLDER)
                else:
                    output.append(_CODE_PLACEHOLDER)

                code_lines = []
                fence_lang = ""
                in_code = False
            else:
                content = fence.group(2).strip()
                fence_lang = content.lower().split()[0] if content else ""
                in_code = True
            continue

        if in_code:
            code_lines.append(line.rstrip())
            continue

        if DIVIDER_RE.match(stripped):
            continue

        if stripped == "":
            if output and output[-1] != "":
                output.append("")
            continue

        m = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if m:
            level = len(m.group(1))
            content_val = m.group(2)
            clean_content = strip_leading_heading_emoji(_strip_inline(content_val))
            if level == 1:
                clean_content = clean_content.upper()
            output.append(clean_content)
            continue

        if stripped.startswith(">"):
            output.append(_strip_inline(stripped[1:].lstrip()))
            continue

        m = re.match(r"^(\s*)[-*•]\s+(.+)$", line)
        if m:
            output.append(_strip_inline(m.group(2)))
            continue

        m = re.match(r"^\s*(\d+)\.\s+(.+)$", line)
        if m:
            output.append(f"{m.group(1)}. {_strip_inline(m.group(2))}")
            continue

        output.append(_strip_inline(line))

    if in_code and code_lines:
        if fence_lang in _TEXT_FENCE_LABELS:
            clean = [l.strip() for l in code_lines if l.strip()]
            if _is_short_content(clean):
                content = " ".join(clean)
                if content:
                    output.append(content)
            else:
                output.append(_TEXT_PLACEHOLDER)
        else:
            output.append(_CODE_PLACEHOLDER)

    while output and output[0] == "":
        output.pop(0)
    while output and output[-1] == "":
        output.pop()

    return "\n".join(output)