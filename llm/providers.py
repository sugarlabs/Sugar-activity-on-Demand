# Copyright (C) 2026 Sugar Labs
#
# SPDX-License-Identifier: GPL-3.0-or-later

import base64
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from generation.prompts import extract_json_object
from generation.codegen import extract_activity_source
from generation.codegen import extract_activity_source_from_response
from llm.reference import REFERENCE_ANALYSIS_SYSTEM_PROMPT
from llm.reference import build_reference_analysis_prompt
from llm.reference import format_reference_brief
from llm.reference import sanitize_reference_error


class ProviderError(Exception):
    pass


class ProviderImageUnsupportedError(ProviderError):
    """The configured model cannot read image input for a reference image.

    Raised when a model that is text-only is asked to analyse an image (for
    example a non-vision OpenRouter route).  Callers that have access to a
    vision-capable provider use this as a signal to fall back instead of
    surfacing a raw "Cannot read image.png" style error to the learner.
    """


def _env_int(name, default):
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


_CODEGEN_MAX_TOKENS = _env_int('AOD_CODEGEN_MAX_TOKENS', 16384)
_FREEMODEL_CODEGEN_MAX_OUTPUT_TOKENS = 16000
_PROVIDER_PLAN_TIMEOUT = _env_int('AOD_PROVIDER_PLAN_TIMEOUT', 120)
_PROVIDER_CODEGEN_TIMEOUT = _env_int('AOD_PROVIDER_CODEGEN_TIMEOUT', 300)
_GEMINI_CODEGEN_MAX_OUTPUT_TOKENS = _env_int(
    'AOD_GEMINI_CODEGEN_MAX_OUTPUT_TOKENS',
    9000,
)

# Ollama fits an over-long prompt to the model's context window by
# silently dropping tokens from the *front*, and the common server
# default (2048 tokens) is far smaller than the ~5,000-token codegen
# prompt.  The system prompt -- which carries the GeneratedActivity
# contract, the import whitelist and the fencing rules -- sits at the
# front, so it is exactly what gets dropped: the model then returns a
# plausible activity that fails the "did not define GeneratedActivity"
# check.  Request a window that holds the full prompt instead.
# AOD_OLLAMA_NUM_CTX=0 defers to the server's own configuration.
_OLLAMA_DEFAULT_NUM_CTX = 16384

# Kimi K2.x on OpenRouter is a reasoning model with reasoning enabled by
# default (reasoning.default_enabled=true, mandatory=false).  Reasoning
# tokens count against the completion budget, so the default 9000-token
# codegen cap is exhausted by chain-of-thought before activity.py is
# written, yielding finish_reason=length / empty content.  For code
# generation we therefore bound the reasoning effort and give the model a
# larger completion budget so bounded reasoning plus a complete Sugar
# activity.py both fit.  See OpenAICompatibleProvider._is_reasoning_codegen.
_OPENROUTER_REASONING_CODEGEN_MAX_TOKENS = 32000
_OPENROUTER_FAST_CODEGEN_MAX_TOKENS = 16384
_OPENROUTER_PLAN_MAX_TOKENS = 4096
_OPENROUTER_REASONING_CODEGEN_EFFORT = 'minimal'
# Special effort values that map to disabling reasoning entirely.  These are
# only safe for non-mandatory reasoning models; mandatory reasoning models
# reject disable, so if we can't tell, we fall back to a minimal effort.
_REASONING_DISABLE_VALUES = ('none', 'false', 'off', 'disabled')
_REASONING_SAFE_MINIMAL_EFFORT = 'minimal'

# Anthropic requires an explicit cache breakpoint. These markers are the first
# spec-dependent text in the planning and code-generation system prompts. The
# prefix before either marker is stable across jobs. Cache minimums are model
# dependent: both clear the default Sonnet model's 1,024-token minimum, while
# the roughly 2K-token planning prefix silently remains uncached on models
# requiring 4,096 tokens; the request itself is unaffected.
_ANTHROPIC_CACHE_BREAKPOINT_MARKERS = (
    'OPTIONAL DISCOVERY DIRECTION (DO NOT FORCE INTO FEATURES)',
    '- Length: ',
)


# Rate limits and server-side hiccups usually clear within seconds, so a
# short backoff turns "job failed" into "job took a moment longer".
_TRANSIENT_HTTP_CODES = (429, 500, 502, 503, 504, 529)
_TRANSIENT_RETRIES = _env_int('AOD_PROVIDER_TRANSIENT_RETRIES', 2)


# A model on the learner's own machine can need minutes to load and to read
# the prompt before its first token, so cloud-sized limits (120 s for a plan,
# 60 s for the connection test) would fail requests that are working fine.
_LOCAL_TIMEOUT = _env_int('AOD_LOCAL_TIMEOUT', 900)

# Providers that talk to a server the user runs.  They are configured by
# address and model name; an API key is never required.
LOCAL_PROVIDER_NAMES = ('ollama', 'local-server')


def _valid_reference_image(image_data, mime_type):
    return isinstance(image_data, bytes) and bool(image_data) and \
        mime_type in ('image/png', 'image/jpeg')


def _gemini_user_parts(user_prompt, image_data=None, mime_type=''):
    parts = [{'text': user_prompt}]
    if _valid_reference_image(image_data, mime_type):
        parts.append({
            'inlineData': {
                'mimeType': mime_type,
                'data': base64.b64encode(image_data).decode('ascii'),
            },
        })
    return parts


def _chat_user_content(user_prompt, image_data=None, mime_type=''):
    if not _valid_reference_image(image_data, mime_type):
        return user_prompt
    data_url = 'data:%s;base64,%s' % (
        mime_type, base64.b64encode(image_data).decode('ascii'))
    return [
        {'type': 'text', 'text': user_prompt},
        {
            'type': 'image_url',
            'image_url': {'url': data_url, 'detail': 'high'},
        },
    ]


def _anthropic_system_content(system_prompt):
    """Add a cache breakpoint without changing the prompt text or order."""
    marker_positions = [
        system_prompt.find(marker)
        for marker in _ANTHROPIC_CACHE_BREAKPOINT_MARKERS
    ]
    marker_positions = [
        position for position in marker_positions if position >= 0
    ]

    if not marker_positions:
        return system_prompt

    marker_index = min(marker_positions)

    if marker_index == 0:
        return system_prompt

    return [
        {
            'type': 'text',
            'text': system_prompt[:marker_index],
            'cache_control': {'type': 'ephemeral'},
        },
        {
            'type': 'text',
            'text': system_prompt[marker_index:],
        },
    ]

def _urlopen_with_retry(request, timeout, label, retries=None):
    """urlopen with short exponential backoff on transient failures.

    Only errors that usually clear on their own are retried (rate
    limits, 5xx responses, dropped connections and timeouts).  Auth and
    other client errors raise immediately so each caller's error
    handling stays unchanged.  ``retries`` overrides the default count for
    services where repeating a request is not free.
    """
    if retries is None:
        retries = _TRANSIENT_RETRIES
    attempt = 0
    while True:
        attempt += 1
        try:
            return urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            if attempt > retries or \
                    error.code not in _TRANSIENT_HTTP_CODES:
                raise
            logging.warning(
                '%s request got HTTP %d; retrying (%d/%d)',
                label, error.code, attempt, retries)
        except OSError as error:
            if attempt > retries:
                raise
            logging.warning(
                '%s request failed (%s); retrying (%d/%d)',
                label, error, attempt, retries)
        time.sleep(min(2.0 ** (attempt - 1), 4.0))


class LLMProvider:
    name = 'provider'
    model = ''
    label = 'Provider'

    def generate_plan(self, system_prompt, user_prompt,
                      timeout=_PROVIDER_PLAN_TIMEOUT):
        raise NotImplementedError

    def generate_text(self, system_prompt, user_prompt,
                      timeout=_PROVIDER_CODEGEN_TIMEOUT,
                      stream_callback=None):
        """Return raw model text without any extraction or parsing.

        Used by the refinement pipeline for SEARCH/REPLACE blocks,
        where the response is NOT a complete activity.py and must not
        be run through extract_activity_source().
        """
        raise NotImplementedError(
            '%s does not support raw text generation.' % self.label
        )

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=_PROVIDER_CODEGEN_TIMEOUT,
                                 stream_callback=None):
        """Return a complete generated activity.py source string.

        stream_callback, if provided, is called with the growing partial
        text as the provider emits tokens. Providers that do not support
        streaming may ignore it; the final returned source is always the
        complete activity.py.
        """
        return extract_activity_source(
            self.generate_plan(system_prompt, user_prompt, timeout=timeout)
        )

    def supports_image_input(self):
        return False

    def analyze_reference_image(self, student_request, image_data,
                                mime_type, timeout=_PROVIDER_PLAN_TIMEOUT):
        raise ProviderError(
            '%s does not support reference images.' % self.label)


