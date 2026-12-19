"""P-9：页面样式文件里每条带过渡或动画的规则，在 prefers-reduced-motion 下都关掉。"""

import re

import pytest

from note_cue.api.deps import STATIC_DIR

CSS_DIR = STATIC_DIR / "css"
COMMENT_PATTERN = re.compile(r"/\*.*?\*/", re.S)
REDUCED_BLOCK_PATTERN = re.compile(r"@media \(prefers-reduced-motion: reduce\) \{(.*?)\n\}", re.S)
RULE_PATTERN = re.compile(r"([^{}@]+)\{([^{}]*)\}")
MOTION_PATTERN = re.compile(r"\b(transition|animation)\s*:")
MOTION_OFF_PATTERN = re.compile(r"\b(transition|animation)\s*:\s*none")


def _selectors(raw: str) -> set[str]:
    return {" ".join(part.split()) for part in raw.split(",") if part.strip()}


@pytest.mark.parametrize("path", sorted(CSS_DIR.glob("*.css")), ids=lambda path: path.name)
def test_motion_respects_reduced_motion(path) -> None:
    css = COMMENT_PATTERN.sub("", path.read_text(encoding="utf-8"))
    reduced_css = "".join(REDUCED_BLOCK_PATTERN.findall(css))
    switched_off = {
        selector
        for selectors, body in RULE_PATTERN.findall(reduced_css)
        if MOTION_OFF_PATTERN.search(body)
        for selector in _selectors(selectors)
    }
    animated = {
        selector
        for selectors, body in RULE_PATTERN.findall(css)
        if MOTION_PATTERN.search(body) and not MOTION_OFF_PATTERN.search(body)
        for selector in _selectors(selectors)
    }
    assert sorted(animated - switched_off) == []
