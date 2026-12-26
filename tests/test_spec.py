# Copyright (C) 2026 Sugar Labs
#
# SPDX-License-Identifier: GPL-3.0-or-later

import unittest

from core.spec import ActivitySpec
from core.spec import name_from_prompt


class TestActivitySpec(unittest.TestCase):

    def test_valid_spec(self):
        spec = ActivitySpec(
            name='Fraction Quest',
            prompt='Create a game for practicing fractions.',
            category='logic_math',
            license_id='MIT',
        )
        self.assertEqual([], spec.validate())

    def test_reports_all_invalid_fields(self):
        spec = ActivitySpec('', '', 'unknown', 'unknown')
        errors = spec.validate()
        self.assertIn('Activity name is required.', errors)
        self.assertIn('Activity prompt is required.', errors)
        self.assertIn('Unknown activity category: unknown', errors)
        self.assertIn('Unknown activity license: unknown', errors)

    def test_dictionary_round_trip(self):
        original = ActivitySpec(
            name='Fraction Quest',
            prompt='Create a fractions activity.',
            category='logic_math',
            license_id='MIT',
            template='quiz',
            age_band='8-10',
            learner_goal='Recognize equivalent fractions.',
        )
        self.assertEqual(
            original,
            ActivitySpec.from_dict(original.to_dict()),
        )

    def test_science_and_language_categories_are_valid(self):
        for category in ('science', 'language'):
            spec = ActivitySpec(
                name='Explore Plants',
                prompt='Measure plant growth over time.',
                category=category,
                license_id='MIT',
            )
            self.assertEqual([], spec.validate())

    def test_multiple_learning_categories_round_trip_and_reach_prompt(self):
        spec = ActivitySpec(
            name='Science Challenge',
            prompt='Build a game about ecosystems.',
            category='science',
            categories=('science', 'games'),
            license_id='MIT',
        )
        self.assertEqual([], spec.validate())
        self.assertEqual(('science', 'games'), spec.learning_categories())
        self.assertEqual(
            spec, ActivitySpec.from_dict(spec.to_dict()))
        self.assertIn(
            'Selected discovery tags (context only; do not inject curriculum '
            'or mechanics absent from the idea): science, games',
            spec.to_prompt())

    def test_normalized_learning_categories_are_unique_and_keep_primary(self):
        spec = ActivitySpec(
            name='Mixed Activity',
            prompt='Build it.',
            category='science',
            categories=('games', 'science', 'games', 'unknown'),
            license_id='MIT',
        ).normalized()
        self.assertEqual(('science', 'games'), spec.categories)
        self.assertEqual(('science', 'games'), spec.learning_categories())
        self.assertEqual([], spec.validate())

    def test_normalized_coerces_unknown_soft_fields(self):
        spec = ActivitySpec(
            name='X' * 120,
            prompt='  Build something fun.  ',
            category='not-a-category',
            license_id='MIT',
            template='not-a-template',
            age_band='   ',
            code_size='huge',
        ).normalized()
        self.assertEqual('creation', spec.category)
        self.assertEqual('auto', spec.template)
        self.assertEqual('standard', spec.code_size)
        self.assertEqual('all', spec.age_band)
        self.assertEqual(80, len(spec.name))
        self.assertEqual([], spec.validate())

    def test_to_prompt_plain_prompt_has_no_requirements_section(self):
        spec = ActivitySpec(
            name='Fraction Quest',
            prompt='Create a fractions activity.',
            category='logic_math',
            license_id='MIT',
        )
        text = spec.to_prompt()
        self.assertIn('Learner idea: Create a fractions activity.', text)
        self.assertNotIn('Confirmed requirements', text)

    def test_to_prompt_splits_confirmed_requirements_into_constraints(self):
        enriched = ('Confirmed requirements:\n- Who plays?: Human vs AI\n\n'
                    'chess game')
        spec = ActivitySpec(
            name='Chess',
            prompt=enriched,
            category='games',
            license_id='MIT',
        )
        text = spec.to_prompt()
        # Base idea no longer carries the requirements block...
        self.assertIn('Learner idea: chess game', text)
        # ...which is now its own must-honor section with the answer.
        self.assertIn('Confirmed requirements (the learner explicitly chose',
                      text)
        self.assertIn('- Who plays?: Human vs AI', text)

    def test_name_from_prompt_ignores_instruction_words(self):
        self.assertEqual(
            'Fractions Quiz Children',
            name_from_prompt('Create a fractions quiz for children'),
        )

    def test_name_beyond_80_characters_produces_error(self):
        spec = ActivitySpec(
            name='A' * 80,
            prompt='Create a game for practicing fractions.',
            category='logic_math',
            license_id='MIT',
        )
        self.assertEqual([], spec.validate())
        spec = ActivitySpec(
            name='A' * 81,
            prompt='Create a game for practicing fractions.',
            category='logic_math',
            license_id='MIT',
        )
        self.assertIn(
            'Activity name must be 80 characters or fewer.',
            spec.validate(),
        )

    def test_prompt_beyond_max_prompt_length_produces_error(self):
        spec = ActivitySpec(
            name='Fraction Quest',
            prompt='A' * 12000,
            category='logic_math',
            license_id='MIT',
        )
        self.assertEqual([], spec.validate())
        spec = ActivitySpec(
            name='Fraction Quest',
            prompt='A' * 12001,
            category='logic_math',
            license_id='MIT',
        )
        self.assertIn(
            "Activity prompt must be 12000 characters or fewer.",
            spec.validate(),
        )

    def test_name_from_prompt_keeps_accented_words_whole(self):
        self.assertEqual(
            'Juego De Matemáticas Para',
            name_from_prompt('Juego de matemáticas para niños'),
        )

    def test_name_from_prompt_keeps_vowel_signs(self):
        self.assertEqual(
            'गणित का खेल',
            name_from_prompt('गणित का खेल'),
        )

    def test_name_from_prompt_drops_emoji_leftovers(self):
        # \u2600\ufe0f is a sun emoji, \u2764\ufe0f is a red heart.
        self.assertEqual(
            'Weather Game',
            name_from_prompt('Make a \u2600\ufe0f weather game'),
        )
        self.assertEqual(
            'Learning Activity',
            name_from_prompt('\u2764\ufe0f'),
        )

    def test_name_from_prompt_drops_marks_after_a_quote(self):
        self.assertEqual(
            'Weather',
            name_from_prompt("'\ufe0f weather"),
        )

    def test_name_from_prompt_keeps_joined_words_whole(self):
        # \u200c is the zero-width non-joiner used inside Persian words.
        self.assertEqual(
            'بازی\u200cهای ریاضی',
            name_from_prompt('بازی\u200cهای ریاضی'),
        )

    def test_name_from_prompt_removes_soft_hyphens(self):
        self.assertEqual(
            'Mathematik',
            name_from_prompt('Mathe\u00admatik'),
        )

    def test_name_from_prompt_shortens_at_a_word_boundary(self):
        word = 'x' * 30
        self.assertEqual(
            ' '.join([word.capitalize()] * 2),
            name_from_prompt(' '.join([word] * 3)),
        )