class GeminiProvider(LLMProvider):
    name = 'gemini'
    label = 'Gemini'

    # Google Generative Language API safety settings.  BLOCK_ONLY_HIGH keeps
    # the planner permissive for educational prompts while still refusing
    # content that the API classifies as highly harmful.
    _SAFETY_SETTINGS = [
        {
            'category': 'HARM_CATEGORY_DANGEROUS_CONTENT',
            'threshold': 'BLOCK_ONLY_HIGH',
        },
        {
            'category': 'HARM_CATEGORY_HATE_SPEECH',
            'threshold': 'BLOCK_ONLY_HIGH',
        },
        {
            'category': 'HARM_CATEGORY_HARASSMENT',
            'threshold': 'BLOCK_ONLY_HIGH',
        },
        {
            'category': 'HARM_CATEGORY_SEXUALLY_EXPLICIT',
            'threshold': 'BLOCK_ONLY_HIGH',
        },
    ]

    def __init__(self, api_key=None, model=None, endpoint=None):
        self._api_key = api_key or os.environ.get('GEMINI_API_KEY', '')
        self.model = model or os.environ.get(
            'AOD_GEMINI_MODEL',
            'gemini-2.5-flash',
        )
        self._endpoint = endpoint or (
            'https://generativelanguage.googleapis.com/v1beta/models'
        )
        if not self._api_key:
            raise ProviderError('Gemini API key is not configured.')

    def generate_plan(self, system_prompt, user_prompt,
                      timeout=_PROVIDER_PLAN_TIMEOUT):
        return self._generate_json(system_prompt, user_prompt, timeout)

    def supports_image_input(self):
        return True

    def analyze_reference_image(self, student_request, image_data,
                                mime_type, timeout=_PROVIDER_PLAN_TIMEOUT):
        model = urllib.parse.quote(self.model, safe='')
        key = urllib.parse.quote(self._api_key, safe='')
        url = '%s/%s:generateContent?key=%s' % (
            self._endpoint.rstrip('/'), model, key)
        payload = {
            'systemInstruction': {
                'parts': [{'text': REFERENCE_ANALYSIS_SYSTEM_PROMPT}],
            },
            'contents': [{
                'role': 'user',
                'parts': [
                    {'text': build_reference_analysis_prompt(
                        student_request)},
                    {'inlineData': {
                        'mimeType': mime_type,
                        'data': base64.b64encode(image_data).decode('ascii'),
                    }},
                ],
            }],
            'generationConfig': {
                'temperature': 0.2,
                'responseMimeType': 'application/json',
                'maxOutputTokens': 2000,
            },
            'safetySettings': self._SAFETY_SETTINGS,
        }
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        try:
            with _urlopen_with_retry(
                    request, timeout, 'Gemini') as response:
                response_data = json.loads(response.read().decode('utf-8'))
        except urllib.error.HTTPError as error:
            raise ProviderError(
                'Gemini image analysis failed with HTTP %d.' % error.code)
        except (OSError, ValueError) as error:
            raise ProviderError(
                'Gemini image analysis failed: %s' %
                sanitize_reference_error(error))
        try:
            candidate = response_data['candidates'][0]
            finish_reason = candidate.get('finishReason', '')
            if finish_reason and finish_reason != 'STOP':
                raise ProviderError(
                    'Gemini image analysis was blocked: %s' % finish_reason)
            parts = candidate['content']['parts']
            text = ''.join(part.get('text', '') for part in parts)
        except (KeyError, IndexError, TypeError):
            raise ProviderError(
                'Gemini image analysis did not contain a result.')
        if not text:
            raise ProviderError('Gemini returned an empty image analysis.')
        return format_reference_brief(extract_json_object(text))

    def generate_text(self, system_prompt, user_prompt,
                      timeout=_PROVIDER_CODEGEN_TIMEOUT,
                      stream_callback=None, image_data=None,
                      image_mime_type=''):
        if stream_callback is not None:
            return self._stream_content(
                system_prompt, user_prompt, timeout,
                max_output_tokens=_GEMINI_CODEGEN_MAX_OUTPUT_TOKENS,
                stream_callback=stream_callback,
                image_data=image_data,
                image_mime_type=image_mime_type,
            )
        return self._generate_content(
            system_prompt, user_prompt, timeout,
            max_output_tokens=_GEMINI_CODEGEN_MAX_OUTPUT_TOKENS,
            response_json=False,
            image_data=image_data,
            image_mime_type=image_mime_type,
        )

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=_PROVIDER_CODEGEN_TIMEOUT,
                                 stream_callback=None,
                                 max_output_tokens=None, image_data=None,
                                 image_mime_type=''):
        tokens = max_output_tokens or _GEMINI_CODEGEN_MAX_OUTPUT_TOKENS
        if stream_callback is not None:
            text = self._stream_content(
                system_prompt, user_prompt, timeout,
                max_output_tokens=tokens,
                stream_callback=stream_callback,
                image_data=image_data,
                image_mime_type=image_mime_type,
            )
        else:
            text = self._generate_content(
                system_prompt, user_prompt, timeout,
                max_output_tokens=tokens,
                response_json=False,
                image_data=image_data,
                image_mime_type=image_mime_type,
            )
        return extract_activity_source_from_response(text)

    def _generate_json(self, system_prompt, user_prompt, timeout,
                       max_output_tokens=None):
        return extract_json_object(
            self._generate_content(
                system_prompt,
                user_prompt,
                timeout,
                max_output_tokens=max_output_tokens,
                response_json=True,
            )
        )

    def _generate_content(self, system_prompt, user_prompt, timeout,
                          max_output_tokens=None, response_json=True,
                          image_data=None, image_mime_type=''):
        model = urllib.parse.quote(self.model, safe='')
        key = urllib.parse.quote(self._api_key, safe='')
        url = '%s/%s:generateContent?key=%s' % (
            self._endpoint.rstrip('/'),
            model,
            key,
        )
        generation_config = {
            'temperature': 0.3,
        }
        if response_json:
            generation_config['responseMimeType'] = 'application/json'
        if max_output_tokens is not None:
            generation_config['maxOutputTokens'] = max_output_tokens
        payload = {
            'systemInstruction': {
                'parts': [{'text': system_prompt}],
            },
            'contents': [{
                'role': 'user',
                'parts': _gemini_user_parts(
                    user_prompt, image_data, image_mime_type),
            }],
            'generationConfig': generation_config,
            'safetySettings': self._SAFETY_SETTINGS,
        }
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        try:
            with _urlopen_with_retry(
                    request, timeout, 'Gemini') as response:
                response_data = json.loads(response.read().decode('utf-8'))
        except urllib.error.HTTPError as error:
            detail = error.read().decode('utf-8', errors='replace')[:500]
            raise ProviderError(
                'Gemini request failed with HTTP %d: %s'
                % (error.code, detail)
            )
        except (OSError, ValueError) as error:
            raise ProviderError('Gemini request failed: %s' % error)

        try:
            candidate = response_data['candidates'][0]
            finish_reason = candidate.get('finishReason', '')
            if finish_reason and finish_reason != 'STOP':
                raise ProviderError(
                    'Gemini response was blocked: %s' % finish_reason
                )
            parts = candidate['content']['parts']
            text = ''.join(part.get('text', '') for part in parts)
        except (KeyError, IndexError, TypeError):
            raise ProviderError(
                'Gemini response did not contain a result.'
            )
        if not text:
            raise ProviderError('Gemini returned an empty response.')
        if _valid_reference_image(image_data, image_mime_type) and \
                _is_image_unsupported_error(text):
            raise ProviderImageUnsupportedError(
                'The configured Gemini model cannot read the reference '
                'image. Falling back to its analyzed text brief.'
            )
        return text

    def _stream_content(self, system_prompt, user_prompt, timeout,
                        max_output_tokens=None, stream_callback=None,
                        image_data=None, image_mime_type=''):
        """Call Gemini's streaming endpoint and feed tokens to stream_callback.

        Uses :streamGenerateContent?alt=sse instead of :generateContent
        so tokens arrive as they're generated rather than all at once.
        """
        model = urllib.parse.quote(self.model, safe='')
        key = urllib.parse.quote(self._api_key, safe='')
        url = '%s/%s:streamGenerateContent?alt=sse&key=%s' % (
            self._endpoint.rstrip('/'),
            model,
            key,
        )
        generation_config = {
            'temperature': 0.3,
        }
        if max_output_tokens is not None:
            generation_config['maxOutputTokens'] = max_output_tokens
        payload = {
            'systemInstruction': {
                'parts': [{'text': system_prompt}],
            },
            'contents': [{
                'role': 'user',
                'parts': _gemini_user_parts(
                    user_prompt, image_data, image_mime_type),
            }],
            'generationConfig': generation_config,
            'safetySettings': self._SAFETY_SETTINGS,
        }
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        accumulated = ''
        finish_reason = ''
        try:
            with _urlopen_with_retry(
                    request, timeout, 'Gemini') as response:
                buf = ''
                while True:
                    chunk = response.read(4096)
                    if not chunk:
                        break
                    buf += chunk.decode('utf-8', errors='replace')
                    while '\n' in buf:
                        line, buf = buf.split('\n', 1)
                        line = line.rstrip('\r')
                        if not line or not line.startswith('data:'):
                            continue
                        data = line[5:].strip()
                        if data == '[DONE]':
                            break
                        try:
                            event = json.loads(data)
                        except (json.JSONDecodeError, ValueError):
                            continue
                        try:
                            candidate = event['candidates'][0]
                        except (KeyError, IndexError):
                            continue
                        reason = candidate.get('finishReason')
                        if reason:
                            finish_reason = reason
                        try:
                            parts = candidate['content']['parts']
                            text = ''.join(
                                part.get('text', '') for part in parts
                            )
                        except (KeyError, IndexError):
                            continue
                        if not text:
                            continue
                        # The streaming API sends incremental deltas per
                        # chunk (SDKs concatenate chunk.text), so append.
                        # Guard against a cumulative-payload variant: a
                        # chunk that already extends everything received
                        # replaces instead of duplicating it.
                        if text.startswith(accumulated) and \
                                len(text) > len(accumulated):
                            accumulated = text
                        else:
                            accumulated += text
                        if stream_callback is not None:
                            try:
                                stream_callback(accumulated)
                            except Exception:
                                logging.debug(
                                    'stream_callback raised; ignoring',
                                    exc_info=True)
                    else:
                        continue
                    break
        except urllib.error.HTTPError as error:
            detail = error.read().decode('utf-8', errors='replace')[:500]
            raise ProviderError(
                'Gemini streaming request failed with HTTP %d: %s'
                % (error.code, detail)
            )
        except (OSError, ValueError) as error:
            raise ProviderError('Gemini streaming request failed: %s' % error)

        if not accumulated:
            raise ProviderError('Gemini streaming returned an empty response.')
        if _valid_reference_image(image_data, image_mime_type) and \
                _is_image_unsupported_error(accumulated):
            raise ProviderImageUnsupportedError(
                'The configured Gemini model cannot read the reference '
                'image. Falling back to its analyzed text brief.'
            )
        if finish_reason == 'MAX_TOKENS':
            raise ProviderError(
                'Gemini stopped early: output token budget exhausted '
                '(finishReason MAX_TOKENS); the returned source is '
                'truncated.')
        return accumulated


