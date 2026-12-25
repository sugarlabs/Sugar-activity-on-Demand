# Copyright (C) 2026 Sugar Labs
#
# SPDX-License-Identifier: GPL-3.0-or-later

import ast
import unittest

from core.spec import ActivitySpec
from generation.templates import render_activity_source


class TestTemplateText(unittest.TestCase):
    def test_narrative_preserves_unicode_in_python_literals(self):
        spec = ActivitySpec(
            name='चाँद 🌙',
            prompt='Write "🌍" on a new line.\u2028Then draw a \\.',
            category='creation',
            license_id='MIT',
            template='narrative',
        )
        plan = {
            'template': 'narrative',
            'learner_goal': 'Describe the sky 🔭',
            'learner_steps': ["Draw tonight's 🌙"],
        }

        # Read the values Python will pass to GTK without starting a display.
        tree = ast.parse(render_activity_source(spec, plan))
        constants = {
            node.targets[0].id: ast.literal_eval(node.value)
            for node in tree.body if isinstance(node, ast.Assign)
        }
        self.assertEqual(constants['ACTIVITY_TITLE'], spec.name)
        self.assertEqual(constants['LEARNER_GOAL'], plan['learner_goal'])
        self.assertEqual(constants['LEARNER_STEPS'], plan['learner_steps'])

        starters = [
            node.args[0].value for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == 'set_text'
            and isinstance(node.args[0], ast.Constant)
        ]
        self.assertEqual(starters, [spec.prompt])
