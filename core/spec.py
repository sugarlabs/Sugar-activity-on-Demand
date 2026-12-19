# Copyright (C) 2026 Sugar Labs
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# SPDX-License-Identifier: GPL-3.0-or-later

from dataclasses import asdict
from dataclasses import dataclass
import unicodedata


CATEGORIES = (
    'logic_math',
    'science',
    'language',
    'tools_utils',
    'games',
    'creation',
)

CATEGORY_FALLBACK = 'creation'

CODE_SIZES = ('compact', 'standard', 'full')

MAX_PROMPT_LENGTH = 12000

# Sentinel headers marking a prompt that already carries the learner's
# confirmed clarifying answers or an agreed build plan.  Such a prompt is an
# already-expanded brief and must not be re-paraphrased by auto-enhancement,
# which could drop or soften the confirmed answers.
CONFIRMED_REQUIREMENTS_HEADER = 'Confirmed requirements:'
AGREED_PLAN_HEADER = 'Agreed plan:'

TEMPLATES = (
    'auto',
    'canvas',
    'carrom',
    'chess',
    'grid',
    'narrative',
    'quiz',
    'utility',
)

LICENSE_IDS = (
    'MIT',
    'GPL-3.0-or-later',
    'Apache-2.0',
    'AGPL-3.0-or-later',
    'LGPL-3.0-or-later',
    'MPL-2.0',
    'BSD-3-Clause',
)

# Invisible characters that belong inside a word: zero-width non-joiner,
# zero-width joiner and word joiner.
_IN_WORD = {'\u200c', '\u200d', '\u2060'}


@dataclass
class ActivitySpec:
    """A validated, provider-independent activity generation request."""

    name: str
    prompt: str
    category: str
    license_id: str
    template: str = 'auto'
    age_band: str = 'all'
    learner_goal: str = ''
    code_size: str = 'standard'
    categories: tuple = ()

    def learning_categories(self):
        """Return the ordered, unique learning areas selected by the user.

        ``category`` remains the primary area for compatibility with older
        projects and template-selection code.  ``categories`` carries the
        complete multi-select choice.
        """
        selected = []
        if self.category in CATEGORIES:
            selected.append(self.category)
        values = self.categories if isinstance(self.categories, (list, tuple)) \
            else ()
        for value in values:
            if value in CATEGORIES and value not in selected:
                selected.append(value)
        return tuple(selected)

    def validate(self):
        errors = []

        if not isinstance(self.name, str) or not self.name.strip():
            errors.append('Activity name is required.')
        elif len(self.name.strip()) > 80:
            errors.append('Activity name must be 80 characters or fewer.')

        if not isinstance(self.prompt, str) or not self.prompt.strip():
            errors.append('Activity prompt is required.')
        elif len(self.prompt.strip()) > MAX_PROMPT_LENGTH:
            errors.append(
                'Activity prompt must be %d characters or fewer.'
                % MAX_PROMPT_LENGTH
            )

        if self.category not in CATEGORIES:
            errors.append('Unknown activity category: %s' % self.category)

        if not isinstance(self.categories, (list, tuple)):
            errors.append('Activity categories must be a list or tuple.')
        else:
            for category in self.categories:
                if category not in CATEGORIES:
                    errors.append(
                        'Unknown activity category: %s' % category)

        if self.template not in TEMPLATES:
            errors.append('Unknown activity template: %s' % self.template)

        if self.license_id not in LICENSE_IDS:
            errors.append('Unknown activity license: %s' % self.license_id)

        if not isinstance(self.age_band, str) or not self.age_band.strip():
            errors.append('Activity age band is required.')

        if self.code_size not in CODE_SIZES:
            errors.append('Unknown code size: %s' % self.code_size)

        return errors

    def normalized(self):
        """Return a copy with whitespace normalized and soft steering
        fields coerced to safe values.

        Category, template, and code size only steer the plan, so an
        unrecognized value (from UI drift or an older saved session)
        falls back to a sensible default instead of failing the whole
        generation.
        """
        name = _normalize_spaces(self.name)
        if isinstance(name, str):
            name = name[:80]
        prompt = self.prompt.strip() if isinstance(self.prompt, str) \
            else self.prompt
        category = self.category if self.category in CATEGORIES \
            else CATEGORY_FALLBACK
        categories = []
        if isinstance(self.categories, (list, tuple)):
            for value in self.categories:
                if value in CATEGORIES and value not in categories:
                    categories.append(value)
        if category in categories:
            categories.remove(category)
        categories.insert(0, category)
        return ActivitySpec(
            name=name,
            prompt=prompt,
            category=category,
            license_id=self.license_id,
            template=self.template if self.template in TEMPLATES
            else 'auto',
            age_band=_normalize_spaces(self.age_band) or 'all',
            learner_goal=_normalize_spaces(self.learner_goal),
            code_size=self.code_size if self.code_size in CODE_SIZES
            else 'standard',
            categories=tuple(categories),
        )

    def to_dict(self):
        return asdict(self)

    def to_prompt(self):
        goal = self.learner_goal or 'Infer the activity goal from the idea.'
        idea, requirements = _split_confirmed_requirements(self.prompt)
        lines = [
            'Activity name: %s' % self.name,
            'Learner idea: %s' % idea,
        ]
        if requirements:
            # The learner explicitly chose these answers in the guided flow;
            # surface them as their own must-honor section so the planner and
            # code generator treat them as constraints, not loose context.
            lines.append(
                'Confirmed requirements (the learner explicitly chose these '
                '— honor every one):\n%s' % requirements)
        lines.extend([
            'Discovery category: %s' % self.category,
            'Selected discovery tags (context only; do not inject curriculum '
            'or mechanics absent from the idea): %s' % ', '.join(
                self.learning_categories()),
            'Template preference: %s' % self.template,
            'Age band: %s' % self.age_band,
            'Learner goal: %s' % goal,
            'License: %s' % self.license_id,
        ])
        return '\n'.join(lines)

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise TypeError('Activity spec data must be a dictionary.')

        categories = data.get('categories', ()) or ()
        if isinstance(categories, str):
            categories = (categories,)
        elif isinstance(categories, (list, tuple)):
            categories = tuple(categories)
        else:
            categories = ()

        return cls(
            name=data.get('name', ''),
            prompt=data.get('prompt', ''),
            category=data.get('category', ''),
            license_id=data.get('license_id', 'MIT'),
            template=data.get('template', 'auto'),
            age_band=data.get('age_band', 'all'),
            learner_goal=data.get('learner_goal', ''),
            code_size=data.get('code_size', 'standard'),
            categories=categories,
        )