class OpenAIProvider(LLMProvider):
    name = 'openai'
    label = 'OpenAI'

    def __init__(self, api_key=None, model=None, endpoint=None):
        self._api_key = api_key or os.environ.get('OPENAI_API_KEY', '')
        self.model = model or os.environ.get(
            'AOD_OPENAI_MODEL',
            'gpt-4.1-mini',
        )
        self._endpoint = endpoint or os.environ.get(
            'AOD_OPENAI_ENDPOINT',
            'https://api.openai.com/v1/chat/completions',
        )
        self._user_agent = 'SugarActivityOnDemand/1.0'
        if not self._api_key:
            raise ProviderError('OpenAI API key is not configured.')

    def generate_plan(self, system_prompt, user_prompt,
                      timeout=_PROVIDER_PLAN_TIMEOUT):
        return self._generate_json(system_prompt, user_prompt, timeout)

    def supports_image_input(self):
        return True

    def analyze_reference_image(self, student_request, image_data,
                                mime_type, timeout=_PROVIDER_PLAN_TIMEOUT):
        image_url = 'data:%s;base64,%s' % (
            mime_type,
            base64.b64encode(image_data).decode('ascii'),
        )
        payload = {
            'model': self.model,
            'messages': [
                {
                    'role': 'system',
                    'content': REFERENCE_ANALYSIS_SYSTEM_PROMPT,
                },
                {
                    'role': 'user',
                    'content': [
                        {
                            'type': 'text',
                            'text': build_reference_analysis_prompt(
                                student_request),
                        },
                        {
                            'type': 'image_url',
                            'image_url': {
                                'url': image_url,
                                'detail': 'high',
                            },
                        },
                    ],
                },
            ],
            'temperature': 0.2,
            'response_format': {'type': 'json_object'},
            'max_tokens': 2000,
        }
        response_data = _post_json(
            self._endpoint,
            payload,
            self._request_headers(),
            timeout,
            '%s image analysis' % self._request_label(),
            safe_error=True,
        )
        text = _chat_completion_message_text(
            response_data,
            '%s image analysis' % self._request_label(),
        )
        if _is_image_unsupported_error(text):
            raise ProviderImageUnsupportedError(
                'The configured %s model (%s) does not support image input, '
                'so the reference image could not be read. A vision-capable '
                'model or provider is required.' % (
                    self._request_label(), self.model))
        return format_reference_brief(extract_json_object(text))

    def generate_text(self, system_prompt, user_prompt,
                      timeout=_PROVIDER_CODEGEN_TIMEOUT,
                      stream_callback=None, max_output_tokens=None,
                      image_data=None, image_mime_type=''):
        tokens = max_output_tokens or _CODEGEN_MAX_TOKENS
        if stream_callback is not None:
            return self._stream_text(
                system_prompt, user_prompt, timeout,
                max_tokens=tokens,
                stream_callback=stream_callback,
                image_data=image_data,
                image_mime_type=image_mime_type,
            )
        return self._generate_text(
            system_prompt, user_prompt, timeout,
            max_tokens=tokens, json_response=False,
            image_data=image_data,
            image_mime_type=image_mime_type,
        )

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=_PROVIDER_CODEGEN_TIMEOUT,
                                 stream_callback=None, max_output_tokens=None,
                                 image_data=None, image_mime_type=''):
        text = self.generate_text(
            system_prompt, user_prompt, timeout,
            stream_callback=stream_callback,
            max_output_tokens=max_output_tokens,
            image_data=image_data,
            image_mime_type=image_mime_type,
        )
        return extract_activity_source_from_response(text)

    def _generate_json(self, system_prompt, user_prompt, timeout,
                       max_tokens=None):
        return extract_json_object(
            self._generate_text(
                system_prompt,
                user_prompt,
                timeout,
                max_tokens=max_tokens,
                json_response=True,
            )
        )

    def _stream_text(self, system_prompt, user_prompt, timeout,
                     max_tokens, stream_callback, image_data=None,
                     image_mime_type=''):
        """Stream a chat-completion response token-by-token via SSE.

        Returns the full accumulated text once the stream ends; on the
        way, calls stream_callback(running_text) for each delta chunk so
        callers can surface a live preview. Provider errors raise
        ProviderError just like the non-streaming path.
        """
        payload = {
            'model': self.model,
            'messages': [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': _chat_user_content(
                    user_prompt, image_data, image_mime_type)},
            ],
            'temperature': self._generation_temperature(),
            'stream': True,
        }
        if max_tokens is not None:
            payload['max_tokens'] = max_tokens
        payload.update(
            self._extra_generation_params(max_tokens, json_response=False)
        )
        request = urllib.request.Request(
            self._endpoint,
            data=json.dumps(payload).encode('utf-8'),
            headers=self._request_headers(),
            method='POST',
        )
        parts = []
        finish_reason = ''
        try:
            with _urlopen_with_retry(
                    request, timeout, self.label) as response:
                for raw_line in response:
                    line = raw_line.decode(
                        'utf-8', errors='replace').rstrip('\r\n')
                    if not line or not line.startswith('data:'):
                        continue
                    data = line[5:].strip()
                    if data == '[DONE]':
                        break
                    try:
                        event = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    try:
                        choice = event['choices'][0]
                    except (KeyError, IndexError, TypeError):
                        continue
                    reason = choice.get('finish_reason')
                    if reason:
                        finish_reason = reason
                    delta = choice.get('delta') or {}
                    content = delta.get('content')
                    if not isinstance(content, str) or not content:
                        continue
                    parts.append(content)
                    try:
                        stream_callback(''.join(parts))
                    except Exception:
                        # Streaming is a UX nicety; a failing UI callback
                        # must not abort generation.
                        pass
        except urllib.error.HTTPError as error:
            detail = error.read().decode('utf-8', errors='replace')[:500]
            if _valid_reference_image(image_data, image_mime_type) and \
                    _is_image_unsupported_error(detail):
                raise ProviderImageUnsupportedError(
                    'The configured model cannot read the reference image '
                    '(no image input support). Falling back to its analyzed '
                    'text brief.'
                )
            raise ProviderError(
                '%s stream failed with HTTP %d: %s'
                % (self._request_label(), error.code, detail)
            )
        except (OSError, ValueError) as error:
            raise ProviderError(
                '%s stream failed: %s' % (self._request_label(), error)
            )
        text = ''.join(parts)
        if not text.strip():
            raise ProviderError(
                '%s streamed an empty code response. Reasoning models can '
                'spend the whole output budget before emitting code; try '
                'again, use a smaller prompt, or switch models.'
                % self._request_label()
            )
        if finish_reason == 'length':
            # A silently truncated activity.py surfaces later as a mystery
            # syntax error; name the real cause so the job (and the model
            # during repair) sees it.
            raise ProviderError(
                '%s stopped early: output token budget exhausted '
                '(finish_reason length); the streamed source is truncated.'
                % self._request_label()
            )
        return text

    def _generate_text(self, system_prompt, user_prompt, timeout,
                       max_tokens=None, json_response=True, image_data=None,
                       image_mime_type=''):
        payload = {
            'model': self.model,
            'messages': [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': _chat_user_content(
                    user_prompt, image_data, image_mime_type)},
            ],
            'temperature': self._generation_temperature(),
        }
        if json_response:
            payload['response_format'] = {'type': 'json_object'}
        if max_tokens is not None:
            payload['max_tokens'] = max_tokens
        payload.update(self._extra_generation_params(max_tokens,
                                                     json_response))
        response_data = _post_json(
            self._endpoint,
            payload,
            self._request_headers(),
            timeout,
            self._request_label(),
            safe_error=_valid_reference_image(
                image_data, image_mime_type),
        )
        text = _chat_completion_message_text(
            response_data,
            self._request_label(),
        )
        if _valid_reference_image(image_data, image_mime_type) and \
                _is_image_unsupported_error(text):
            raise ProviderImageUnsupportedError(
                'The configured model cannot read the reference image '
                '(no image input support). Falling back to its analyzed '
                'text brief.'
            )
        return text

    def _extra_generation_params(self, max_tokens, json_response):
        """Return extra chat-completion payload fields for a request.

        Subclasses can override this to inject provider/model specific
        parameters (for example reasoning-effort control or a larger
        completion budget) without rebuilding the whole payload.
        """
        return {}

    def _generation_temperature(self):
        return 0.3

    def _request_headers(self):
        return {
            'Authorization': 'Bearer %s' % self._api_key,
            'Content-Type': 'application/json',
            'User-Agent': self._user_agent,
        }

    def _request_label(self):
        return self.label


