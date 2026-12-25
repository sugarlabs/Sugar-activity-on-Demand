# Copyright (C) 2026 Sugar Labs
#
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import hashlib
import os
import shutil
import tempfile
import unittest
from unittest import mock

from generation.generator import enrich_plan
from llm.providers import ProviderError
from llm.providers import ProviderImageUnsupportedError
from generation.pipeline import generate_activity
from generation.pipeline import PipelineError
from generation.pipeline import refine_activity
from generation.pipeline import _request_initial_activity_source
from generation.pipeline import _actual_refinement_request
from core.spec import ActivitySpec
from generation.templates import render_activity_source


class _FakeProvider:
    name = 'fake'
    model = 'fake-1'

    def generate_plan(self, system_prompt, user_prompt, timeout=45):
        if 'Sugar Activity API reference' not in system_prompt:
            raise AssertionError('Missing Sugar reference')
        return {
            'template': 'quiz',
            'activity_kind': 'partner fraction lab',
            'summary': 'A generated fractions quiz.',
            'learner_goal': 'Explain one fraction strategy.',
            'learner_steps': ['Try', 'Explain', 'Remix'],
            'interaction_model': 'Partners build, compare, and explain.',
            'ui_regions': ['Builder', 'Comparison', 'Reflection'],
            'state_schema': 'Saved answers and explanations.',
            'word_bank': ['fraction', 'numerator'],
        }


class _FailingProvider:
    name = 'failing'
    model = 'failing-1'

    def generate_plan(self, system_prompt, user_prompt, timeout=45):
        raise ProviderError('offline for test')


class _LeakyFailingProvider:
    name = 'leaky'
    model = 'leaky-1'

    def __init__(self):
        self._api_key = 'pipeline-secret-key'

    def generate_plan(self, system_prompt, user_prompt, timeout=45):
        raise ProviderError(
            'Provider echoed %s in an error.' % self._api_key
        )


class _CodegenProvider(_FakeProvider):

    def __init__(self, source):
        self.source = source
        self.codegen_calls = 0

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=90, stream_callback=None):
        self.codegen_calls += 1
        self.codegen_prompt = user_prompt
        if 'complete Python source for activity.py' not in system_prompt:
            raise AssertionError('Missing code generation instructions')
        return self.source


class _StreamingCodegenProvider(_FakeProvider):
    """Provider that emits the source as several streamed chunks."""

    def __init__(self, source, chunk_size=200):
        self.source = source
        self.chunk_size = chunk_size
        self.codegen_calls = 0
        self.observed_partials = []

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=90, stream_callback=None):
        self.codegen_calls += 1
        accumulated = ''
        for index in range(0, len(self.source), self.chunk_size):
            accumulated += self.source[index:index + self.chunk_size]
            if stream_callback is not None:
                stream_callback(accumulated)
        return self.source


class _RetryCodegenProvider(_FakeProvider):

    def __init__(self, source):
        self.source = source.replace(
            'class GeneratedActivity(activity.Activity):',
            'class GeneratedActivity(object):',
            1,
        )
        assert self.source != source
        self.codegen_calls = 0
        self.repair_calls = 0

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=90):
        self.codegen_calls += 1
        return self.source

    def generate_text(self, system_prompt, user_prompt, timeout=120,
                      stream_callback=None):
        self.repair_calls += 1
        if 'Generated source must define exactly one Activity subclass' \
                not in user_prompt:
            raise AssertionError('Missing validation feedback')
        return (
            '<<<<<<< SEARCH\n'
            'class GeneratedActivity(object):\n'
            '=======\n'
            'class GeneratedActivity(activity.Activity):\n'
            '>>>>>>> REPLACE'
        )


class _QualityRetryCodegenProvider(_FakeProvider):

    def __init__(self, source, search, replace):
        self.source = source
        self.search = search
        self.replace = replace
        self.codegen_calls = 0
        self.repair_calls = 0

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=90):
        self.codegen_calls += 1
        return self.source

    def generate_text(self, system_prompt, user_prompt, timeout=120,
                      stream_callback=None):
        self.repair_calls += 1
        if 'Drawing requests must use a Gtk.DrawingArea' not in user_prompt:
            raise AssertionError('Missing prompt-specific validation feedback')
        return (
            '<<<<<<< SEARCH\n%s\n=======\n%s\n>>>>>>> REPLACE'
            % (self.search, self.replace)
        )


class _FullRegenRepairProvider(_RetryCodegenProvider):

    def generate_text(self, system_prompt, user_prompt, timeout=120,
                      stream_callback=None):
        self.repair_calls += 1
        return 'FULLREGEN'


class _InterruptedStreamingRepairProvider(_RetryCodegenProvider):

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=90, stream_callback=None):
        self.codegen_calls += 1
        if stream_callback is not None:
            stream_callback(self.source)
        raise ProviderError('stream disconnected after source')


class _LeakyStreamingProvider(_FakeProvider):

    def __init__(self, source, secret):
        self.source = source + '\n# leaked-value: %s\n' % secret
        self.api_key = secret
        self.codegen_calls = 0

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=90, stream_callback=None):
        self.codegen_calls += 1
        if stream_callback is not None:
            stream_callback(self.source)
        return self.source