def name_from_prompt(prompt):
    """Build a short editable activity name from a learner prompt."""
    # One form for accented letters, plain apostrophes, no soft hyphens.
    prompt = unicodedata.normalize('NFC', prompt)
    prompt = prompt.replace('\u2019', "'").replace('\u00ad', '')
    out = []
    for char in prompt:
        cat = unicodedata.category(char)[0]
        attached = bool(out) and out[-1] not in (' ', "'")
        if char == "'" or cat in 'LN':
            out.append(char)
        # Marks and joiners count only when attached to a word, so an
        # emoji's variation selector does not become a word of its own.
        elif (cat == 'M' or char in _IN_WORD) and attached:
            out.append(char)
        else:
            out.append(' ')
    words = [w.strip("'") for w in ''.join(out).split()]
    words = [w for w in words if w]
    ignored = {
        'a', 'an', 'and', 'app', 'activity', 'build', 'create', 'for',
        'make', 'me', 'of', 'please', 'the', 'to', 'where', 'with',
    }
    useful = [word for word in words if word.lower() not in ignored]
    selected = useful[:4] or words[:4] or ['Learning', 'Activity']
    name = ' '.join(word.capitalize() for word in selected)
    if len(name) > 80:
        # Cut at a space so a letter is never separated from its marks.
        name = name[:81].rsplit(' ', 1)[0][:80]
    return name


def _split_confirmed_requirements(prompt):
    """Separate the confirmed-answers block from the base idea.

    The guided flow prepends a ``Confirmed requirements:`` block (the
    learner's explicit clarifying answers) ahead of the base idea,
    separated by a blank line.  Pulling it out lets :meth:`ActivitySpec.
    to_prompt` present those answers as hard constraints instead of
    burying them inside the free-text idea.  Returns ``(idea,
    requirements)`` where ``requirements`` is ``''`` when no block is
    present, leaving plain prompts unchanged.
    """
    if not isinstance(prompt, str):
        return prompt, ''
    index = prompt.find(CONFIRMED_REQUIREMENTS_HEADER)
    if index == -1:
        return prompt, ''
    after = prompt[index + len(CONFIRMED_REQUIREMENTS_HEADER):]
    # The block runs until the first blank line (the section separator);
    # everything before the header and after the block is the base idea.
    body, _, rest = after.partition('\n\n')
    idea = (prompt[:index] + rest).strip()
    return idea, body.strip()


def _normalize_spaces(value):
    if not isinstance(value, str):
        return value
    return ' '.join(value.split())