class OpenAICompatibleProvider(OpenAIProvider):
    """OpenAI-compatible endpoints for DeepSeek, Qwen, Moonshot, etc."""

    _CONFIG = {
        'deepseek': {
            'label': 'DeepSeek',
            'key_env': 'DEEPSEEK_API_KEY',
            'model_env': 'AOD_DEEPSEEK_MODEL',
            'endpoint_env': 'AOD_DEEPSEEK_ENDPOINT',
            'default_model': 'deepseek-chat',
            'default_endpoint': 'https://api.deepseek.com/v1/chat/completions',
        },
        'qwen': {
            'label': 'Qwen',
            'key_env': 'QWEN_API_KEY',
            'model_env': 'AOD_QWEN_MODEL',
            'endpoint_env': 'AOD_QWEN_ENDPOINT',
            'default_model': 'qwen-turbo',
            'default_endpoint': (
                'https://dashscope.aliyuncs.com/'
                'compatible-mode/v1/chat/completions'
            ),
        },
        'openrouter': {
            'label': 'OpenRouter',
            'key_env': 'OPENROUTER_API_KEY',
            'model_env': 'AOD_OPENROUTER_MODEL',
            'endpoint_env': 'AOD_OPENROUTER_ENDPOINT',
            'default_model': 'google/gemini-3.5-flash',
            'default_endpoint': (
                'https://openrouter.ai/api/v1/chat/completions'
            ),
        },
        'moonshot': {
            'label': 'Moonshot',
            'key_env': 'MOONSHOT_API_KEY',
            'model_env': 'AOD_MOONSHOT_MODEL',
            'endpoint_env': 'AOD_MOONSHOT_ENDPOINT',
            'default_model': 'moonshot-v1-8k',
            'default_endpoint': 'https://api.moonshot.cn/v1/chat/completions',
        },
        'opencode': {
            'label': 'OpenCode Zen',
            'key_env': 'OPENCODE_API_KEY',
            'model_env': 'AOD_OPENCODE_MODEL',
            'endpoint_env': 'AOD_OPENCODE_ENDPOINT',
            'default_model': 'claude-sonnet-4-6',
            'default_endpoint': 'https://opencode.ai/zen/v1/chat/completions',
        },
        'opencode-go': {
            'label': 'OpenCode Go',
            'key_env': 'OPENCODE_API_KEY',
            'model_env': 'AOD_OPENCODE_GO_MODEL',
            'endpoint_env': 'AOD_OPENCODE_GO_ENDPOINT',
            # Kimi K2.7 Code is the code-tuned variant and reliably
            # produces complete activity.py sources. Kimi K2.6 is a
            # reasoning model that often exhausts its output budget on
            # chain-of-thought before writing the activity; it remains
            # selectable via the model field.
            'default_model': 'kimi-k2.7-code',
            'default_endpoint': (
                'https://opencode.ai/zen/go/v1/chat/completions'
            ),
        },
    }

    def __init__(self, api_key=None, model=None, endpoint=None,
                 provider_name='openai-compatible'):
        config = self._CONFIG.get(provider_name, {})
        self._provider_name = provider_name
        self.name = provider_name
        self.label = config.get('label', provider_name.capitalize())
        self._api_key = api_key or os.environ.get(
            config.get('key_env', 'OPENAI_API_KEY'), ''
        )
        self.model = model or os.environ.get(
            config.get('model_env', 'AOD_OPENAI_MODEL'),
            config.get('default_model', 'gpt-4.1-mini'),
        )
        self._endpoint = endpoint or os.environ.get(
            config.get('endpoint_env', 'AOD_OPENAI_ENDPOINT'),
            config.get(
                'default_endpoint',
                'https://api.openai.com/v1/chat/completions',
            ),
        )
        self._user_agent = 'SugarActivityOnDemand/1.0'
        # OpenCode's API is fronted by Cloudflare and requires an
        # OpenCode-identifying User-Agent to avoid a 1010 block.
        if provider_name in ('opencode', 'opencode-go'):
            self._user_agent = 'OpenCode-AI-SDK/1.0'
        if not self._api_key:
            raise ProviderError('%s API key is not configured.' % self.label)

    def supports_image_input(self):
        # OpenRouter accepts OpenAI-style image_url content and routes it to
        # multimodal models. Other compatible endpoints configured here are
        # text-only contracts even if an individual model might differ.
        return self._provider_name == 'openrouter'

    def _generation_temperature(self):
        if self._provider_name == 'opencode-go' and \
                self.model == 'kimi-k2.7-code':
            return 1.0
        return OpenAIProvider._generation_temperature(self)

    def _request_headers(self):
        headers = OpenAIProvider._request_headers(self)
        if self._provider_name == 'openrouter':
            headers['HTTP-Referer'] = 'https://www.sugarlabs.org/'
            headers['X-Title'] = 'Sugar Activity on Demand'
        return headers

    def _extra_generation_params(self, max_tokens, json_response):
        params = {}
        # OpenRouter may reserve a model's entire completion allowance when a
        # JSON/planning request omits max_tokens.  Large-context models can
        # consequently fail the preflight credit check (HTTP 402) even though
        # an activity plan only needs a small JSON response.  Keep planning
        # bounded independently from the much larger activity.py budget.
        if json_response and self._provider_name == 'openrouter':
            plan_budget = max_tokens or _env_int(
                'AOD_OPENROUTER_PLAN_MAX_TOKENS',
                _OPENROUTER_PLAN_MAX_TOKENS,
            )
            params['max_tokens'] = max(512, min(plan_budget, 8192))
            return params

        # For codegen (non-JSON) calls on OpenRouter, set minimal reasoning.
        # OpenRouter defaults to extra thinking for many models, which adds
        # a long delay before the first useful activity.py token. Minimal
        # reasoning favors fast, visible codegen.
        if not json_response and self._provider_name == 'openrouter':
            effort = os.environ.get(
                'AOD_OPENROUTER_CODEGEN_REASONING_EFFORT',
                _OPENROUTER_REASONING_CODEGEN_EFFORT,
            )
            if effort:
                effort = effort.strip()
                if effort.lower() in _REASONING_DISABLE_VALUES:
                    effort = _REASONING_SAFE_MINIMAL_EFFORT
                params['reasoning'] = {'effort': effort}
            if not self._is_reasoning_codegen(json_response):
                params['max_tokens'] = _env_int(
                    'AOD_OPENROUTER_FAST_CODEGEN_MAX_TOKENS',
                    _OPENROUTER_FAST_CODEGEN_MAX_TOKENS,
                )
                return params

        # The activity-codegen call uses json_response=False with a
        # bounded max_tokens.  Plan calls (json_response=True) leave
        # max_tokens uncapped, so reasoning has room and we do not need
        # to intervene there.
        if not self._is_reasoning_codegen(json_response):
            return params

        budget = max_tokens or 0
        budget = max(
            budget,
            _env_int('AOD_OPENROUTER_CODEGEN_MAX_TOKENS',
                     _OPENROUTER_REASONING_CODEGEN_MAX_TOKENS),
        )
        params['max_tokens'] = budget
        return params

    def _is_reasoning_codegen(self, json_response):
        """True for a reasoning-capable Kimi model on OpenRouter during
        activity-codegen (non-JSON) calls, where the default reasoning
        budget would otherwise starve the generated activity.py."""
        if json_response:
            return False
        if self._provider_name != 'openrouter':
            return False
        model = (self.model or '').lower().lstrip('~')
        return model.startswith('moonshotai/kimi')


