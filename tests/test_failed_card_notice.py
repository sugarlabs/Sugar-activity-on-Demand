# Copyright (C) 2026 Sugar Labs
#
# SPDX-License-Identifier: GPL-3.0-or-later

import unittest

from ui.panel import CreateAIActivityPanel


class FailedCardNoticeTests(unittest.TestCase):

    def test_refinement_without_model_needs_model(self):
        self.assertTrue(CreateAIActivityPanel._error_needs_model(
            'Refinement needs a configured model that supports '
            'patch repair.'))

    def test_resume_without_model_needs_model(self):
        self.assertTrue(CreateAIActivityPanel._error_needs_model(
            'A configured model is required to continue repairing.'))

    def test_normal_failure_does_not_need_model(self):
        self.assertFalse(CreateAIActivityPanel._error_needs_model(
            'validation still failed'))
