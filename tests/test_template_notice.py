# Copyright (C) 2026 Sugar Labs
#
# SPDX-License-Identifier: GPL-3.0-or-later

import unittest
from types import SimpleNamespace

from ui.panel import CreateAIActivityPanel


class TestTemplateFallbackNotice(unittest.TestCase):
    @staticmethod
    def _messages(provider, plan=None):
        result = SimpleNamespace(
            spec=SimpleNamespace(name='Fraction Quest'),
            provider=provider)
        return CreateAIActivityPanel._build_generation_chat_messages(
            CreateAIActivityPanel, result, plan or {})

    def test_template_without_provider_adds_notice(self):
        messages = self._messages('local')
        self.assertEqual(2, len(messages))
        self.assertIn('no AI model is set up', messages[1])

    def test_template_after_provider_failure_says_model_did_not_answer(self):
        messages = self._messages(
            'local', {'provider_fallback_reason': 'HTTP 401'})
        self.assertEqual(2, len(messages))
        self.assertIn('did not answer', messages[1])

    def test_ai_provider_adds_no_notice(self):
        self.assertEqual(1, len(self._messages('openrouter')))


if __name__ == '__main__':
    unittest.main()