class _RuntimeCrashRetryProvider(_FakeProvider):
    """First source passes static checks but crashes when run."""

    def __init__(self, clean_source):
        self.clean_source = clean_source
        self.crashing_source = clean_source.replace(
            'self._build_canvas()',
            'self._build_canvas()\n'
            '        raise RuntimeError("boom-at-runtime")',
            1,
        )
        assert self.crashing_source != clean_source
        self.codegen_calls = 0
        self.repair_calls = 0
        self.observed_repair_prompts = []

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=90):
        self.codegen_calls += 1
        return self.crashing_source

    def generate_text(self, system_prompt, user_prompt, timeout=120,
                      stream_callback=None):
        self.repair_calls += 1
        self.observed_repair_prompts.append(user_prompt)
        return (
            '<<<<<<< SEARCH\n'
            '        self._build_canvas()\n'
            '        raise RuntimeError("boom-at-runtime")\n'
            '=======\n'
            '        self._build_canvas()\n'
            '>>>>>>> REPLACE'
        )


class _SequencedRefineProvider(_FakeProvider):
    model = 'repair-sequence-1'

    def __init__(self, responses):
        self.responses = list(responses)
        self.repair_calls = 0
        self.prompts = []

    def generate_text(self, system_prompt, user_prompt, timeout=120,
                      stream_callback=None):
        self.repair_calls += 1
        self.prompts.append((system_prompt, user_prompt))
        if not self.responses:
            raise AssertionError('Unexpected extra repair request')
        return self.responses.pop(0)


class _CriticOkProvider(_CodegenProvider):
    """Codegen provider whose critic review replies OK."""

    def __init__(self, source):
        _CodegenProvider.__init__(self, source)
        self.critic_calls = 0

    def generate_text(self, system_prompt, user_prompt, timeout=120,
                      stream_callback=None):
        if 'reviewing a Sugar activity' not in system_prompt:
            raise AssertionError('Expected the critic system prompt')
        self.critic_calls += 1
        return 'OK'


class _IconDrawingProvider(_CodegenProvider):
    """Codegen provider that also draws the activity icon."""

    ICON_SVG = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="55" height="55" '
        'viewBox="0 0 55 55">\n'
        '  <path d="M27 8 L35 30 L27 26 L19 30 Z" fill="&fill_color;" '
        'stroke="&stroke_color;" stroke-width="3" '
        'stroke-linejoin="round"/>\n'
        '</svg>'
    )

    def __init__(self, source):
        _CodegenProvider.__init__(self, source)
        self.icon_calls = 0

    def generate_text(self, system_prompt, user_prompt, timeout=120,
                      stream_callback=None):
        if 'draw icons for Sugar' not in system_prompt:
            raise AssertionError('Expected the icon system prompt')
        self.icon_calls += 1
        return self.ICON_SVG


class _FailingCodegenProvider(_FakeProvider):

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=90):
        raise ProviderError('codegen offline for test')


class _EnhancingCodegenProvider(_CodegenProvider):
    """Codegen provider that also supports prompt enhancement."""

    ENHANCED = (
        'A fractions quiz where learners pick equivalent fractions.\n'
        '- Tap the fraction card that matches the target\n'
        '- Score panel and streak counter\n'
        '- Wins after ten correct answers\n'
        '- Practices equivalent fractions\n'
        '- Saves score history to the Journal')

    def __init__(self, source, fail_enhance=False):
        _CodegenProvider.__init__(self, source)
        self.enhance_calls = 0
        self.observed_plan_prompts = []
        self.fail_enhance = fail_enhance

    def generate_text(self, system_prompt, user_prompt, timeout=120,
                      stream_callback=None):
        self.enhance_calls += 1
        if self.fail_enhance:
            raise ProviderError('enhancer offline')
        if 'Sugar (GTK3) learning activity' not in system_prompt:
            raise AssertionError('Missing enhancement instructions')
        return self.ENHANCED

    def generate_plan(self, system_prompt, user_prompt, timeout=45):
        self.observed_plan_prompts.append(user_prompt)
        return _CodegenProvider.generate_plan(
            self, system_prompt, user_prompt, timeout)


