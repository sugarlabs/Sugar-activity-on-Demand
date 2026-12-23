# Copyright (C) 2026 Sugar Labs
#
# SPDX-License-Identifier: GPL-3.0-or-later

import ast
import unittest

from generation.name_check import find_name_issues
from generation.name_check import repair_names


class TestNameCheck(unittest.TestCase):

    def test_adds_every_missing_import_after_the_gi_version(self):
        source = (
            'import gi\n'
            "gi.require_version('Gtk', '3.0')\n"
            'import math\n\n'
            'class GeneratedActivity:\n'
            '    def start(self):\n'
            '        self.area = Gtk.DrawingArea()\n'
            '        self.began = time.time()\n'
            '        GLib.timeout_add(1000, self.tick)\n'
        )

        self.assertEqual(3, len(find_name_issues(source)))
        repaired, repairs = repair_names(source)

        self.assertEqual(['missing_import'],
                         [repair['kind'] for repair in repairs])
        self.assertEqual([], find_name_issues(repaired))
        self.assertLess(repaired.index('require_version'),
                        repaired.index('import Gtk'))
        self.assertLess(repaired.index('import time'),
                        repaired.index('class GeneratedActivity'))

    def test_import_precedes_first_use_even_with_a_later_import(self):
        source = (
            'import os\n'
            'radius = math.sqrt(25)\n'
            'import random\n')
        repaired, _repairs = repair_names(source)
        self.assertEqual(
            'import os\nimport math\nradius = math.sqrt(25)\nimport random\n',
            repaired)
        self.assertEqual((repaired, []), repair_names(repaired))

    def test_import_follows_module_docstring_without_existing_imports(self):
        source = '"""Geometry quiz."""\nradius = math.sqrt(25)\n'
        repaired, _repairs = repair_names(source)
        self.assertEqual('Geometry quiz.', ast.get_docstring(
            ast.parse(repaired)))

    def test_adds_gi_version_when_gtk_was_never_set_up(self):
        repaired, _repairs = repair_names('window = Gtk.Window()')
        self.assertEqual(
            "import gi\ngi.require_version('Gtk', '3.0')\n"
            'from gi.repository import Gtk\nwindow = Gtk.Window()',
            repaired)

    def test_corrects_sugar_colors_and_drops_unused_unknown_names(self):
        source = (
            'from sugar3.graphics.style import (\n'
            '    COLOR_PANEL_GREY, BLACK, NO_SUCH_THING)\n'
            'colors = [COLOR_PANEL_GREY, BLACK]\n'
        )

        self.assertIn('COLOR_BLACK', find_name_issues(source)[0])
        repaired, repairs = repair_names(source)

        self.assertEqual(
            'from sugar3.graphics.style import COLOR_PANEL_GREY, '
            'COLOR_BLACK as BLACK\n'
            'colors = [COLOR_PANEL_GREY, BLACK]\n', repaired)
        self.assertEqual(2, repairs[0]['count'])

    def test_reports_unknown_sugar_names_it_cannot_correct(self):
        issues = find_name_issues(
            'from sugar3.graphics import style\n'
            'from sugar3.graphics import magic\n'
            'from sugar3.graphics.sparkles import Sparkle\n'
            'size = style.HUGE_PADDING\n'
            'use = (magic, Sparkle)\n')

        self.assertEqual(3, len(issues))
        self.assertTrue(any('HUGE_PADDING' in issue and
                            'DEFAULT_PADDING' in issue for issue in issues))
        self.assertTrue(any('no magic' in issue for issue in issues))
        self.assertTrue(any(
            'sugar3.graphics.sparkles does not exist' in issue
            for issue in issues))

    def test_accepts_every_way_a_name_can_be_defined(self):
        source = (
            'from sugar3.graphics import style\n'
            'import os.path as path\n'
            'def outer(first, *rest, key=None, **more):\n'
            '    global counter\n'
            '    total = [item for item in rest if (half := item)]\n'
            '    try:\n'
            '        with open(first) as handle:\n'
            '            return handle, half, key, more, total, __file__\n'
            '    except OSError as error:\n'
            '        return error, counter, path, outer\n'
            '    match first:\n'
            '        case {"a": value, **others}:\n'
            '            return value, others\n'
            '        case [head, *tail]:\n'
            '            return head, tail\n'
            'def local(style):\n'
            '    return style.anything\n'
        )
        self.assertEqual([], find_name_issues(source))
        self.assertEqual((source, []), repair_names(source))

    def test_reports_methods_the_activity_never_defines(self):
        source = (
            'from sugar3.activity import activity\n'
            'class GeneratedActivity(activity.Activity):\n'
            '    levels = 3\n'
            '    def __init__(self, handle):\n'
            '        activity.Activity.__init__(self, handle)\n'
            '        self.score = 0\n'
            "        self.connect('destroy', self._gone_cb)\n"
            '    def draw(self):\n'
            '        self.metadata["score"] = self.score + self.levels\n'
            '        self.queue_draw()\n'
            '        self.set_title(self.get_id())\n'
            '        self.max_participants = self.get_canvas()\n'
            "        if hasattr(self, 'later'):\n"
            '            self.draw(self.later)\n'
        )
        issues = find_name_issues(source)
        self.assertEqual(1, len(issues), issues)
        self.assertIn('self._gone_cb is used on line 7', issues[0])

        # Names from a mixin or a nested class cannot be followed.
        self.assertEqual([], find_name_issues(source.replace(
            '(activity.Activity):', '(activity.Activity, object):')))

    def test_star_import_and_broken_source_are_left_alone(self):
        for source in ('from math import *\nvalue = sin(1)\n', 'def (:\n'):
            self.assertEqual([], find_name_issues(source))
            self.assertEqual((source, []), repair_names(source))

    def test_keeps_an_import_that_shares_its_line(self):
        source = (
            'from sugar3.graphics.style import BLACK; value = 1\n'
            'use = BLACK\n')
        repaired, _repairs = repair_names(source)
        ast.parse(repaired)
        self.assertEqual(source, repaired)


if __name__ == '__main__':
    unittest.main()