class FreeModelProvider(LLMProvider):
    name = 'freemodel'
    label = 'FreeModel'

    def __init__(self, api_key=None, model=None, endpoint=None):
        self._api_key = api_key or os.environ.get('FREEMODEL_API_KEY', '')
        self.model = model or os.environ.get(
            'AOD_FREEMODEL_MODEL',
            'gpt-5.5',
        )
        self._endpoint = _responses_endpoint(
            endpoint or os.environ.get(
                'AOD_FREEMODEL_ENDPOINT',
                'https://api.freemodel.dev',
            )
        )
        self._reasoning_effort = os.environ.get(
            'AOD_FREEMODEL_REASONING_EFFORT',
            'xhigh',
        )
        self._codegen_reasoning_effort = os.environ.get(
            'AOD_FREEMODEL_CODEGEN_REASONING_EFFORT',
            'high',
        )
        if not self._api_key:
            raise ProviderError('FreeModel API key is not configured.')

    def generate_plan(self, system_prompt, user_prompt,
                      timeout=_PROVIDER_PLAN_TIMEOUT):
        return self._generate_json(system_prompt, user_prompt, timeout)

    def generate_text(self, system_prompt, user_prompt,
                      timeout=_PROVIDER_CODEGEN_TIMEOUT,
                      stream_callback=None, max_output_tokens=None):
        text = self._generate_responses_text(
            system_prompt, user_prompt, timeout,
            max_output_tokens=(
                max_output_tokens or _FREEMODEL_CODEGEN_MAX_OUTPUT_TOKENS),
            reasoning_effort=self._codegen_reasoning_effort,
        )
        if stream_callback is not None:
            try:
                stream_callback(text)
            except Exception:
                pass
        return text

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=_PROVIDER_CODEGEN_TIMEOUT,
                                 stream_callback=None, max_output_tokens=None):
        text = self.generate_text(
            system_prompt, user_prompt, timeout,
            stream_callback=stream_callback,
            max_output_tokens=max_output_tokens,
        )
        return extract_activity_source_from_response(text)

    def _generate_json(self, system_prompt, user_prompt, timeout,
                       max_output_tokens=None, reasoning_effort=None):
        return extract_json_object(
            self._generate_responses_text(
                system_prompt,
                user_prompt,
                timeout,
                max_output_tokens=max_output_tokens,
                reasoning_effort=reasoning_effort,
            )
        )

    def _generate_responses_text(self, system_prompt, user_prompt, timeout,
                                 max_output_tokens=None, reasoning_effort=None):
        payload = {
            'model': self.model,
            'instructions': system_prompt,
            'input': user_prompt,
        }
        effort = reasoning_effort
        if effort is None:
            effort = self._reasoning_effort
        if effort:
            payload['reasoning'] = {'effort': effort}
        if max_output_tokens is not None:
            payload['max_output_tokens'] = max_output_tokens

        response_data = _post_json(
            self._endpoint,
            payload,
            {
                'Authorization': 'Bearer %s' % self._api_key,
                'Content-Type': 'application/json',
            },
            timeout,
            'FreeModel',
        )
        return _responses_text(response_data)


class ClaudeProvider(LLMProvider):
    name = 'claude'
    label = 'Claude'

    def __init__(self, api_key=None, model=None, endpoint=None):
        self._api_key = api_key or os.environ.get('ANTHROPIC_API_KEY', '')
        self.model = model or os.environ.get(
            'AOD_CLAUDE_MODEL',
            'claude-sonnet-4-6',
        )
        self._endpoint = endpoint or os.environ.get(
            'AOD_CLAUDE_ENDPOINT',
            'https://api.anthropic.com/v1/messages',
        )
        if not self._api_key:
            raise ProviderError('Claude API key is not configured.')

    def generate_plan(self, system_prompt, user_prompt,
                      timeout=_PROVIDER_PLAN_TIMEOUT):
        return self._generate_json(
            system_prompt,
            user_prompt,
            timeout,
            max_tokens=1600,
        )

    def generate_text(self, system_prompt, user_prompt,
                      timeout=_PROVIDER_CODEGEN_TIMEOUT,
                      stream_callback=None, max_output_tokens=None):
        text = self._generate_text(
            system_prompt, user_prompt, timeout,
            max_tokens=max_output_tokens or _CODEGEN_MAX_TOKENS,
        )
        if stream_callback is not None:
            try:
                stream_callback(text)
            except Exception:
                pass
        return text

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=_PROVIDER_CODEGEN_TIMEOUT,
                                 stream_callback=None, max_output_tokens=None):
        text = self.generate_text(
            system_prompt, user_prompt, timeout,
            stream_callback=stream_callback,
            max_output_tokens=max_output_tokens,
        )
        return extract_activity_source_from_response(text)

    def _generate_json(self, system_prompt, user_prompt, timeout,
                       max_tokens):
        return extract_json_object(
            self._generate_text(system_prompt, user_prompt, timeout,
                                max_tokens=max_tokens)
        )

    def _generate_text(self, system_prompt, user_prompt, timeout,
                       max_tokens):
        payload = {
            'model': self.model,
            'max_tokens': max_tokens,
            'system': _anthropic_system_content(system_prompt),
            'messages': [
                {'role': 'user', 'content': user_prompt},
            ],
        }
        response_data = _post_json(
            self._endpoint,
            payload,
            {
                'anthropic-version': os.environ.get(
                    'AOD_CLAUDE_VERSION',
                    '2023-06-01',
                ),
                'x-api-key': self._api_key,
                'Content-Type': 'application/json',
            },
            timeout,
            'Claude',
        )
        try:
            parts = response_data['content']
            text = ''.join(
                part.get('text', '') for part in parts
                if part.get('type') == 'text'
            )
        except (KeyError, TypeError):
            raise ProviderError('Claude response did not contain a result.')
        if response_data.get('stop_reason') == 'max_tokens':
            raise ProviderError(
                'Claude stopped early: output token budget exhausted '
                '(stop_reason max_tokens); the returned text is truncated.')
        return text


