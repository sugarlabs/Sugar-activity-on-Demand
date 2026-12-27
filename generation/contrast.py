# Copyright (C) 2026 Sugar Labs
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""WCAG color-contrast checks for generated GTK CSS and Pango markup."""

import ast
import re


MIN_ERROR_CONTRAST = 3.0
MIN_AA_CONTRAST = 4.5
_DEFAULT_LIGHT_SURFACE = (255, 255, 255, 1.0)

_NAMED_COLORS = {
    'aliceblue': (240, 248, 255),
    'antiquewhite': (250, 235, 215),
    'aqua': (0, 255, 255),
    'aquamarine': (127, 255, 212),
    'azure': (240, 255, 255),
    'beige': (245, 245, 220),
    'black': (0, 0, 0),
    'blue': (0, 0, 255),
    'brown': (165, 42, 42),
    'coral': (255, 127, 80),
    'cornsilk': (255, 248, 220),
    'crimson': (220, 20, 60),
    'cyan': (0, 255, 255),
    'darkblue': (0, 0, 139),
    'darkgray': (169, 169, 169),
    'darkgreen': (0, 100, 0),
    'darkgrey': (169, 169, 169),
    'darkred': (139, 0, 0),
    'darkslategray': (47, 79, 79),
    'darkslategrey': (47, 79, 79),
    'dimgray': (105, 105, 105),
    'dimgrey': (105, 105, 105),
    'floralwhite': (255, 250, 240),
    'gainsboro': (220, 220, 220),
    'ghostwhite': (248, 248, 255),
    'gold': (255, 215, 0),
    'gray': (128, 128, 128),
    'green': (0, 128, 0),
    'grey': (128, 128, 128),
    'honeydew': (240, 255, 240),
    'indigo': (75, 0, 130),
    'ivory': (255, 255, 240),
    'khaki': (240, 230, 140),
    'lavender': (230, 230, 250),
    'lemonchiffon': (255, 250, 205),
    'lightblue': (173, 216, 230),
    'lightgray': (211, 211, 211),
    'lightgrey': (211, 211, 211),
    'lightslategray': (119, 136, 153),
    'lightslategrey': (119, 136, 153),
    'lightyellow': (255, 255, 224),
    'lime': (0, 255, 0),
    'linen': (250, 240, 230),
    'magenta': (255, 0, 255),
    'maroon': (128, 0, 0),
    'mintcream': (245, 255, 250),
    'navy': (0, 0, 128),
    'oldlace': (253, 245, 230),
    'olive': (128, 128, 0),
    'orange': (255, 165, 0),
    'pink': (255, 192, 203),
    'purple': (128, 0, 128),
    'red': (255, 0, 0),
    'seashell': (255, 245, 238),
    'silver': (192, 192, 192),
    'skyblue': (135, 206, 235),
    'slateblue': (106, 90, 205),
    'slategray': (112, 128, 144),
    'slategrey': (112, 128, 144),
    'snow': (255, 250, 250),
    'teal': (0, 128, 128),
    'transparent': (0, 0, 0, 0.0),
    'white': (255, 255, 255),
    'whitesmoke': (245, 245, 245),
    'yellow': (255, 255, 0),
}

_HEX_RE = re.compile(r'^#([0-9a-fA-F]{3,8})$')
_RGB_RE = re.compile(
    r'^rgba?\(\s*([^,]+)\s*,\s*([^,]+)\s*,\s*([^,)]+)'
    r'(?:\s*,\s*([^)]+))?\s*\)$'
)
_CSS_RULE_RE = re.compile(r'([^{}@/\n][^{}]*?)\{([^{}]*)\}')
_CSS_COMMENT_RE = re.compile(r'/\*.*?\*/', re.DOTALL)
_PANGO_SPAN_RE = re.compile(r'<span\b([^>]*)>', re.IGNORECASE)
_PANGO_ATTR_RE = re.compile(
    r'\b(foreground|color|fgcolor|background|bgcolor)\s*=\s*'
    r'["\']([^"\']+)["\']',
    re.IGNORECASE,
)


def parse_css_color(token):
    """Return ``(r, g, b, a)`` for a CSS/Pango color literal, or ``None``."""
    if not isinstance(token, str):
        return None
    raw = token.strip().lower()
    if not raw:
        return None
    if raw in _NAMED_COLORS:
        rgba = _NAMED_COLORS[raw]
        return rgba if len(rgba) == 4 else (rgba[0], rgba[1], rgba[2], 1.0)

    hex_match = _HEX_RE.match(raw)
    if hex_match:
        digits = hex_match.group(1)
        if len(digits) == 3:
            r, g, b = (int(ch * 2, 16) for ch in digits)
            return (r, g, b, 1.0)
        if len(digits) == 4:
            r, g, b, a = (int(ch * 2, 16) for ch in digits)
            return (r, g, b, a / 255.0)
        if len(digits) == 6:
            return (
                int(digits[0:2], 16),
                int(digits[2:4], 16),
                int(digits[4:6], 16),
                1.0,
            )
        if len(digits) == 8:
            return (
                int(digits[0:2], 16),
                int(digits[2:4], 16),
                int(digits[4:6], 16),
                int(digits[6:8], 16) / 255.0,
            )
        return None

    rgb_match = _RGB_RE.match(raw)
    if rgb_match:
        channels = []
        for part in rgb_match.groups()[:3]:
            val = _parse_rgb_channel(part)
            if val is None:
                return None
            channels.append(val)
        alpha_raw = rgb_match.group(4)
        alpha = _parse_alpha(alpha_raw) if alpha_raw is not None else 1.0
        if alpha is None:
            return None
        return (channels[0], channels[1], channels[2], alpha)
    return None


def _parse_rgb_channel(part):
    text = part.strip()
    try:
        if text.endswith('%'):
            val = round(float(text[:-1]) * 2.55)
        else:
            val = round(float(text))
    except ValueError:
        return None
    return max(0, min(255, val))


def _parse_alpha(part):
    text = part.strip()
    try:
        if text.endswith('%'):
            val = float(text[:-1]) / 100.0
        else:
            val = float(text)
    except ValueError:
        return None
    return max(0.0, min(1.0, val))


def relative_luminance(rgba):
    """Return WCAG 2.1 relative luminance for ``(r, g, b, a)``."""
    def _linearize(channel):
        c = channel / 255.0
        if c <= 0.04045:
            return c / 12.92
        return ((c + 0.055) / 1.055) ** 2.4

    r, g, b = rgba[0], rgba[1], rgba[2]
    return (
        0.2126 * _linearize(r)
        + 0.7152 * _linearize(g)
        + 0.0722 * _linearize(b)
    )


def _composite(fg, bg):
    alpha = fg[3]
    if alpha >= 1.0:
        return fg
    return (
        alpha * fg[0] + (1.0 - alpha) * bg[0],
        alpha * fg[1] + (1.0 - alpha) * bg[1],
        alpha * fg[2] + (1.0 - alpha) * bg[2],
        1.0,
    )


def contrast_ratio(fg, bg):
    """Return WCAG 2.1 contrast ratio of ``fg`` over ``bg``."""
    opaque_bg = (
        bg if bg[3] >= 1.0 else _composite(bg, _DEFAULT_LIGHT_SURFACE)
    )
    opaque_fg = _composite(fg, opaque_bg)
    l1 = relative_luminance(opaque_fg)
    l2 = relative_luminance(opaque_bg)
    lighter, darker = (l1, l2) if l1 >= l2 else (l2, l1)
    return (lighter + 0.05) / (darker + 0.05)


def _extract_string_literals(source):
    """Collect string constants and static f-string contents via AST."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, TypeError, ValueError):
        return []

    literals = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bytes):
                try:
                    literals.append(node.value.decode('utf-8'))
                except UnicodeDecodeError:
                    continue
            elif isinstance(node.value, str):
                literals.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            parts = []
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(
                        value.value, str):
                    parts.append(value.value)
                else:
                    parts.append('__EXPR__')
            literals.append(''.join(parts))
    return literals