class TestAodPipeline(unittest.TestCase):

    def setUp(self):
        self._feature_flags = mock.patch.dict(os.environ, {
            'AOD_RUNTIME_CHECK': 'off',
            'AOD_CRITIC': 'off',
            'AOD_AI_ICON': 'off',
        })
        self._feature_flags.start()
        self.output_root = tempfile.mkdtemp(prefix='aod-pipeline-test-')
        self.spec = ActivitySpec(
            'Fraction Quest',
            'Make a fractions quiz.',
            'logic_math',
            'MIT',
        )

    def tearDown(self):
        shutil.rmtree(self.output_root)
        self._feature_flags.stop()

    def test_legacy_wrapped_refinement_uses_only_latest_request(self):
        wrapped = (
            'Original learner request:\nBuild a swimming game.\n\n'
            'Current activity.py excerpt:\nold source\n\n'
            'Refinement request:\nFix the arrow-key controls.')
        self.assertEqual(
            'Fix the arrow-key controls.',
            _actual_refinement_request(wrapped))

    def test_provider_plan_runs_end_to_end(self):
        events = []
        provider = _CodegenProvider(_valid_activity_source(self.spec))
        result = generate_activity(
            self.spec,
            self.output_root,
            provider=provider,
            progress_cb=lambda *event: events.append(event),
        )
        self.assertEqual('fake', result.provider)
        self.assertEqual('quiz', result.plan['template'])
        self.assertEqual('partner fraction lab', result.plan['activity_kind'])
        self.assertEqual(
            'Partners build, compare, and explain.',
            result.plan['interaction_model'],
        )
        self.assertEqual(
            ['Builder', 'Comparison', 'Reflection'],
            result.plan['ui_regions'],
        )
        self.assertTrue(os.path.isfile(result.bundle_path))
        self.assertEqual('ready', events[-1][0])
        fractions = [event[1] for event in events]
        self.assertEqual(sorted(fractions), fractions)

        with open(
                os.path.join(result.project_path, 'aod_plan.json'),
                encoding='utf-8') as plan_file:
            saved_plan = json.load(plan_file)
        self.assertEqual('fake', saved_plan['provider'])
        self.assertFalse(saved_plan['reference_image_supplied'])
        self.assertFalse(saved_plan['reference_brief_supplied'])

    def test_plan_records_reference_delivery_without_persisting_pixels(self):
        spec = ActivitySpec(
            'Reference Quest',
            'Student request:\nBuild this.\n\nReference image brief:\n'
            '- Layout: left tools, center canvas, right challenge',
            'creation',
            'MIT',
        )
        private_pixels = b'private-reference-pixels-must-not-be-saved'
        provider = _CodegenProvider(_valid_activity_source(spec))

        result = generate_activity(
            spec,
            self.output_root,
            provider=provider,
            enhance=False,
            reference_image_data=private_pixels,
            reference_image_mime_type='image/png',
        )

        self.assertTrue(result.plan['reference_image_supplied'])
        self.assertTrue(result.plan['reference_brief_supplied'])
        with open(os.path.join(result.project_path, 'aod_plan.json'),
                  encoding='utf-8') as plan_file:
            saved_text = plan_file.read()
        self.assertNotIn(private_pixels.decode('ascii'), saved_text)

    def test_initial_source_adapter_ignores_positional_only_optionals(self):
        def generate_source(system_prompt, user_prompt,
                            stream_callback=None, max_output_tokens=None, /):
            self.assertIsNone(stream_callback)
            self.assertIsNone(max_output_tokens)
            return 'candidate source'

        source = _request_initial_activity_source(
            generate_source, 'system', 'user', lambda value: None, 4000)
        self.assertEqual('candidate source', source)

    def test_initial_source_adapter_forwards_image_and_falls_back_to_brief(self):
        calls = []

        def generate_source(system_prompt, user_prompt,
                            stream_callback=None, max_output_tokens=None,
                            image_data=None, image_mime_type=''):
            calls.append((image_data, image_mime_type))
            if image_data:
                raise ProviderImageUnsupportedError('text-only route')
            return 'candidate from analyzed reference brief'

        source = _request_initial_activity_source(
            generate_source,
            'system',
            'user prompt containing Reference image brief',
            lambda value: None,
            4000,
            reference_image_data=b'normalized-pixels',
            reference_image_mime_type='image/png',
        )

        self.assertEqual('candidate from analyzed reference brief', source)
        self.assertEqual([
            (b'normalized-pixels', 'image/png'),
            (None, ''),
        ], calls)

    def test_short_prompt_is_enhanced_before_planning(self):
        events = []
        provider = _EnhancingCodegenProvider(
            _valid_activity_source(self.spec))

        result = generate_activity(
            self.spec,
            self.output_root,
            provider=provider,
            progress_cb=lambda *event: events.append(event),
        )

        self.assertEqual(1, provider.enhance_calls)
        stages = [event[0] for event in events]
        self.assertIn('enhancing', stages)
        self.assertLess(stages.index('enhancing'), stages.index('planning'))
        metadata_events = [
            event[3] for event in events
            if len(event) > 3 and isinstance(event[3], dict)]
        self.assertTrue(any(
            meta.get('enhanced_prompt') == provider.ENHANCED
            for meta in metadata_events))
        self.assertIn(provider.ENHANCED.splitlines()[0],
                      provider.observed_plan_prompts[0])
        self.assertEqual('Make a fractions quiz.',
                         result.plan['original_prompt'])
        self.assertEqual(provider.ENHANCED, result.plan['enhanced_prompt'])
        self.assertEqual(provider.ENHANCED, result.spec.prompt)

    def test_enhancement_disabled_skips_enhancer(self):
        provider = _EnhancingCodegenProvider(
            _valid_activity_source(self.spec))
        result = generate_activity(
            self.spec,
            self.output_root,
            provider=provider,
            enhance=False,
        )
        self.assertEqual(0, provider.enhance_calls)
        self.assertNotIn('enhanced_prompt', result.plan)

    def test_detailed_prompt_skips_enhancer(self):
        provider = _EnhancingCodegenProvider(
            _valid_activity_source(self.spec))
        long_spec = ActivitySpec(
            'Fraction Quest',
            'Make a fractions quiz. ' + 'Learners compare cards. ' * 25,
            'logic_math',
            'MIT',
        )
        generate_activity(
            long_spec,
            self.output_root,
            provider=provider,
        )
        self.assertEqual(0, provider.enhance_calls)

    def test_enhancer_failure_falls_back_to_original_prompt(self):
        provider = _EnhancingCodegenProvider(
            _valid_activity_source(self.spec), fail_enhance=True)
        result = generate_activity(
            self.spec,
            self.output_root,
            provider=provider,
        )
        self.assertEqual(1, provider.enhance_calls)
        self.assertNotIn('enhanced_prompt', result.plan)
        self.assertIn('Make a fractions quiz.',
                      provider.observed_plan_prompts[0])

    def test_provider_rag_search_is_not_template_filtered(self):
        search_calls = []

        def fake_search(query, limit=5, template='', corpus=None):
            search_calls.append({
                'query': query,
                'limit': limit,
                'template': template,
            })
            return []

        with mock.patch('generation.pipeline.search', fake_search):
            generate_activity(
                self.spec,
                self.output_root,
                provider=_CodegenProvider(_valid_activity_source(self.spec)),
                use_rag=True,
            )

        self.assertEqual('', search_calls[0]['template'])
        self.assertGreaterEqual(search_calls[0]['limit'], 6)

    def test_provider_rag_query_adds_mechanics_without_replacing_prompt(self):
        search_calls = []

        def fake_search(query, limit=5, template='', corpus=None):
            search_calls.append(query)
            return []

        race = ActivitySpec(
            'Swim Race',
            'Make a swimming race with obstacles and arrow keys.',
            'games',
            'MIT',
        )
        with mock.patch('generation.pipeline.search', fake_search):
            generate_activity(
                race,
                self.output_root,
                provider=_CodegenProvider(_valid_activity_source(race)),
                use_rag=True,
                enhance=False,
            )

        self.assertIn(race.prompt, search_calls[0])
        self.assertIn('keyboard controls animation loop', search_calls[0])

    def test_provider_failure_fails_without_template_fallback(self):
        with self.assertRaises(PipelineError) as raised:
            generate_activity(
                self.spec,
                self.output_root,
                provider=_FailingProvider(),
            )

        self.assertIn('Provider did not answer', str(raised.exception))
        self.assertIn('offline for test', str(raised.exception))

    def test_provider_key_is_redacted_from_persisted_error(self):
        provider = _LeakyFailingProvider()
        with self.assertRaises(PipelineError) as raised:
            generate_activity(
                self.spec,
                self.output_root,
                provider=provider,
            )

        message = str(raised.exception)
        self.assertNotIn(provider._api_key, message)
        self.assertIn('[redacted]', message)

    def test_provider_codegen_source_is_used(self):
        provider = _CodegenProvider(_valid_activity_source(self.spec))

        result = generate_activity(
            self.spec,
            self.output_root,
            provider=provider,
        )

        self.assertEqual('provider', result.plan['code_source'])
        self.assertEqual(1, provider.codegen_calls)
        self.assertIn('# provider-codegen-marker', result.files['activity.py'])

    def test_local_codegen_keeps_controls_guidance_with_request(self):
        for name in ('ollama', 'local-server', 'openai'):
            with self.subTest(provider=name):
                provider = _CodegenProvider(_valid_activity_source(self.spec))
                provider.name = name
                generate_activity(
                    self.spec, self.output_root, provider=provider)
                self.assertEqual(
                    name != 'openai',
                    'Gtk.Button(label=...)' in provider.codegen_prompt)

    def test_provider_codegen_reports_draft_source_progress(self):
        events = []
        provider = _CodegenProvider(_valid_activity_source(self.spec))

        generate_activity(
            self.spec,
            self.output_root,
            provider=provider,
            progress_cb=lambda *event: events.append(event),
        )

        draft_events = [
            event for event in events
            if len(event) == 4 and
            isinstance(event[3], dict) and
            event[3].get('draft_activity_source')
        ]
        self.assertEqual(1, len(draft_events))
        self.assertIn(
            '# provider-codegen-marker',
            draft_events[0][3]['draft_activity_source'],
        )

    def test_provider_codegen_retries_after_validation_error(self):
        provider = _RetryCodegenProvider(_valid_activity_source(self.spec))

        result = generate_activity(
            self.spec,
            self.output_root,
            provider=provider,
            enhance=False,
        )

        self.assertEqual('provider', result.plan['code_source'])
        self.assertEqual(1, provider.codegen_calls)
        self.assertEqual(1, provider.repair_calls)
        self.assertEqual(1, result.plan['codegen_attempts'])
        self.assertEqual(1, result.plan['repair_attempts'])
        self.assertEqual('repaired', result.plan['repair_status'])
        stored_events = result.plan['repair_history']
        self.assertTrue(any(event.get('patch_hashes')
                            for event in stored_events))
        self.assertTrue(all('patches' not in event
                            for event in stored_events))

    def test_provider_codegen_failure_fails_without_template_fallback(self):
        with self.assertRaises(PipelineError) as raised:
            generate_activity(
                self.spec,
                self.output_root,
                provider=_FailingCodegenProvider(),
            )

        self.assertIn('Provider could not repair activity code',
                      str(raised.exception))
        self.assertIn('codegen offline for test', str(raised.exception))

    def test_failed_candidate_never_regenerates_or_uses_template_fallback(
            self):
        events = []
        provider = _FullRegenRepairProvider(
            _valid_activity_source(self.spec))

        with self.assertRaises(PipelineError) as raised:
            generate_activity(
                self.spec,
                self.output_root,
                provider=provider,
                enhance=False,
                template_fallback=True,
                progress_cb=lambda *event: events.append(event),
            )

        self.assertIn('could not repair activity code',
                      str(raised.exception).lower())
        self.assertEqual(1, provider.codegen_calls)
        self.assertGreaterEqual(provider.repair_calls, 1)
        initial_sources = [
            event[3]['draft_activity_source']
            for event in events
            if len(event) == 4 and isinstance(event[3], dict) and
            event[3].get('initial_activity_source')
        ]
        self.assertEqual(1, len(initial_sources))
        self.assertIn('class GeneratedActivity(object):', initial_sources[0])
        self.assertFalse(os.listdir(self.output_root))

    def test_interrupted_stream_repairs_preserved_candidate(self):
        provider = _InterruptedStreamingRepairProvider(
            _valid_activity_source(self.spec))

        result = generate_activity(
            self.spec,
            self.output_root,
            provider=provider,
            enhance=False,
            template_fallback=True,
        )

        self.assertEqual(1, provider.codegen_calls)
        self.assertEqual(1, provider.repair_calls)
        self.assertEqual('provider', result.plan['code_source'])
        self.assertEqual('repaired', result.plan['repair_status'])
        self.assertIn('class GeneratedActivity(activity.Activity):',
                      result.files['activity.py'])

    def test_streamed_and_final_source_redact_public_api_key(self):
        secret = 'public-provider-secret-key'
        provider = _LeakyStreamingProvider(
            _valid_activity_source(self.spec), secret)
        events = []

        result = generate_activity(
            self.spec,
            self.output_root,
            provider=provider,
            enhance=False,
            progress_cb=lambda *event: events.append(event),
        )

        self.assertNotIn(secret, result.files['activity.py'])
        self.assertNotIn(secret, json.dumps(result.plan))
        self.assertNotIn(secret, repr(events))
        self.assertIn('[redacted]', result.files['activity.py'])

    def test_provider_codegen_streams_partial_source_to_progress_cb(self):
        source = _valid_activity_source(self.spec)
        provider = _StreamingCodegenProvider(source, chunk_size=400)
        drafts = []

        def progress_cb(stage, fraction, message, metadata=None):
            if isinstance(metadata, dict) and \
                    metadata.get('codegen_streaming'):
                drafts.append(metadata.get('draft_activity_source', ''))

        generate_activity(
            self.spec,
            self.output_root,
            provider=provider,
            progress_cb=progress_cb,
        )

        # At least one streamed draft should reach the progress callback,
        # and the latest streamed text should be a prefix of the final
        # accepted source (so the UI shows real partial code).
        self.assertGreaterEqual(len(drafts), 1)
        for draft in drafts:
            self.assertTrue(source.startswith(draft))
        self.assertTrue(len(drafts[-1]) > 0)

    def test_template_fallback_recovers_when_codegen_fails(self):
        result = generate_activity(
            self.spec,
            self.output_root,
            provider=_FailingCodegenProvider(),
            template_fallback=True,
        )

        self.assertEqual(
            'template_after_codegen_failure',
            result.plan['code_source'],
        )
        self.assertIn('codegen_fallback_reason', result.plan)
        self.assertIn(
            'codegen offline for test',
            result.plan['codegen_fallback_reason'],
        )
        self.assertTrue(os.path.isfile(
            os.path.join(result.project_path, 'activity.py')
        ))

    def test_template_fallback_recovers_when_plan_fails(self):
        result = generate_activity(
            self.spec,
            self.output_root,
            provider=_FailingProvider(),
            template_fallback=True,
        )

        self.assertEqual('local', result.provider)
        self.assertTrue(os.path.isfile(
            os.path.join(result.project_path, 'activity.py')
        ))

    def test_provider_codegen_retries_generic_source_for_prompt(self):
        spec = ActivitySpec(
            'Draw Together',
            'Make an activity where two students can draw together.',
            'creation',
            'MIT',
        )
        specific_plan = enrich_plan(spec, {
            'template': 'canvas',
            'summary': 'A drawing canvas for Student A and Student B.',
            'learner_goal': 'Students draw together.',
            'learner_steps': ['Student A draws', 'Student B draws'],
            'interaction_model': 'Students switch turns and draw together.',
        })
        specific_source = render_activity_source(spec, specific_plan) + \
            '\n# Student A and Student B switch turns together.\n'
        broken_line = '        self._drawing = Gtk.Box()'
        fixed_line = '        self._drawing = Gtk.DrawingArea()'
        broken_source = specific_source.replace(fixed_line, broken_line, 1)
        self.assertNotEqual(specific_source, broken_source)
        provider = _QualityRetryCodegenProvider(
            broken_source, broken_line, fixed_line)

        result = generate_activity(
            spec,
            self.output_root,
            provider=provider,
            enhance=False,
        )

        self.assertEqual('provider', result.plan['code_source'])
        self.assertEqual(1, provider.codegen_calls)
        self.assertEqual(1, provider.repair_calls)
        self.assertIn('DrawingArea', result.files['activity.py'])

    def test_critic_round_runs_after_accepted_source(self):
        provider = _CriticOkProvider(_valid_activity_source(self.spec))
        with mock.patch.dict(os.environ, {'AOD_CRITIC': 'on'}):
            result = generate_activity(
                self.spec,
                self.output_root,
                provider=provider,
                enhance=False,
            )
        self.assertEqual(1, provider.critic_calls)
        self.assertEqual('ok', result.plan['critic'])
        self.assertEqual('provider', result.plan['code_source'])

    def test_ai_icon_is_used_when_provider_draws_one(self):
        provider = _IconDrawingProvider(_valid_activity_source(self.spec))
        with mock.patch.dict(os.environ, {'AOD_AI_ICON': 'on'}):
            result = generate_activity(
                self.spec,
                self.output_root,
                provider=provider,
                enhance=False,
            )
        self.assertEqual(1, provider.icon_calls)
        self.assertEqual('ai', result.plan['icon_source'])
        icon_path = os.path.join(result.project_path, 'activity',
                                 'activity.svg')
        with open(icon_path, encoding='utf-8') as icon_file:
            svg = icon_file.read()
        self.assertIn('M27 8 L35 30', svg)
        self.assertIn('<!ENTITY stroke_color', svg)

    def test_icon_falls_back_when_provider_cannot_draw(self):
        provider = _CodegenProvider(_valid_activity_source(self.spec))
        with mock.patch.dict(os.environ, {'AOD_AI_ICON': 'on'}):
            result = generate_activity(
                self.spec,
                self.output_root,
                provider=provider,
            )
        self.assertEqual('generated', result.plan['icon_source'])
        icon_path = os.path.join(result.project_path, 'activity',
                                 'activity.svg')
        with open(icon_path, encoding='utf-8') as icon_file:
            svg = icon_file.read()
        self.assertIn('<!ENTITY stroke_color', svg)
        self.assertNotIn('M27 8 L35 30', svg)

    def test_runtime_check_marker_recorded_when_disabled(self):
        provider = _CodegenProvider(_valid_activity_source(self.spec))
        with mock.patch.dict(os.environ, {'AOD_RUNTIME_CHECK': 'off'}):
            result = generate_activity(
                self.spec,
                self.output_root,
                provider=provider,
            )
        self.assertEqual('skipped: disabled', result.plan['runtime_check'])
        self.assertEqual('runtime_unverified',
                         result.plan['verification_status'])

    def test_refinement_repairs_invalid_patch_without_full_generation(self):
        current_plan = enrich_plan(
            self.spec,
            _FakeProvider().generate_plan('Sugar Activity API reference', ''),
        )
        current_source = _valid_activity_source(self.spec)
        # The repair provider is deliberately BLIND to the requested marker:
        # its repair patch only fixes the broken base class.  The requested
        # change must still survive because repair continues from the
        # candidate that carried it, not from the pristine parent.
        provider = _SequencedRefineProvider([
            # First refinement patch carries the requested marker but breaks
            # static validation (the subclass is dropped), so its gate fails.
            (
                '<<<<<<< SEARCH\n'
                'class GeneratedActivity(activity.Activity):\n'
                '=======\n'
                'class GeneratedActivity(object):\n'
                '    # requested-refinement-marker\n'
                '>>>>>>> REPLACE'
            ),
            # Repair patch restores the subclass only; it never re-emits the
            # marker.  A pre-fix repair (reset to parent) would silently lose
            # the change and this SEARCH would not even match the parent.
            (
                '<<<<<<< SEARCH\n'
                'class GeneratedActivity(object):\n'
                '=======\n'
                'class GeneratedActivity(activity.Activity):\n'
                '>>>>>>> REPLACE'
            ),
        ])

        with mock.patch.dict(os.environ, {'AOD_RUNTIME_CHECK': 'off'}):
            result = refine_activity(
                self.spec,
                current_source,
                current_plan,
                self.output_root,
                provider=provider,
                package_bundle=False,
            )

        self.assertEqual(2, provider.repair_calls)
        self.assertEqual('repair_loop', result.plan['refine_method'])
        self.assertEqual(1, result.plan['repair_attempts'])
        final_source = result.files['activity.py']
        self.assertIn('# requested-refinement-marker', final_source)
        self.assertIn('class GeneratedActivity(activity.Activity):',
                      final_source)
        self.assertNotIn('class GeneratedActivity(object):', final_source)
        self.assertEqual(
            _source_digest(current_source),
            result.plan['parent_source_hash'],
        )
        # The repair prompt states the requested change so a real model could
        # re-derive it rather than only chasing the diagnostics.
        self.assertIn(self.spec.prompt, provider.prompts[1][1])

    def test_refinement_refuses_complete_file_patch_then_repairs_parent(self):
        current_plan = enrich_plan(
            self.spec,
            _FakeProvider().generate_plan('Sugar Activity API reference', ''),
        )
        current_source = _valid_activity_source(self.spec)
        replacement = current_source.replace(
            '# provider-codegen-marker', '# forbidden-whole-file-marker')
        whole_file_response = (
            '<<<<<<< SEARCH\n%s\n=======\n%s\n>>>>>>> REPLACE'
            % (current_source.rstrip(), replacement.rstrip())
        )
        focused_response = (
            '<<<<<<< SEARCH\n'
            'class GeneratedActivity(activity.Activity):\n'
            '=======\n'
            'class GeneratedActivity(activity.Activity):\n'
            '    # focused-repair-marker\n'
            '>>>>>>> REPLACE'
        )
        provider = _SequencedRefineProvider([
            whole_file_response, focused_response])

        result = refine_activity(
            self.spec,
            current_source,
            current_plan,
            self.output_root,
            provider=provider,
            package_bundle=False,
        )

        self.assertEqual(2, provider.repair_calls)
        self.assertNotIn('# forbidden-whole-file-marker',
                         result.files['activity.py'])
        self.assertIn('# focused-repair-marker', result.files['activity.py'])

    def test_refinement_refuses_credential_bearing_patch(self):
        current_plan = enrich_plan(
            self.spec,
            _FakeProvider().generate_plan('Sugar Activity API reference', ''),
        )
        current_source = _valid_activity_source(self.spec)
        secret = 'refinement-secret-key'
        provider = _SequencedRefineProvider([
            (
                '<<<<<<< SEARCH\n'
                'class GeneratedActivity(activity.Activity):\n'
                '=======\n'
                'class GeneratedActivity(activity.Activity):\n'
                '    # %s\n'
                '>>>>>>> REPLACE' % secret
            ),
            (
                '<<<<<<< SEARCH\n'
                'class GeneratedActivity(activity.Activity):\n'
                '=======\n'
                'class GeneratedActivity(activity.Activity):\n'
                '    # safe-refinement-marker\n'
                '>>>>>>> REPLACE'
            ),
        ])
        provider.api_key = secret

        result = refine_activity(
            self.spec,
            current_source,
            current_plan,
            self.output_root,
            provider=provider,
            package_bundle=False,
        )

        self.assertNotIn(secret, result.files['activity.py'])
        self.assertNotIn(secret, json.dumps(result.plan))
        self.assertIn('# safe-refinement-marker', result.files['activity.py'])

    def test_provider_codegen_retries_after_runtime_crash(self):
        provider = _RuntimeCrashRetryProvider(
            _valid_activity_source(self.spec))
        with mock.patch(
                'generation.pipeline.run_runtime_check',
                side_effect=[
                    (False, 'boom-at-runtime during startup'),
                    (True, 'passed'),
                ]):
            result = generate_activity(
                self.spec,
                self.output_root,
                provider=provider,
                enhance=False,
            )
        self.assertEqual(1, provider.codegen_calls)
        self.assertEqual(1, provider.repair_calls)
        self.assertIn('runtime_check',
                      provider.observed_repair_prompts[0])
        self.assertIn('boom-at-runtime',
                      provider.observed_repair_prompts[0])
        self.assertEqual('provider', result.plan['code_source'])
        self.assertEqual('passed', result.plan['runtime_check'])

    def test_resume_repair_repairs_preserved_draft(self):
        from generation.pipeline import resume_repair

        current_plan = enrich_plan(
            self.spec,
            _FakeProvider().generate_plan('Sugar Activity API reference', ''),
        )
        good = _valid_activity_source(self.spec)
        draft = good.replace(
            'class GeneratedActivity(activity.Activity):',
            'class GeneratedActivity(object):')
        diagnostics = {
            'stage': 'static_validation',
            'errors': ['Generated source must define exactly one Activity '
                       'subclass.'],
            'warnings': [],
        }
        provider = _SequencedRefineProvider([
            '<<<<<<< SEARCH\n'
            'class GeneratedActivity(object):\n'
            '=======\n'
            'class GeneratedActivity(activity.Activity):\n'
            '>>>>>>> REPLACE'
        ])

        result = resume_repair(
            self.spec,
            draft,
            diagnostics,
            self.output_root,
            provider=provider,
            current_plan=current_plan,
            package_bundle=False,
        )

        self.assertEqual('resume_repair', result.plan['refine_method'])
        self.assertEqual('provider', result.plan['code_source'])
        self.assertEqual('repaired', result.plan['repair_status'])
        self.assertIn('class GeneratedActivity(activity.Activity):',
                      result.files['activity.py'])
        self.assertNotIn('class GeneratedActivity(object):',
                         result.files['activity.py'])

    def _resume_with_runtime_results(self, results):
        """Run two patches whose runtime checks return ``results``."""
        from generation.pipeline import resume_repair

        draft = _valid_activity_source(self.spec)
        provider = _SequencedRefineProvider([
            '<<<<<<< SEARCH\n%s\n=======\n%s\n>>>>>>> REPLACE'
            % (before, after) for before, after in (
                ('class GeneratedActivity(activity.Activity):',
                 '# first fix\nclass GeneratedActivity(activity.Activity):'),
                ('class GeneratedActivity(activity.Activity):',
                 '# second fix\nclass GeneratedActivity(activity.Activity):'))
        ])
        failure = (
            'ValueError: one\nFailed while starting the activity.')
        with mock.patch('generation.pipeline._CODE_REPAIR_ATTEMPT_LIMIT', 2), \
                mock.patch('generation.pipeline.run_runtime_check',
                           side_effect=results):
            return resume_repair(
                self.spec, draft,
                {'stage': 'runtime_check', 'errors': [failure],
                 'warnings': [], 'runtime_detail': failure},
                self.output_root, provider=provider,
                current_plan=enrich_plan(
                    self.spec, _FakeProvider().generate_plan(
                        'Sugar Activity API reference', '')),
                package_bundle=False)

    def test_repair_keeps_a_fix_that_reveals_the_next_crash(self):
        for revealed in (
                'TypeError: two\nFailed while starting the activity.',
                'ValueError: one\nFailed while drawing or handling input.'):
            result = self._resume_with_runtime_results(
                [(False, revealed), (True, 'passed')])
            self.assertIn('# first fix', result.files['activity.py'])
            self.assertIn('# second fix', result.files['activity.py'])

    def test_repair_drops_a_patch_that_does_not_help(self):
        for unhelpful in (
                'ValueError: one\nFailed while starting the activity.',
                'TypeError: two\nFailed while loading activity.py.',
                'The activity took longer than 25 seconds to start.'):
            result = self._resume_with_runtime_results(
                [(False, unhelpful), (True, 'passed')])
            self.assertNotIn('# first fix', result.files['activity.py'])
            self.assertIn('# second fix', result.files['activity.py'])

    def test_resume_repair_fixes_known_api_errors_without_model_retry(self):
        from generation.pipeline import resume_repair

        current_plan = enrich_plan(
            self.spec,
            _FakeProvider().generate_plan('Sugar Activity API reference', ''),
        )
        draft = _valid_activity_source(self.spec).replace(
            '        self.set_canvas(canvas)',
            '        self.mode = Gtk.RadioToolButton()\n'
            '        self.mode.set_tooltip(_("Mirror mode"))\n'
            '        canvas.set_size_request('
            'style.grid_size * 4, -1)\n'
            '        self.set_canvas(canvas)',
            1,
        )
        self.assertIn('style.grid_size', draft)
        provider = _SequencedRefineProvider([])

        result = resume_repair(
            self.spec,
            draft,
            {
                'stage': 'runtime_check',
                'errors': [
                    "Gtk.RadioToolButton has no attribute 'set_tooltip'"
                ],
                'warnings': [],
            },
            self.output_root,
            provider=provider,
            current_plan=current_plan,
            package_bundle=False,
        )

        self.assertEqual(0, provider.repair_calls)
        self.assertIn('self.mode.set_tooltip_text(',
                      result.files['activity.py'])
        self.assertIn('style.GRID_CELL_SIZE * 4',
                      result.files['activity.py'])
        self.assertEqual(
            'known_api_repairs_passed',
            result.plan['repair_history'][-1]['outcome'],
        )

    def test_resume_repair_fixes_forbidden_journal_os_without_model_retry(
            self):
        from generation.pipeline import resume_repair

        current_plan = enrich_plan(
            self.spec,
            _FakeProvider().generate_plan('Sugar Activity API reference', ''),
        )
        draft = _valid_activity_source(self.spec)
        draft = draft.replace('import json\n', 'import os\nimport json\n', 1)
        draft = draft.replace(
            '    def read_file(self, file_path):\n        try:\n',
            '    def read_file(self, file_path):\n'
            '        if not os.path.exists(file_path):\n'
            '            return\n'
            '        try:\n',
            1,
        )
        self.assertIn('os.path.exists(file_path)', draft)
        provider = _SequencedRefineProvider([])

        result = resume_repair(
            self.spec,
            draft,
            {
                'stage': 'static_validation',
                'errors': ['Forbidden import: os'],
                'warnings': [],
            },
            self.output_root,
            provider=provider,
            current_plan=current_plan,
            package_bundle=False,
        )

        repaired = result.files['activity.py']
        self.assertEqual(0, provider.repair_calls)
        self.assertNotIn('import os', repaired)
        self.assertIn(
            'GLib.file_test(file_path, GLib.FileTest.EXISTS)', repaired)
        self.assertEqual('repaired', result.plan['repair_status'])
        self.assertEqual(
            'known_api_repairs_passed',
            result.plan['repair_history'][-1]['outcome'],
        )

    def test_resume_repair_without_model_preserves_draft(self):
        from generation.pipeline import resume_repair

        draft = _valid_activity_source(self.spec)
        with self.assertRaises(PipelineError) as raised:
            resume_repair(
                self.spec,
                draft,
                None,
                self.output_root,
                provider=None,
                provider_name='local',
            )
        self.assertIn('configured model', str(raised.exception).lower())
        self.assertEqual(draft, raised.exception.source)

    def test_resume_repair_failure_preserves_draft_and_plan(self):
        from generation.pipeline import resume_repair

        current_plan = enrich_plan(
            self.spec,
            _FakeProvider().generate_plan('Sugar Activity API reference', ''),
        )
        good = _valid_activity_source(self.spec)
        draft = good.replace(
            'class GeneratedActivity(activity.Activity):',
            'class GeneratedActivity(object):')
        diagnostics = {
            'stage': 'static_validation',
            'errors': ['Generated source must define exactly one Activity '
                       'subclass.'],
            'warnings': [],
        }
        # The repair patch never restores the subclass, so every attempt fails.
        provider = _SequencedRefineProvider([
            '<<<<<<< SEARCH\n'
            'class GeneratedActivity(object):\n'
            '=======\n'
            'class GeneratedActivity(object):\n'
            '    # still-broken\n'
            '>>>>>>> REPLACE'
        ] * 8)

        with self.assertRaises(PipelineError) as raised:
            resume_repair(
                self.spec,
                draft,
                diagnostics,
                self.output_root,
                provider=provider,
                current_plan=current_plan,
                package_bundle=False,
            )
        # The draft (or its best intermediate) is preserved for another resume.
        self.assertIn('GeneratedActivity', raised.exception.source)
        self.assertIsInstance(raised.exception.plan, dict)

    def test_repair_reports_provider_failure_not_stale_diagnostics(self):
        from generation.pipeline import resume_repair

        current_plan = enrich_plan(
            self.spec,
            _FakeProvider().generate_plan('Sugar Activity API reference', ''),
        )
        good = _valid_activity_source(self.spec)
        draft = good.replace(
            'class GeneratedActivity(activity.Activity):',
            'class GeneratedActivity(object):')
        diagnostics = {
            'stage': 'static_validation',
            'errors': ['Generated source must define exactly one Activity '
                       'subclass.'],
            'warnings': [],
        }

        class _OutOfCreditProvider(_FakeProvider):

            _api_key = 'sk-provider-secret'

            def generate_text(self, system_prompt, user_prompt, timeout=120,
                              stream_callback=None, max_output_tokens=None):
                raise ProviderError(
                    'HTTP 402: insufficient API credits '
                    '(key sk-provider-secret).')

        with self.assertRaises(PipelineError) as raised:
            resume_repair(
                self.spec,
                draft,
                diagnostics,
                self.output_root,
                provider=_OutOfCreditProvider(),
                current_plan=current_plan,
                package_bundle=False,
            )

        message = str(raised.exception)
        # The provider is why the repair stopped, so say so.  Repeating the
        # draft's own stale errors sends the learner to fix the wrong thing.
        self.assertIn('insufficient API credits', message)
        self.assertNotIn('must define exactly one Activity', message)
        self.assertNotIn('sk-provider-secret', message)


def _valid_activity_source(spec):
    plan = enrich_plan(spec, {
        'template': 'quiz',
        'summary': 'Provider generated source.',
        'learner_goal': 'Practice provider code.',
        'learner_steps': ['Try', 'Explain', 'Share'],
    })
    return render_activity_source(spec, plan) + '\n# provider-codegen-marker\n'


def _source_digest(source):
    return hashlib.sha256(source.encode('utf-8')).hexdigest()