class OllamaProvider(LLMProvider):
    name = 'ollama'
    label = 'Ollama'

    def __init__(self, model=None, endpoint=None):
        self.model = model or os.environ.get(
            'AOD_OLLAMA_MODEL',
            'llama3.1',
        )
        self._endpoint = _server_endpoint(
            endpoint or
            os.environ.get('AOD_OLLAMA_ENDPOINT') or
            os.environ.get('AOD_OLLAMA_URL') or
            os.environ.get('OLLAMA_HOST') or
            _DEFAULT_ENDPOINTS['ollama'],
            '/api/generate',
        )

    def generate_plan(self, system_prompt, user_prompt,
                      timeout=_PROVIDER_PLAN_TIMEOUT):
        return self._generate_json(system_prompt, user_prompt, timeout)

    def generate_text(self, system_prompt, user_prompt,
                      timeout=_PROVIDER_CODEGEN_TIMEOUT,
                      stream_callback=None, max_output_tokens=None):
        return self._generate_text(
            system_prompt, user_prompt, timeout,
            num_predict=max_output_tokens or _CODEGEN_MAX_TOKENS,
            stream_callback=stream_callback,
        )

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=_PROVIDER_CODEGEN_TIMEOUT,
                                 stream_callback=None, max_output_tokens=None):
        text = self.generate_text(
            system_prompt, user_prompt, timeout,
            stream_callback=stream_callback,
            max_output_tokens=max_output_tokens,
        )
        return extract_activity_source_from_response(text)

    def _generate_json(self, system_prompt, user_prompt, timeout,
                       num_predict=None):
        return extract_json_object(
            self._generate_text(
                system_prompt,
                user_prompt,
                timeout,
                num_predict=num_predict,
                json_mode=True,
            )
        )

    def _generate_text(self, system_prompt, user_prompt, timeout,
                       num_predict=None, json_mode=False,
                       stream_callback=None):
        options = {
            'temperature': 0.3,
        }
        if num_predict is not None:
            options['num_predict'] = num_predict
        # Without an explicit num_ctx the server default applies, which
        # silently truncates the system prompt.  See _OLLAMA_DEFAULT_NUM_CTX.
        num_ctx = _env_int('AOD_OLLAMA_NUM_CTX', _OLLAMA_DEFAULT_NUM_CTX)
        if num_ctx > 0:
            options['num_ctx'] = num_ctx
        payload = {
            'model': self.model,
            'prompt': '%s\n\n%s' % (system_prompt, user_prompt),
            'stream': stream_callback is not None,
            'options': options,
        }
        if json_mode:
            payload['format'] = 'json'
        timeout = max(timeout, _LOCAL_TIMEOUT)
        try:
            if stream_callback is not None:
                response_data = self._stream_response(
                    payload, timeout, stream_callback)
            else:
                response_data = _post_json(
                    self._endpoint,
                    payload,
                    {'Content-Type': 'application/json'},
                    timeout,
                    'Ollama',
                )
        except ProviderError as error:
            raise self._describe_missing_model(error)
        try:
            text = response_data['response']
        except (KeyError, TypeError):
            raise ProviderError('Ollama response did not contain a result.')
        if response_data.get('done_reason') == 'length':
            raise ProviderError(
                'Ollama stopped early: output token budget exhausted '
                '(done_reason length); the returned text is truncated.')
        return text

    def _stream_response(self, payload, timeout, stream_callback):
        """Read Ollama's one-JSON-object-per-line stream.

        A local model can take minutes to write an activity; streaming shows
        it working, and makes the timeout apply to silence rather than to
        the whole answer.  Returns the same fields as a normal response.
        """
        request = urllib.request.Request(
            self._endpoint,
            data=json.dumps(payload).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        parts = []
        try:
            with _urlopen_with_retry(
                    request, timeout, self.label) as response:
                for line in response:
                    if not line.strip():
                        continue
                    event = json.loads(line.decode('utf-8'))
                    _raise_response_error(event, self.label)
                    if event.get('response'):
                        parts.append(event['response'])
                        try:
                            stream_callback(''.join(parts))
                        except Exception:
                            # A failing UI callback must not abort generation.
                            pass
                    if event.get('done'):
                        event['response'] = ''.join(parts)
                        return event
        except urllib.error.HTTPError as error:
            detail = error.read().decode('utf-8', errors='replace')[:500]
            raise ProviderError('Ollama request failed with HTTP %d: %s'
                                % (error.code, detail))
        except (OSError, ValueError) as error:
            raise ProviderError('Ollama request failed: %s' % error)
        raise ProviderError('Ollama stopped before finishing its answer.')

    def _describe_missing_model(self, error):
        """Turn Ollama's bare 404 for an uninstalled model into guidance.

        A learner whose pulled tag differs from the configured model (for
        example ``llama3.1:8b`` installed while ``llama3.1`` resolves to
        ``llama3.1:latest``) otherwise only sees an opaque HTTP 404.
        """
        message = str(error)
        if 'HTTP 404' not in message or 'not found' not in message:
            return error
        hint = "Run 'ollama pull %s' or enter the name of an " \
            'installed model.' % self.model
        installed = self._installed_models()
        if installed:
            hint = 'Installed models: %s. %s' % (', '.join(installed), hint)
        return ProviderError(
            "Ollama model '%s' is not installed. %s" % (self.model, hint))

    def _installed_models(self):
        """Best-effort list of locally installed Ollama model tags."""
        suffix = '/api/generate'
        if not self._endpoint.endswith(suffix):
            return []
        tags_url = self._endpoint[:-len(suffix)] + '/api/tags'
        try:
            with urllib.request.urlopen(tags_url, timeout=5) as response:
                data = json.loads(response.read().decode('utf-8'))
        except (OSError, ValueError):
            return []
        models = []
        for entry in data.get('models', []):
            name = entry.get('name') if isinstance(entry, dict) else ''
            if name:
                models.append(name)
        return models


class LocalServerProvider(OpenAIProvider):
    """Any OpenAI-compatible server the user runs themselves.

    LM Studio, llama.cpp's llama-server, LocalAI, vLLM, Jan and others all
    serve /v1/chat/completions, so an address and a model name are enough.
    """

    name = 'local-server'
    label = 'Local server'

    @staticmethod
    def endpoint_for(address):
        return _server_endpoint(
            address or os.environ.get('AOD_LOCAL_SERVER_ENDPOINT') or
            _DEFAULT_ENDPOINTS['local-server'], '/v1/chat/completions')

    def __init__(self, api_key=None, model=None, endpoint=None):
        self._endpoint = self.endpoint_for(endpoint)
        self._api_key = api_key or ''
        # Never send the environment's key to a different server typed
        # into the settings panel.
        if not api_key and os.environ.get('LOCAL_SERVER_API_KEY') and \
                self._endpoint == self.endpoint_for(None):
            self._api_key = os.environ['LOCAL_SERVER_API_KEY']
        self.model = (model or os.environ.get(
            'AOD_LOCAL_SERVER_MODEL', '')).strip()
        self._user_agent = 'SugarActivityOnDemand/1.0'
        if not self.model:
            raise ProviderError(
                'Enter the name of the model your local server is running.')

    def supports_image_input(self):
        return False

    def _request_headers(self):
        headers = OpenAIProvider._request_headers(self)
        if not self._api_key:
            del headers['Authorization']
        return headers

    def _stream_text(self, system_prompt, user_prompt, timeout, max_tokens,
                     stream_callback, image_data=None, image_mime_type=''):
        return _strip_reasoning(OpenAIProvider._stream_text(
            self, system_prompt, user_prompt, max(timeout, _LOCAL_TIMEOUT),
            max_tokens, stream_callback))

    def _generate_text(self, system_prompt, user_prompt, timeout,
                       max_tokens=None, json_response=True, image_data=None,
                       image_mime_type=''):
        # response_format support varies between servers (LM Studio rejects
        # json_object with HTTP 400).  The prompts already ask for JSON and
        # extract_json_object() checks it, so never send the field.
        return _strip_reasoning(OpenAIProvider._generate_text(
            self, system_prompt, user_prompt, max(timeout, _LOCAL_TIMEOUT),
            max_tokens=max_tokens, json_response=False))


class SugarAIProvider(LLMProvider):
    """Sugar Labs' own Sugar-AI service (github.com/sugarlabs/sugar-ai).

    The server chooses the model, so there is no model setting to offer.
    """

    name = 'sugar-ai'
    label = 'Sugar-AI'
    model = 'chosen by the server'

    # /ask-llm-prompted answers HTTP 422 above this.
    _MAX_LENGTH = 8192

    def __init__(self, api_key=None, model=None, endpoint=None):
        self._api_key = api_key or os.environ.get('SUGAR_AI_API_KEY', '')
        self._endpoint = _server_endpoint(
            endpoint or os.environ.get('AOD_SUGAR_AI_ENDPOINT') or
            _DEFAULT_ENDPOINTS['sugar-ai'],
            '/ask-llm-prompted',
        )
        if not self._api_key:
            raise ProviderError('Sugar-AI API key is not configured.')

    def generate_plan(self, system_prompt, user_prompt,
                      timeout=_PROVIDER_PLAN_TIMEOUT):
        return extract_json_object(
            self._ask(system_prompt, user_prompt, timeout))

    def generate_text(self, system_prompt, user_prompt,
                      timeout=_PROVIDER_CODEGEN_TIMEOUT,
                      stream_callback=None, max_output_tokens=None):
        text = self._ask(
            system_prompt, user_prompt, timeout,
            max_tokens=max_output_tokens)
        if stream_callback is not None:
            try:
                stream_callback(text)
            except Exception:
                pass
        return text

    def generate_activity_source(self, system_prompt, user_prompt,
                                 timeout=_PROVIDER_CODEGEN_TIMEOUT,
                                 stream_callback=None, max_output_tokens=None):
        text = self.generate_text(
            system_prompt, user_prompt, timeout,
            stream_callback=stream_callback,
            max_output_tokens=max_output_tokens,
        )
        # The service always reports finish_reason "stop", even when it ran
        # out of tokens.  An opening code fence that never closes is the one
        # reliable sign that the file was cut off.
        if text.count('```') % 2:
            raise ProviderError(
                'Sugar-AI stopped early: the returned source is truncated. '
                'Try a smaller activity or the compact code size.')
        return extract_activity_source_from_response(text)

    def _ask(self, system_prompt, user_prompt, timeout, max_tokens=None):
        payload = {
            'chat': True,
            'messages': [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': user_prompt},
            ],
            'max_length': min(max_tokens or self._MAX_LENGTH,
                              self._MAX_LENGTH),
            'temperature': 0.3,
        }
        response_data = _post_json(
            self._endpoint,
            payload,
            {
                'X-API-Key': self._api_key,
                'Content-Type': 'application/json',
                'User-Agent': 'SugarActivityOnDemand/1.0',
            },
            # The server gives its model 120 s; wait longer than that so its
            # own error message arrives instead of a bare client timeout.
            max(timeout, 150),
            'Sugar-AI',
            # Every request counts against a small daily quota.
            retries=0,
        )
        return _strip_reasoning(
            _chat_completion_message_text(response_data, 'Sugar-AI'))


def _server_endpoint(address, api_path):
    """Return the request URL for a server address typed by a person.

    Accepts what people actually have to hand: ``localhost:1234``,
    ``http://192.168.1.5:11434/``, a base URL ending in ``/v1``, or the
    complete request URL.
    """
    address = address.strip()
    if '://' not in address:
        address = 'http://' + address
    address = address.rstrip('/')
    try:
        parts = urllib.parse.urlsplit(address)
        valid = (
            parts.scheme in ('http', 'https') and bool(parts.hostname)
            and parts.username is None and parts.port != 0
            and not parts.netloc.endswith(':')
            and not any(char.isspace() for char in address)
            and not any(char in address for char in ('?', '#', '\\'))
        )
    except ValueError:
        valid = False
    if not valid:
        raise ProviderError(
            'The server address is not valid. Use something like '
            'http://localhost:11434')
    if address.endswith(api_path):
        return address
    if address.endswith('/v1'):
        address = address[:-len('/v1')]
    return address + api_path


_REASONING_BLOCK = re.compile(r'\A\s*<think>.*?</think>', re.DOTALL)


def _strip_reasoning(text):
    """Drop the leading <think> block some open models put in their answer.

    Self-hosted servers often pass it through as ordinary content, where its
    prose and braces would be mistaken for the JSON plan or the code.
    """
    return _REASONING_BLOCK.sub('', text, count=1).strip()


def _responses_endpoint(endpoint):
    endpoint = (endpoint or 'https://api.freemodel.dev').strip().rstrip('/')
    if endpoint.endswith('/responses'):
        return endpoint
    if endpoint.endswith('/v1'):
        return endpoint + '/responses'
    return endpoint + '/v1/responses'


def _responses_text(response_data):
    direct_text = response_data.get('output_text')
    if isinstance(direct_text, str) and direct_text:
        return direct_text

    blocks = []
    output = response_data.get('output')
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            text = item.get('text')
            if isinstance(text, str):
                blocks.append(text)
            content = item.get('content')
            if isinstance(content, str):
                blocks.append(content)
            elif isinstance(content, list):
                for content_item in content:
                    if not isinstance(content_item, dict):
                        continue
                    text = content_item.get('text')
                    if isinstance(text, str):
                        blocks.append(text)

    if blocks:
        text = ''.join(blocks)
        if response_data.get('status') == 'incomplete':
            details = response_data.get('incomplete_details') or {}
            raise ProviderError(
                'FreeModel stopped early (%s); the returned text is '
                'truncated.' % (details.get('reason') or 'incomplete'))
        return text

    raise ProviderError('FreeModel response did not contain a result.')


def _chat_completion_message_text(response_data, label):
    try:
        choices = response_data['choices']
        choice = choices[0]
    except (KeyError, IndexError, TypeError):
        raise ProviderError('%s response did not contain a result.' % label)

    if not isinstance(choice, dict):
        raise ProviderError('%s response did not contain a result.' % label)

    message = choice.get('message') or choice.get('delta') or {}
    if not isinstance(message, dict):
        raise ProviderError('%s response did not contain a result.' % label)

    text = _content_to_text(message.get('content')).strip()
    if text:
        # Even with text present, finish_reason=length means the tail of
        # the source was cut off; surface the truncation instead of
        # letting it fail later as a mystery syntax error.
        truncated_reason = (
            choice.get('finish_reason') or choice.get('finishReason') or ''
        )
        if str(truncated_reason) == 'length':
            raise ProviderError(
                '%s stopped early: output token budget exhausted '
                '(finish_reason length); the returned source is truncated.'
                % label
            )
        return text

    refusal = (
        _content_to_text(message.get('refusal')).strip() or
        _content_refusal_text(message.get('content')).strip()
    )
    if refusal:
        raise ProviderError(
            '%s refused the request: %s' % (label, refusal[:300])
        )

    tool_calls = message.get('tool_calls') or choice.get('tool_calls')
    if tool_calls:
        raise ProviderError(
            '%s returned tool calls instead of activity text. Select a '
            'text/code chat model for generation.' % label
        )

    finish_reason = (
        choice.get('finish_reason') or choice.get('finishReason') or ''
    )
    if finish_reason:
        raise ProviderError(
            _chat_finish_reason_error(label, finish_reason, message)
        )

    reasoning = (
        _content_to_text(message.get('reasoning_content')).strip() or
        _content_to_text(message.get('reasoning')).strip()
    )
    if reasoning:
        raise ProviderError(
            '%s returned reasoning but no final activity text. Try rerunning '
            'with a smaller prompt or a text/code model that returns normal '
            'assistant content.' % label
        )

    raise ProviderError(
        '%s returned an empty assistant message with no activity text content.'
        % label
    )


def _content_refusal_text(value):
    if isinstance(value, list):
        blocks = []
        for item in value:
            if isinstance(item, dict):
                blocks.append(_content_to_text(item.get('refusal')))
        return ''.join(blocks)
    if isinstance(value, dict):
        return _content_to_text(value.get('refusal'))
    return ''


def _chat_finish_reason_error(label, finish_reason, message):
    reason = str(finish_reason)
    if reason == 'length':
        return (
            '%s stopped before returning activity.py '
            '(finish_reason=length). Try a smaller activity prompt or a '
            'model with a larger output budget.' % label
        )
    if reason in ('content_filter', 'safety'):
        return (
            '%s blocked the activity response '
            '(finish_reason=%s). Try a classroom-safe wording or a different '
            'model.' % (label, reason)
        )
    if reason == 'tool_calls':
        return (
            '%s returned tool calls instead of activity text. Select a '
            'text/code chat model for generation.' % label
        )

    detail = _content_to_text(message.get('reasoning_content')).strip()
    if detail:
        return (
            '%s returned no final activity text '
            '(finish_reason=%s) after reasoning. Try rerunning with a smaller '
            'prompt or a different OpenRouter route/model.'
            % (label, reason)
        )
    return (
        '%s returned no activity text (finish_reason=%s). Try rerunning or '
        'switching to a text/code model such as '
        'google/gemini-3.5-flash.'
        % (label, reason)
    )


def _raise_response_error(response_data, label):
    if not isinstance(response_data, dict):
        return
    error = response_data.get('error')
    if not error:
        return

    if isinstance(error, dict):
        message = _content_to_text(error.get('message')).strip()
        if not message:
            message = _content_to_text(error.get('detail')).strip()
        code = error.get('code') or error.get('type')
        if code and message:
            message = '%s: %s' % (code, message)
        elif code:
            message = str(code)
        if not message:
            try:
                message = json.dumps(error, sort_keys=True)[:500]
            except (TypeError, ValueError):
                message = str(error)[:500]
    else:
        message = str(error)[:500]

    raise ProviderError('%s request failed: %s' % (label, message))


def _content_to_text(value):
    """Flatten a provider content field (str / list / dict) to plain text."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ''.join(_content_to_text(item) for item in value)
    if isinstance(value, dict):
        blocks = []
        for key in ('text', 'content', 'output_text', 'value'):
            text = _content_to_text(value.get(key))
            if text:
                blocks.append(text)
        parts = value.get('parts')
        if isinstance(parts, list):
            blocks.append(_content_to_text(parts))
        return ''.join(blocks)
    return ''


_IMAGE_UNSUPPORTED_MARKERS = (
    'does not support image',
    'doesn\'t support image',
    'cannot read image',
    'can\'t read image',
    'no image input',
    'not support image input',
    'image input not supported',
    'cannot process image',
)


def _is_image_unsupported_error(value):
    """True when a model reply says the model cannot read the attached image.

    OpenRouter and other gateways surface this as an assistant message such
    as "ERROR: Cannot read image.png (this model does not support image
    input)" when the routed model is text-only.  Callers turn this into a
    :class:`ProviderImageUnsupportedError` so the reference flow can fall
    back to a vision-capable provider.
    """
    lowered = _content_to_text(value).lower()
    return any(marker in lowered for marker in _IMAGE_UNSUPPORTED_MARKERS)


def _post_json(url, payload, headers, timeout, label, safe_error=False,
               retries=None):
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode('utf-8'),
        headers=headers,
        method='POST',
    )
    try:
        with _urlopen_with_retry(
                request, timeout, label, retries=retries) as response:
            response_data = json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as error:
        if error.code == 402:
            raise ProviderError(
                '%s request failed with HTTP 402: insufficient API credits '
                'for the requested output budget. Add credits or lower the '
                'output token limit.' % label
            )
        if safe_error:
            # OpenRouter rejects images sent to text-only routes with HTTP
            # 400.  Classify that so callers can fall back to a vision
            # provider; the raw body is never echoed back to the user.
            try:
                body = error.read().decode('utf-8', errors='replace')
            except OSError:
                body = ''
            if _is_image_unsupported_error(body):
                raise ProviderImageUnsupportedError(
                    'The configured model cannot read the reference image '
                    '(no image input support). Use a vision-capable model '
                    'or provider.'
                )
            raise ProviderError(
                '%s request failed with HTTP %d.' % (label, error.code))
        detail = error.read().decode('utf-8', errors='replace')[:500]
        raise ProviderError(
            '%s request failed with HTTP %d: %s'
            % (label, error.code, detail)
        )
    except (OSError, ValueError) as error:
        raise ProviderError('%s request failed: %s' % (label, error))
    if safe_error and isinstance(response_data, dict) and \
            response_data.get('error'):
        if _is_image_unsupported_error(response_data.get('error')):
            raise ProviderImageUnsupportedError(
                'The configured model cannot read the reference image '
                '(no image input support). Use a vision-capable model '
                'or provider.'
            )
        raise ProviderError(
            '%s request failed: %s' % (
                label,
                sanitize_reference_error(response_data.get('error')),
            )
        )
    _raise_response_error(response_data, label)
    return response_data


_PROVIDER_FACTORIES = {
    'gemini': GeminiProvider,
    'openai': OpenAIProvider,
    'openrouter': OpenAICompatibleProvider,
    'deepseek': OpenAICompatibleProvider,
    'qwen': OpenAICompatibleProvider,
    'moonshot': OpenAICompatibleProvider,
    'opencode': OpenAICompatibleProvider,
    'opencode-go': OpenAICompatibleProvider,
    'freemodel': FreeModelProvider,
    'claude': ClaudeProvider,
    'ollama': OllamaProvider,
    'local-server': LocalServerProvider,
    'sugar-ai': SugarAIProvider,
}

# Addresses used until the user enters their own.
_DEFAULT_ENDPOINTS = {
    'ollama': 'http://127.0.0.1:11434',
    'local-server': 'http://127.0.0.1:1234',
    'sugar-ai': 'https://ai.sugarlabs.org',
}


def normalize_provider_name(provider_name):
    name = (provider_name or 'default').strip().lower()
    aliases = {
        'anthropic': 'claude',
        'codex': 'openai',
        'default': 'default',
        'deepseek': 'deepseek',
        'freemodel': 'freemodel',
        'gemini': 'gemini',
        'google': 'gemini',
        'llama.cpp': 'local-server',
        'lmstudio': 'local-server',
        'local': 'local-template',
        'local-server': 'local-server',
        'local-template': 'local-template',
        'moonshot': 'moonshot',
        'none': 'local-template',
        'offline': 'local-template',
        'ollama': 'ollama',
        'opencode': 'opencode',
        'opencode-go': 'opencode-go',
        'openai': 'openai',
        'openrouter': 'openrouter',
        'qwen': 'qwen',
        'sugar-ai': 'sugar-ai',
        'sugarai': 'sugar-ai',
        'template': 'local-template',
    }
    return aliases.get(name, name)


def create_provider(provider_name, api_key=None, model=None, endpoint=None):
    """Create a provider from runtime settings without persisting secrets."""
    requested = normalize_provider_name(provider_name)
    if requested == 'default':
        requested = get_default_provider_name()
    if requested == 'local-template':
        return None

    factory = _PROVIDER_FACTORIES.get(requested)
    if factory is None:
        raise ProviderError('Unknown LLM provider: %s' % requested)

    settings = {}
    if model:
        settings['model'] = model
    if endpoint:
        settings['endpoint'] = endpoint
    if requested != 'ollama' and api_key:
        settings['api_key'] = api_key
    if issubclass(factory, OpenAICompatibleProvider):
        settings['provider_name'] = requested
    return factory(**settings)


def get_default_provider_name():
    requested = normalize_provider_name(
        os.environ.get('AOD_LLM_PROVIDER', 'default')
    )
    if requested != 'default':
        return requested

    for name in ('gemini', 'openai', 'openrouter', 'claude', 'deepseek',
                 'qwen', 'moonshot', 'opencode', 'opencode-go',
                 'freemodel', 'sugar-ai'):
        if _is_cloud_provider_configured(name):
            return name
    return get_local_provider_name()


def get_local_provider_name():
    for name in LOCAL_PROVIDER_NAMES:
        if _is_provider_configured(name):
            return name
    return 'local-template'


def get_configured_provider(provider_name='default'):
    return create_provider(provider_name)


def get_provider_statuses():
    """Return provider availability for preferences and diagnostics."""
    statuses = [{
        'name': 'local-template',
        'label': 'Local template planner',
        'available': True,
        'configured': True,
        'model': 'template',
        'reason': '',
    }]

    for name in ('gemini', 'openai', 'openrouter', 'deepseek', 'qwen',
                 'moonshot', 'opencode', 'opencode-go', 'freemodel',
                 'claude', 'ollama', 'local-server', 'sugar-ai'):
        configured = _is_provider_configured(name)
        statuses.append({
            'name': name,
            'label': _provider_label(name),
            'available': configured,
            'configured': configured,
            'model': _provider_model(name),
            'reason': '' if configured else _provider_missing_reason(name),
        })
    return statuses


def _is_provider_configured(name):
    if name == 'ollama':
        provider = normalize_provider_name(
            os.environ.get('AOD_LLM_PROVIDER', '')
        )
        return any((
            os.environ.get('AOD_OLLAMA_MODEL'),
            os.environ.get('AOD_OLLAMA_ENDPOINT'),
            os.environ.get('AOD_OLLAMA_URL'),
            os.environ.get('OLLAMA_HOST'),
            provider == 'ollama',
        ))
    if name == 'local-server':
        return bool(os.environ.get('AOD_LOCAL_SERVER_MODEL'))
    return _is_cloud_provider_configured(name)


def _is_cloud_provider_configured(name):
    key_name = _provider_key_env(name)
    return bool(key_name and os.environ.get(key_name))


def _provider_label(name):
    if name in OpenAICompatibleProvider._CONFIG:
        return OpenAICompatibleProvider._CONFIG[name]['label']
    return _PROVIDER_FACTORIES[name].label


def _provider_key_env(name):
    if name in OpenAICompatibleProvider._CONFIG:
        return OpenAICompatibleProvider._CONFIG[name]['key_env']
    key_by_name = {
        'freemodel': 'FREEMODEL_API_KEY',
        'gemini': 'GEMINI_API_KEY',
        'openai': 'OPENAI_API_KEY',
        'claude': 'ANTHROPIC_API_KEY',
        'sugar-ai': 'SUGAR_AI_API_KEY',
    }
    return key_by_name.get(name)


def _provider_model(name):
    model_env = {
        'gemini': ('AOD_GEMINI_MODEL', 'gemini-2.5-flash'),
        'openai': ('AOD_OPENAI_MODEL', 'gpt-4.1-mini'),
        'openrouter': (
            'AOD_OPENROUTER_MODEL',
            'google/gemini-3.5-flash',
        ),
        'deepseek': ('AOD_DEEPSEEK_MODEL', 'deepseek-chat'),
        'qwen': ('AOD_QWEN_MODEL', 'qwen-turbo'),
        'moonshot': ('AOD_MOONSHOT_MODEL', 'moonshot-v1-8k'),
        'opencode': ('AOD_OPENCODE_MODEL', 'claude-sonnet-4-6'),
        'opencode-go': ('AOD_OPENCODE_GO_MODEL', 'kimi-k2.7-code'),
        'freemodel': ('AOD_FREEMODEL_MODEL', 'gpt-5.5'),
        'claude': ('AOD_CLAUDE_MODEL', 'claude-sonnet-4-6'),
        'ollama': ('AOD_OLLAMA_MODEL', 'llama3.1'),
        'local-server': ('AOD_LOCAL_SERVER_MODEL', ''),
    }
    if name == 'sugar-ai':
        return SugarAIProvider.model
    env_name, default = model_env[name]
    return os.environ.get(env_name, default)


def _provider_missing_reason(name):
    if name == 'ollama':
        return 'Set AOD_LLM_PROVIDER=ollama or AOD_OLLAMA_MODEL.'
    if name == 'local-server':
        return 'Set AOD_LOCAL_SERVER_MODEL.'
    return 'Set %s.' % _provider_key_env(name)