def _extract_css_color(prop_value):
    if 'gradient(' in prop_value.lower() or '__EXPR__' in prop_value:
        return None
    cleaned = re.sub(r'!important\b', '', prop_value, flags=re.IGNORECASE)
    cleaned = cleaned.strip()
    direct = parse_css_color(cleaned)
    if direct is not None:
        return direct
    for match in re.finditer(
            r'#[0-9a-fA-F]{3,8}\b|rgba?\([^)]+\)|[a-zA-Z]+', cleaned):
        parsed = parse_css_color(match.group(0))
        if parsed is not None:
            return parsed
    return None


def _parse_css_blocks(text):
    cleaned = _CSS_COMMENT_RE.sub('', text)
    blocks = []
    for match in _CSS_RULE_RE.finditer(cleaned):
        selector = ' '.join(match.group(1).split())
        body = match.group(2)
        if ':' not in body:
            continue
        props = {}
        for decl in body.split(';'):
            if ':' not in decl:
                continue
            key, val = decl.split(':', 1)
            props[key.strip().lower()] = val.strip()
        if props:
            blocks.append((selector, props))
    return blocks


def _has_dark_surface(blocks):
    for selector, props in blocks:
        sel_lower = selector.lower()
        bg_raw = props.get('background-color') or props.get('background')
        if not bg_raw:
            continue
        bg = _extract_css_color(bg_raw)
        if bg is None or bg[3] == 0:
            continue
        if relative_luminance(bg) < 0.25 and any(
                token in sel_lower for token in (
                    'window', '*', 'box', 'grid', 'canvas', 'page',
                    'root', 'main', 'container', 'panel', 'card')):
            return True
    return False


