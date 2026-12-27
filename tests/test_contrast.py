# Copyright (C) 2026 Sugar Labs
#
# SPDX-License-Identifier: GPL-3.0-or-later

import unittest

from generation.contrast import contrast_ratio
from generation.contrast import find_contrast_issues
from generation.contrast import find_contrast_warnings
from generation.contrast import parse_css_color
from generation.known_repairs import find_known_api_issues


class TestContrastValidation(unittest.TestCase):

    def test_parses_hex_rgb_rgba_and_named_colors(self):
        self.assertEqual((255, 255, 255, 1.0), parse_css_color('#fff'))
        self.assertEqual((224, 224, 224, 1.0), parse_css_color('#e0e0e0'))
        self.assertEqual((211, 211, 211, 1.0), parse_css_color('lightgray'))
        self.assertEqual(
            (255, 255, 255, 0.5), parse_css_color('rgba(255, 255, 255, 0.5)'))

    def test_flags_light_gray_text_on_default_light_background(self):
        source = '''
CSS = b"""
.heading { color: #e0e0e0; font-size: 20px; }
.status { color: lightgray; }
"""
'''
        errors = find_contrast_issues(source)
        self.assertEqual(2, len(errors), errors)
        self.assertIn('.heading', errors[0])
        self.assertIn('.status', errors[1])
        self.assertEqual(errors, [
            issue for issue in find_known_api_issues(source)
            if 'Low contrast text' in issue
        ])

    def test_flags_explicit_low_contrast_css_pair(self):
        source = '''
CSS = """
.bad-box {
    background-color: #ffffff;
    color: #cccccc;
}
.dark-bad {
    background: #1f2937;
    color: #374151;
}
"""
'''
        errors = find_contrast_issues(source)
        self.assertEqual(2, len(errors), errors)

    def test_warns_on_borderline_contrast_without_hard_failing(self):
        source = '''
CSS = """
.muted { color: #808080; background-color: #ffffff; }
"""
'''
        self.assertEqual([], find_contrast_issues(source))
        warnings = find_contrast_warnings(source)
        self.assertEqual(1, len(warnings), warnings)
        self.assertIn('3.95:1', warnings[0])

    def test_flags_low_contrast_pango_markup(self):
        source = (
            'label.set_markup('
            '\'<span foreground="#dddddd">Welcome</span>\')\n'
        )
        errors = find_contrast_issues(source)
        self.assertEqual(1, len(errors), errors)
        self.assertIn('Pango markup', errors[0])

    def test_accepts_accessible_light_and_dark_theme_css(self):
        source = '''
CSS = """
.title { color: #1f2937; background-color: #ffffff; }
.btn-primary { background-color: #1d4ed8; color: #ffffff; }
.dark-banner { background-color: #0f172a; }
.dark-banner label { color: #f8fafc; }
.entry:disabled { color: #d1d5db; }
.gradient-box { background: linear-gradient(#1e3a8a, #1d4ed8); color: #fff; }
"""
label = '<span foreground="#111827">Readable</span>'
'''
        self.assertEqual([], find_contrast_issues(source))
        self.assertEqual([], find_contrast_warnings(source))

    def test_wcag_contrast_math(self):
        black = parse_css_color('#000000')
        white = parse_css_color('#ffffff')
        self.assertAlmostEqual(21.0, contrast_ratio(black, white), places=2)


if __name__ == '__main__':
    unittest.main()
