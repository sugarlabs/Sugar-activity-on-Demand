# Copyright (C) 2026 Sugar Labs
#
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import unittest
from types import SimpleNamespace

from core.spec import ActivitySpec
from generation.codegen import build_codegen_system_prompt
from generation.codegen import build_codegen_user_prompt
from generation.prompts import build_system_prompt


class TestTokenOptimization(unittest.TestCase):

    def test_planning_references_bounded_for_token_budget(self):
        spec = ActivitySpec('Quiz', 'Build a math quiz.', 'logic_math', 'MIT')
        refs = [
            SimpleNamespace(title='Ref %d' % i, text='x ' * 2000)
            for i in range(6)
        ]
        prompt = build_system_prompt(spec, references=refs)
        self.assertIn('Reference 1 - Ref 0:', prompt)
        self.assertIn('Reference 3 - Ref 2:', prompt)
        self.assertNotIn('Reference 4 - Ref 3:', prompt)
        # Each reference is capped at 900 chars (plus title/header).
        ref_section = prompt.split('RETRIEVED SUGAR REFERENCES\n', 1)[1]
        ref_section = ref_section.split('\n\nReturn these JSON fields:', 1)[0]
        self.assertLess(len(ref_section), 3000)

    def test_codegen_system_prompt_filters_richness_examples_by_template(self):
        spec = ActivitySpec(
            'Quiz', 'A 5-question science quiz.', 'science', 'MIT',
            template='quiz',
        )
        prompt = build_codegen_system_prompt(spec, {'template': 'quiz'})
        self.assertIn('- Quiz:', prompt)
        self.assertNotIn('- Drawing:', prompt)
        self.assertNotIn('- Board game', prompt)
        self.assertNotIn('- Writing/narrative:', prompt)
        self.assertNotIn('- Two-learner / partner:', prompt)

    def test_codegen_system_prompt_includes_partner_example_when_requested(
            self):
        spec = ActivitySpec(
            'Quiz Duel', 'A two-player quiz game.', 'games', 'MIT',
            template='quiz',
        )
        prompt = build_codegen_system_prompt(spec, {'template': 'quiz'})
        self.assertIn('- Quiz:', prompt)
        self.assertIn('- Two-learner / partner:', prompt)

    def test_codegen_system_prompt_keeps_all_examples_for_auto_template(self):
        spec = ActivitySpec('Helper', 'A helper tool.', 'tools_utils', 'MIT')
        prompt = build_codegen_system_prompt(spec, {'template': 'auto'})
        for marker in (
            '- Drawing:', '- Quiz:', '- Board game',
            '- Writing/narrative:', '- Two-learner / partner:',
        ):
            self.assertIn(marker, prompt)

    def test_codegen_user_prompt_uses_compact_plan_json(self):
        spec = ActivitySpec('Quiz', 'A math quiz.', 'logic_math', 'MIT')
        plan = {'name': 'Quiz', 'template': 'quiz', 'features': ['a', 'b']}
        user_prompt = build_codegen_user_prompt(spec, plan)
        compact = json.dumps(plan, sort_keys=True, separators=(',', ':'))
        indented = json.dumps(plan, indent=2, sort_keys=True)
        self.assertIn(compact, user_prompt)
        self.assertNotIn(indented, user_prompt)
