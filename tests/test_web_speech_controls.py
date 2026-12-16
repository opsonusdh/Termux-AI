from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node test runner unavailable")
def test_speech_player_pause_resume_restart_behavior():
    result = subprocess.run(
        ["node", "--test", str(ROOT / "tests/js/speech_player.test.mjs")],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_speech_capsule_uses_scoped_markup_and_anchor_positioning():
    components = (ROOT / "web/static/js/components.js").read_text(encoding="utf-8")
    styles = (ROOT / "web/static/styles.css").read_text(encoding="utf-8")
    icons = (ROOT / "web/templates/index.html").read_text(encoding="utf-8")

    assert 'node("span", "speech-playback")' in components
    assert "options.hidden = true" in components
    assert 'node("span", "", "Resume")' not in components
    assert 'node("span", "", "Start over")' not in components
    assert 'options.style.setProperty("position-anchor", anchorName)' in components
    assert 'speak.style.setProperty("anchor-name", anchorName)' in components
    assert '["speak", "speech-resume", "speech-restart"]' in components
    assert "position-area: top" in styles
    assert "justify-self: anchor-center" in styles
    assert ".speech-resume-menu:not([hidden]) { display: flex; }" in styles
    assert "z-index: 4;" in styles
    assert "position-try-fallbacks: flip-block, --speech-right-edge, --speech-left-edge" in styles
    assert 'border-radius: var(--radius-pill)' in styles
    assert "--ease-bounce: cubic-bezier(.34, 1.56, .64, 1);" in styles
    assert "animation: speech-capsule-enter var(--speech-bounce) var(--ease-bounce) both;" in styles
    assert ".speech-resume-menu.speech-capsule-exit { animation: speech-capsule-exit var(--speech-bounce) cubic-bezier(.5, 0, .75, 0) both; }" in styles
    assert "from { scale: 0; translate: 0 100%; }" in styles
    assert "to { scale: 1; translate: 0 0; }" in styles
    assert "@keyframes speech-capsule-exit {" in styles
    assert "from { scale: 1; translate: 0 0; }" in styles
    assert "to { scale: 0; translate: 0 100%; }" in styles
    assert ".speech-choice:focus { outline: none; }" in styles
    assert ".speech-choice:focus { outline: 2px" not in styles
    assert ".speech-choice:focus-visible { background: var(--surface-inset); color: var(--ink); }" in styles
    assert '.speech-playback [data-speech-state="paused"][aria-expanded="true"] { border-color: var(--focus); color: var(--focus); }' in styles
    for icon in ("pause", "play", "restart"):
        assert f'id="i-{icon}"' in icons