def _matching_selector_bg(selector, blocks):
    sel_parts = [part.strip().lower() for part in selector.split(',')]
    for cand_selector, props in blocks:
        bg_raw = props.get('background-color') or props.get('background')
        if not bg_raw:
            continue
        bg = _extract_css_color(bg_raw)
        if bg is None or bg[3] == 0:
            continue
        cand_lower = cand_selector.lower()
        for part in sel_parts:
            if part == cand_lower or part.startswith(cand_lower + ' '):
                return bg
    return None


def _analyze_contrast(source):
    """Return ``(errors, warnings)`` for low-contrast CSS and Pango markup."""
    if not isinstance(source, str):
        return [], []

    errors = []
    warnings = []
    seen = set()
    literals = _extract_string_literals(source)

    all_blocks = []
    for text in literals:
        if '{' in text and '}' in text and ':' in text:
            all_blocks.extend(_parse_css_blocks(text))

    global_dark = _has_dark_surface(all_blocks)

    for selector, props in all_blocks:
        fg_raw = props.get('color')
        if not fg_raw:
            continue
        fg = _extract_css_color(fg_raw)
        if fg is None or fg[3] == 0:
            continue

        sel_lower = selector.lower()
        if ':disabled' in sel_lower or '.disabled' in sel_lower or \
                'placeholder' in sel_lower:
            continue

        bg_raw = props.get('background-color') or props.get('background')
        bg = _extract_css_color(bg_raw) if bg_raw else None
        if bg_raw and bg is None:
            # Avoid false positives on gradients or dynamic expressions.
            continue
        if bg is not None and bg[3] == 0:
            bg = None

        assumed = False
        if bg is None:
            bg = _matching_selector_bg(selector, all_blocks)
        if bg is None:
            if global_dark:
                continue
            # Sugar's default activity workspace is light/white; flag
            # light foreground colors that become unreadable on it.
            if relative_luminance(_composite(fg, _DEFAULT_LIGHT_SURFACE)) <= \
                    0.32:
                continue
            bg = _DEFAULT_LIGHT_SURFACE
            assumed = True

        ratio = contrast_ratio(fg, bg)
        if ratio >= MIN_AA_CONTRAST:
            continue

        bg_desc = 'default light background (#ffffff)' if assumed else bg_raw
        key = ('css', selector, fg_raw, bg_desc)
        if key in seen:
            continue
        seen.add(key)

        msg = (
            "Low contrast text in CSS rule '%s' (color '%s' on %s, "
            'contrast %.2f:1; aim for >= 4.5:1 for readable text).'
            % (selector, fg_raw, bg_desc, ratio)
        )
        if ratio < MIN_ERROR_CONTRAST:
            errors.append(msg)
        else:
            warnings.append(msg)

    for text in literals:
        if '<span' not in text.lower():
            continue
        for span_match in _PANGO_SPAN_RE.finditer(text):
            attrs = {
                m.group(1).lower(): m.group(2)
                for m in _PANGO_ATTR_RE.finditer(span_match.group(1))
            }
            fg_raw = (
                attrs.get('foreground')
                or attrs.get('color')
                or attrs.get('fgcolor')
            )
            if not fg_raw:
                continue
            fg = parse_css_color(fg_raw)
            if fg is None or fg[3] == 0:
                continue

            bg_raw = attrs.get('background') or attrs.get('bgcolor')
            bg = parse_css_color(bg_raw) if bg_raw else None
            assumed = False
            if bg is None:
                if global_dark:
                    continue
                if relative_luminance(
                        _composite(fg, _DEFAULT_LIGHT_SURFACE)) <= 0.32:
                    continue
                bg = _DEFAULT_LIGHT_SURFACE
                assumed = True

            ratio = contrast_ratio(fg, bg)
            if ratio >= MIN_AA_CONTRAST:
                continue

            bg_desc = (
                'default light background (#ffffff)' if assumed else bg_raw
            )
            key = ('pango', fg_raw, bg_desc)
            if key in seen:
                continue
            seen.add(key)

            msg = (
                "Low contrast Pango markup text (foreground '%s' on %s, "
                'contrast %.2f:1; aim for >= 4.5:1 for readable text).'
                % (fg_raw, bg_desc, ratio)
            )
            if ratio < MIN_ERROR_CONTRAST:
                errors.append(msg)
            else:
                warnings.append(msg)

    return errors, warnings


def find_contrast_issues(source):
    """Return errors for severely unreadable low-contrast CSS or markup."""
    errors, _warnings = _analyze_contrast(source)
    return errors


def find_contrast_warnings(source):
    """Return warnings for borderline low-contrast CSS or markup."""
    _errors, warnings = _analyze_contrast(source)
    return warnings
