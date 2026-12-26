# Copyright (C) 2026 Sugar Labs
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Sugar Activity Studio panel.

The complete Activity on Demand user interface: chooser, create page,
and the studio (live preview, code review, versions, refinement chat,
XO / Flatpak export, install-and-open).  Extracted from the Sugar shell
fork's home view (src/jarabe/desktop/homebox.py) and runnable without
the Sugar shell; Install & Open uses sugar3's bundle API plus the
system sugar-activity3 launcher.

The studio shares ~/.sugar/default/aod with a Sugar shell install, so
projects and sessions created in either place appear in both.
"""

import json
import difflib
import logging
import math
import os
import random
import re
import shutil
import glob
import subprocess
import threading
import time
from gettext import gettext as _

import cairo

from llm.providers import LOCAL_PROVIDER_NAMES

import gi
gi.require_version('Gtk', '3.0')

from gi.repository import Gtk
from gi.repository import Gdk
from gi.repository import GObject
from gi.repository import GLib
from gi.repository import Pango

from sugar3.graphics import style
from sugar3.graphics.icon import CanvasIcon
from sugar3.graphics.icon import Icon
from sugar3.graphics.icon import _IconBuffer
from sugar3.graphics.toolbutton import ToolButton

from ui.ring import HomeRingLayout

# Resolved relative to this module so it works from a repo checkout and
# from inside an installed .xo bundle.
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ACTIVITY_ICON = os.path.join(_PROJECT_ROOT, 'activity', 'activity.svg')
_LEARNING_AREA_ICON_ROOT = os.path.join(
    _PROJECT_ROOT, 'data', 'icons', 'learning-areas')
_PROMPT_CONTROL_ICON_ROOT = os.path.join(
    _PROJECT_ROOT, 'data', 'icons', 'prompt-controls')
_SUGAR_ICON_ROOT = '/usr/share/icons/sugar/scalable'

_LEARNING_AREA_ICON_FILES = {
    'logic_math': 'logic-math-color.svg',
    'science': 'science-color.svg',
    'language': 'language-color.svg',
    'tools_utils': 'tools-color.svg',
    'games': 'games-color.svg',
    'creation': 'creation-color.svg',
}

_PROMPT_CONTROL_ICON_FILES = {
    'example': 'prompt-add.svg',
    'reference': 'prompt-image.svg',
    'send': 'prompt-send.svg',
}

# OpenRouter routes that reliably accept image input.  When the learner's
# configured OpenRouter model is text-only (its route exposes no image
# endpoint), reference-image analysis retries with these vision routes on
# the same API key before giving up.
_OPENROUTER_VISION_FALLBACK_MODELS = (
    'google/gemini-3.5-flash',
    'google/gemini-2.5-flash',
)


def _brand_icon_kwargs(file_property='file'):
    """Icon kwargs naming the studio's logo, or the theme XO if it is gone.

    Icon takes ``file``, CanvasIcon takes ``file_name`` — hence the
    argument.
    """
    if os.path.exists(_ACTIVITY_ICON):
        return {file_property: _ACTIVITY_ICON}
    return {'icon_name': 'computer-xo'}


def _sugar_action_icon_kwargs(icon_name):
    """Prefer Sugar's recolourable SVG instead of a host-theme substitute."""
    for category in ('actions', 'categories', 'emblems', 'status', 'device',
                     'devices', 'places'):
        path = os.path.join(_SUGAR_ICON_ROOT, category, icon_name + '.svg')
        if os.path.isfile(path):
            return {'file': path}
    return {'icon_name': icon_name}


def _learning_area_icon_kwargs(learning_area, fallback_icon_name):
    """Return the bundled Sugar artwork for a prompt-screen category."""
    filename = _LEARNING_AREA_ICON_FILES.get(learning_area, '')
    path = os.path.join(_LEARNING_AREA_ICON_ROOT, filename)
    if filename and os.path.isfile(path):
        return {'file': path}
    return _sugar_action_icon_kwargs(fallback_icon_name)


def _prompt_control_icon_kwargs(control, fallback_icon_name):
    """Return a bundled Sugar-style icon for a prompt action."""
    filename = _PROMPT_CONTROL_ICON_FILES.get(control, '')
    path = os.path.join(_PROMPT_CONTROL_ICON_ROOT, filename)
    if filename and os.path.isfile(path):
        return {'file': path}
    return _sugar_action_icon_kwargs(fallback_icon_name)


def _activity_tools_presets(plan, source=''):
    """Return honest quick changes supported by this activity's shape."""
    plan = plan if isinstance(plan, dict) else {}
    haystack = ' '.join(str(value) for value in (
        plan.get('template', ''), plan.get('summary', ''),
        plan.get('interaction_model', ''), source[:5000])).lower()
    presets = [
        (_('Clearer instructions'),
         _('Make the instructions and goal clearer without changing the '
           'activity’s main idea.')),
        (_('Improve appearance'),
         _('Improve the colors, spacing, and visual hierarchy while keeping '
           'the activity readable and fully working.')),
        (_('Fix a problem'),
         _('Find and fix the most important interaction or gameplay problem '
           'while preserving the current activity.')),
        (_('Larger text'),
         _('Increase important text and control labels while keeping the '
           'layout clear and usable.')),
    ]
    if any(word in haystack for word in
           ('game', 'quiz', 'challenge', 'score', 'obstacle', 'race')):
        presets.insert(0, (
            _('Adjust challenge'),
            _('Adjust the challenge so it is engaging and fair, with clear '
              'feedback and a reachable goal.')))
    if any(word in haystack for word in
           ('level', 'round', 'stage', 'game', 'race')):
        presets.append((
            _('Add a level'),
            _('Add one complete next level with progress, feedback, and a '
              'working way to continue or replay.')))
    if any(word in haystack for word in
           ('key', 'keyboard', 'click', 'drag', 'control', 'swim', 'move')):
        presets.append((
            _('Improve controls'),
            _('Make the controls responsive, discoverable, and consistent '
              'without changing the activity goal.')))
    return presets[:6]


def _activity_reflection_prompts(plan):
    plan = plan if isinstance(plan, dict) else {}
    haystack = ' '.join(str(value) for value in (
        plan.get('template', ''), plan.get('summary', ''),
        plan.get('interaction_model', ''))).lower()
    if any(word in haystack for word in ('game', 'race', 'obstacle')):
        return (_('Play one round and try the main controls.'),
                _('Watch what changes when you move, meet an obstacle, '
                  'score, or reach the goal.'),
                _('Explain in your own words how an action changes what '
                  'happens next.'),
                _('Imagine one change that would make the next round '
                  'clearer, fairer, or more fun.'))
    if 'quiz' in haystack:
        return (_('Answer one question, including one wrong answer.'),
                _('Notice whether the feedback helps you understand why.'),
                _('Explain how the activity responds to an answer and helps '
                  'you decide what to try next.'),
                _('Imagine one change that would make the next question '
                  'clearer or more helpful.'))
    if any(word in haystack for word in ('draw', 'paint', 'create')):
        return (_('Make something using at least two tools.'),
                _('Notice which tool or instruction needs more explanation.'),
                _('Explain how your choices and the tools changed what '
                  'appeared on the canvas.'),
                _('Imagine one change that would help you create with less '
                  'friction.'))
    return (_('Try the activity once from start to finish.'),
            _('Notice what feels clear and where you pause.'),
            _('Explain in your own words what you did and how the activity '
              'responded.'),
            _('Imagine the one change that would help most next time.'))


def _activity_student_explanation(plan):
    """Summarize the interaction as a short, observable learner loop."""
    plan = plan if isinstance(plan, dict) else {}
    behavior = plan.get('interaction_model') or plan.get('summary') or \
        _('Try an action and watch how the activity responds.')
    steps = plan.get('learner_steps') or plan.get('classroom_flow') or []
    if not isinstance(steps, (list, tuple)):
        steps = [steps] if steps else []
    visible_steps = [str(step).strip() for step in steps[:4]
                     if str(step).strip()]
    if not visible_steps:
        return str(behavior)
    return '%s\n\n%s\n%s' % (
        behavior,
        _('Follow the loop:'),
        '\n'.join('• %s' % step for step in visible_steps))


def _activity_health_rows(plan):
    """Translate pipeline evidence into truthful, non-judgmental statuses."""
    plan = plan if isinstance(plan, dict) else {}
    verification = str(plan.get('verification_status', '')).lower()
    runtime = str(plan.get('runtime_check', '')).lower()
    critic = str(plan.get('critic', '')).lower()

    def state(value, passed=('passed', 'ok')):
        if any(value == item or value.startswith(item + ':')
               for item in passed):
            return _('Passed')
        if value.startswith('skipped'):
            return _('Skipped')
        if value in ('failed', 'error') or value.startswith('failed:'):
            return _('Failed')
        return _('Unavailable')

    return [
        (_('Code checks'), state(verification)),
        (_('Activity launch'), state(runtime)),
        (_('Journal save test'),
         _('Passed') if runtime == 'passed' else
         (_('Skipped') if runtime.startswith('skipped') else
          _('Unavailable'))),
        (_('Model review'), state(critic, ('ok', 'patched'))),
    ]


class CreateAIActivityPanel(Gtk.EventBox):
    __gtype_name__ = 'SugarCreateAIActivityPanel'
    _css_loaded = False
    _CODE_COLORS = {
        'line_number': '#6e6e6e',
        'keyword': '#0000cc',
        'class_name': '#267f99',
        'function': '#795e26',
        'string': '#a31515',
        'comment': '#007000',
        'number': '#098658',
        'constant': '#0000cc',
        'property': '#001080',
        'plain': '#111111',
        'markdown': '#0451a5',
        'diff_added': '#007000',
        'diff_deleted': '#b00000',
        'diff_added_bg': '#dff8df',
        'diff_deleted_bg': '#ffe0e0',
    }
    _PYTHON_KEYWORDS = set([
        'and', 'as', 'assert', 'break', 'class', 'continue', 'def', 'del',
        'elif', 'else', 'except', 'False', 'finally', 'for', 'from', 'global',
        'if', 'import', 'in', 'is', 'lambda', 'None', 'nonlocal', 'not', 'or',
        'pass', 'raise', 'return', 'True', 'try', 'while', 'with', 'yield',
    ])
    _PYTHON_TYPES = set([
        'Gtk', 'activity', 'GeneratedActivity', 'ToolbarBox',
        'ActivityToolbarButton', 'StopButton', 'Orientation', 'VERTICAL',
        'Activity',
    ])

    __gsignals__ = {
        'close-requested': (GObject.SignalFlags.RUN_FIRST, None, ([])),
    }

    def __init__(self):
        Gtk.EventBox.__init__(self)
        self._ensure_css()
        self.modify_bg(Gtk.StateType.NORMAL, style.COLOR_WHITE.get_gdk_color())
        self.get_style_context().add_class('create-ai-panel')
        self.connect('key-press-event', self.__activity_tools_key_press_cb)
        self._option_buttons = {}
        self._selected_options = {
            'template': 'logic_math',
            'learning_areas': ['logic_math'],
            'age_band': 'all',
            'collab': 'solo',
            'planner': 'rag',
            'policy': 'creative',
            'enhance': 'on',
            'provider': 'default',
            'license': 'mit',
            'code_size': 'standard',
        }
        self._code_size_combo = None
        self._sidebar_visible = False
        self._sidebar_toggle_button = None
        self._sidebar_revealer = None
        self._template_hint = None
        self._planner_hint = None
        self._provider_chip_value_label = None
        self._template_card_icons = {}
        self._template_card_buttons = {}
        self._learning_area_selection_started = False
        self._provider_combo = None
        self._provider_key_row = None
        self._provider_key_entry = None
        self._provider_paste_button = None
        self._provider_model_entry = None
        self._provider_model_switch_row = None
        self._provider_endpoint_entry = None
        self._provider_apply_button = None
        self._provider_remove_button = None
        self._provider_adv_row = None
        self._provider_status_label = None
        self._provider_test_running = False
        self._flatpak_export_running = False
        self._license_hint = None
        self._prompt_text = None
        self._prompt_box = None
        self._prompt_char_label = None
        self._prompt_status_label = None
        self._prompt_reference_button = None
        self._prompt_reference_clear = None
        self._prompt_send_button = None
        self._studio_prompt_labels = []
        self._preview_content_box = None
        self._last_preview_error = ''
        self._live_preview_canvas = None
        self._live_preview_activity = None
        self._preview_empty_title = None
        self._preview_empty_note = None
        self._preview_generation_spinner = None
        self._preview_generation_progress = None
        self._preview_generation_stage = None
        self._preview_generation_percent = None
        self._preview_generation_bar = None
        self._preview_generation_steps = []
        self._generation_animation_id = 0
        self._generation_animation_hide_id = 0
        self._preview_generation_xo = None
        self._xo_surface = None
        self._xo_surface_key = None
        self._preview_generation_fun = None
        self._generation_tick_count = 0
        self._generation_has_fraction = False
        self._preview_generation_canvas = None
        self._generation_wheel_cache = None
        self._generation_anim_start_us = None
        self._generation_anim_t = 0.0
        self._generation_anim_done = False
        self._generation_final_rgb = None
        self._generation_fun_next = None
        self._generation_fun_alpha = 1.0
        self._generation_stage_message = ''
        self._generation_stage_next = None
        self._generation_stage_alpha = 0.0
        self._generation_target_fraction = None
        self._generation_shown_fraction = 0.0
        self._generation_fraction_mix = 0.0
        self._generation_done_at = None
        self._generation_fade_widgets = []
        self._studio_preview_tab = None
        self._studio_review_tab = None
        self._studio_versions_tab = None
        self._studio_action_pills = []
        self._studio_mode_stack = None
        self._review_file_buttons = []
        self._review_title_label = None
        self._review_summary_label = None
        self._review_meta_label = None
        self._review_code_label = None
        self._review_source_scroll = None
        self._current_review_file = 'activity_py'
        self._review_generation_context = {}
        self._version_history_buttons = []
        self._version_history_box = None
        self._version_source_button = None
        self._version_diff_button = None
        self._version_title_label = None
        self._version_meta_label = None
        self._version_code_label = None
        self._selected_version = ''
        self._version_mode = 'diff'
        self._version_compare_before = None
        self._version_compare_after = None
        self._diff_before = ''
        self._diff_after = ''
        self._review_draft_was_shown = False
        self._repair_events_shown = 0
        self._resume_repair_job_id = None
        self._live_edit_entry = None
        self._live_edit_status_label = None
        self._live_edit_target_label = None
        self._live_edit_target = _('activity canvas')
        self._live_edit_target_is_region = False
        # 'widget' (a named control), 'region' (a dragged rectangle), or
        # 'point' (a precise spot inside a canvas). Drives how the target is
        # described to the refinement backend.
        self._live_edit_target_kind = 'widget'
        self._live_edit_on_button = None
        self._live_edit_off_button = None
        # Play mode is the safe, unsurprising default: preview clicks reach
        # the generated activity until the learner explicitly enables edits.
        self._live_edit_enabled = False
        self._live_edit_handler_ids = []
        self._live_edit_highlighted = None
        self._live_edit_panel = None
        self._live_edit_press_handled = False
        self._live_edit_targets = []
        self._preview_shell = None
        self._select_start = None
        self._select_rect = None
        # A single clicked spot inside the preview (shell coords), drawn as a
        # crosshair so the learner sees exactly what a click targeted.
        self._select_point = None
        self._ask_bar = None
        self._ask_bar_entry = None
        self._ask_bar_target_label = None
        self._ask_bar_status_label = None
        self._ask_bar_plus = None
        self._ask_bar_reference_button = None
        self._ask_bar_reference_clear = None
        self._ask_bar_send_button = None
        self._reference_image = None
        self._reference_loading_running = False
        self._reference_analysis_running = False
        self._reference_analysis_serial = 0
        self._reference_pending_sha = ''
        self._reference_inflight_sha = ''
        self._reference_inflight_job_id = ''
        self._ask_bar_edit_on = None
        self._ask_bar_edit_off = None
        self._chat_messages_box = None
        self._chat_entry = None
        self._chat_scroll = None
        self._chat_suggestions = None
        self._chat_suggestions_flow = None
        self._chat_suggestion_buttons = []
        self._aod_session_id = ''
        self._aod_active_revision_id = ''
        self._aod_original_prompt = ''
        self._activity_tools_stack = None
        self._activity_tools_title_label = None
        self._activity_tools_close_button = None
        self._activity_tools_home_first_button = None
        self._activity_tools_back_buttons = {}
        self._activity_tools_change_entry = None
        self._activity_tools_change_status = None
        self._activity_tools_change_confirm = None
        self._activity_tools_change_summary = None
        self._activity_tools_change_scroll = None
        self._activity_tools_apply_button = None
        self._activity_tools_reviewed_change = None
        self._activity_tools_confirmation_serial = 0
        self._activity_tools_whole_target = None
        self._activity_tools_selected_target = None
        self._activity_tools_selected_target_label = None
        self._activity_tools_selected_target_box = None
        self._activity_tools_presets_grid = None
        self._activity_tools_preset_buttons = []
        self._activity_tools_selected_preset = None
        self._activity_tools_selected_preset_label = None
        self._activity_tools_understand_overview = None
        self._activity_tools_understand_sections = None
        self._activity_tools_reflection_steps = []
        self._activity_tools_reflection_text = None
        self._activity_tools_reflection_prompt_label = None
        self._activity_tools_reflection_step_index = 0
        self._activity_tools_reflection_step_progress = None
        self._activity_tools_reflection_step_title = None
        self._activity_tools_reflection_step_body = None
        self._activity_tools_reflection_step_back = None
        self._activity_tools_reflection_step_next = None
        self._activity_tools_reflection_status = None
        self._activity_tools_reflection_notes = {}
        self._activity_tools_notes_box = None
        self._activity_tools_code_revealer = None
        self._activity_tools_code_toggle = None
        self._activity_tools_health_box = None
        self._activity_tools_health_revealer = None
        self._activity_tools_health_toggle = None
        self._prompt_is_placeholder = False
        self._enhance_button = None
        self._enhance_chip = None
        self._enhance_chip_value_label = None
        self._enhance_running = False
        self._prompt_already_enhanced = False
        self._enhanced_prompt_announced = False
        self._guided_state = None
        self._guided_view = None
        self._guided_body = None
        self._guided_status_label = None
        self._guided_running = False
        self._step_widget = None
        self._step_rows = {}
        self._step_labels = {}
        self._step_sub_label = None
        self._step_index = -1
        self._preview_is_fullscreen = False
        self._preview_toolbar_title = None
        self._preview_fullscreen_button = None
        self._studio_left_panel = None
        self._left_revealer = None
        self._studio_right_panel = None
        self._body_paned = None
        self._inner_paned = None
        self._activity_tools_overlay = None
        self._inner_paned_initialised = False
        self._sidebar_saved_pos = None
        self._left_saved_pos = None
        self._paned_anim_ids = {}
        self._generation_result = None
        self._generation_job_id = None
        self._generation_job_callback = \
            self._generation_job_updated_from_worker
        self._prompt_placeholder_text = _(
            'Example: "Create a fractions playground where teams build '
            'and explain models."')
        self._is_fullscreen = False
        self._home_ring = None
        self._home_ring_icons = []
        self._home_empty_box = None
        self._home_status_label = None

        box = Gtk.VBox(spacing=style.zoom(8))
        box.set_border_width(style.zoom(10))
        self.add(box)
        box.show()

        self._content_alignment = Gtk.Alignment(xalign=0.5, yalign=0.46,
                                                xscale=1, yscale=0)
        box.pack_start(self._content_alignment, True, True, 0)
        self._content_alignment.show()

        self._stack = Gtk.Stack()
        # Each workspace should size to the visible page.  Keeping Gtk.Stack's
        # horizontal homogeneity here made the 1280px home composition impose
        # a 1300px minimum on the studio, which is wider than Sugar's native
        # 1200px activity canvas.
        self._stack.set_hhomogeneous(False)
        self._stack.set_vhomogeneous(False)
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._stack.set_transition_duration(180)
        self._content_alignment.add(self._stack)
        self._stack.show()
        # Short screens (home/create) look best centered; the studio must
        # fill the window top-to-bottom instead of floating in the middle.
        self._stack.connect('notify::visible-child-name',
                            self.__content_stack_child_changed_cb)

        home_view = self._create_home_view()
        self._stack.add_named(home_view, 'home')
        home_view.show()

        create_view = self._create_create_view()
        self._stack.add_named(create_view, 'create')
        create_view.show()

        studio_view = self._create_studio_view()
        self._stack.add_named(studio_view, 'studio')
        studio_view.show()

        self._go_home()

    def reset_view(self):
        self.cancel_generation()
        self._set_activity_tools_open(False)
        self._clear_reference_image()
        self._generation_result = None
        self._review_generation_context = {}
        self._review_draft_was_shown = False
        self._aod_session_id = ''
        self._aod_active_revision_id = ''
        self._aod_original_prompt = ''
        self._show_empty_activity_preview()
        self._refresh_refinement_suggestions()
        self._go_home()
        self._reset_prompt()

    def cancel_generation(self):
        self._detach_generation_job(cancel=True)
        self._stop_generation_animation()
        self._review_generation_context = {}
        self._review_draft_was_shown = False

    def _detach_generation_job(self, cancel=False):
        if self._generation_job_id is None:
            return

        from service.service import get_service

        service = get_service()
        job_id = self._generation_job_id
        self._generation_job_id = None
        service.unwatch(job_id, self._generation_job_callback)
        if cancel:
            service.cancel_job(job_id)

    def _create_home_view(self):
        content = Gtk.VBox(spacing=style.zoom(14))
        content.set_hexpand(True)

        # A proper top toolbar: app identity on the left, primary
        # actions on the right, with a soft divider under it.
        toolbar = Gtk.HBox(spacing=style.zoom(10))
        toolbar.get_style_context().add_class('create-ai-toolbar')
        content.pack_start(toolbar, False, False, 0)
        toolbar.show()

        brand = Gtk.HBox(spacing=style.zoom(9))
        brand.set_valign(Gtk.Align.CENTER)
        try:
            brand_icon = Icon(pixel_size=style.zoom(28),
                              stroke_color='#ffffff',
                              fill_color='#ffffff',
                              **_brand_icon_kwargs())
            brand.pack_start(brand_icon, False, False, 0)
            brand_icon.show()
        except Exception:
            logging.exception('Could not create toolbar XO icon')
        brand_label = Gtk.Label()
        brand_label.set_markup(
            '<span size="large" weight="bold" foreground="#ffffff">%s</span>' %
            _('Sugar Activity Studio'))
        brand_label.set_halign(Gtk.Align.START)
        brand.pack_start(brand_label, False, False, 0)
        brand_label.show()
        toolbar.pack_start(brand, False, False, 0)
        brand.show()

        toolbar.pack_end(self._create_primary_button(
            _('Create new'), self.__home_create_new_cb), False, False, 0)
        toolbar.pack_end(self._create_plain_button(
            _('↻ Refresh'), self.__home_refresh_cb), False, False, 0)

        header = Gtk.HBox(spacing=style.zoom(12))
        content.pack_start(header, False, False, 0)
        header.show()

        titles = Gtk.VBox(spacing=style.zoom(2))
        header.pack_start(titles, False, False, 0)
        titles.show()

        title = Gtk.Label()
        title.set_markup('<span size="xx-large" weight="bold">%s</span>' %
                         _('Your activities'))
        title.get_style_context().add_class('create-ai-title')
        title.set_halign(Gtk.Align.START)
        titles.pack_start(title, False, False, 0)
        title.show()

        subtitle = Gtk.Label(
            _('Everything you have generated, around your XO. Click an '
              'icon to open it; hover or right-click for Modify.'))
        subtitle.get_style_context().add_class('create-ai-subtitle')
        subtitle.set_halign(Gtk.Align.START)
        subtitle.set_line_wrap(True)
        titles.pack_start(subtitle, False, False, 0)
        subtitle.show()

        status = Gtk.Label('')
        self._home_status_label = status
        status.get_style_context().add_class('create-ai-meta-note')
        status.set_halign(Gtk.Align.START)
        content.pack_start(status, False, False, 0)
        status.show()

        ring = HomeRingLayout()
        self._home_ring = ring
        ring.set_center(self._create_home_center_icon())
        content.pack_start(ring, True, True, 0)
        ring.show()

        empty = Gtk.VBox(spacing=style.zoom(12))
        self._home_empty_box = empty
        empty.get_style_context().add_class('create-ai-home-empty')
        empty.set_valign(Gtk.Align.CENTER)
        empty.set_margin_top(style.zoom(60))

        try:
            empty_icon = Icon(pixel_size=style.zoom(72),
                              **_brand_icon_kwargs())
            empty_icon.set_halign(Gtk.Align.CENTER)
            empty.pack_start(empty_icon, False, False, 0)
            empty_icon.show()
        except Exception:
            logging.exception('Could not create empty-state icon')

        empty_title = Gtk.Label()
        empty_title.set_markup('<span size="x-large" weight="bold">%s</span>'
                               % _('No activities yet'))
        empty_title.set_justify(Gtk.Justification.CENTER)
        empty.pack_start(empty_title, False, False, 0)
        empty_title.show()

        empty_note = Gtk.Label(
            _('Describe an idea and the studio will turn it into a real '
              'Sugar activity you can play and share.'))
        empty_note.get_style_context().add_class('create-ai-subtitle')
        empty_note.set_justify(Gtk.Justification.CENTER)
        empty_note.set_line_wrap(True)
        empty.pack_start(empty_note, False, False, 0)
        empty_note.show()

        empty_button = self._create_primary_button(
            _('Create your first activity'), self.__home_create_new_cb)
        empty_button.set_halign(Gtk.Align.CENTER)
        empty.pack_start(empty_button, False, False, style.zoom(6))

        content.pack_start(empty, True, True, 0)

        content.connect('map', self.__home_mapped_cb)
        return content

    def _home_xo_color(self):
        try:
            from sugar3.profile import get_color
            color = get_color()
            if color is not None:
                return color
        except Exception:
            logging.debug('Could not read profile color', exc_info=True)
        try:
            from sugar3.graphics.xocolor import XoColor
            return XoColor(None)
        except Exception:
            return None

    # A smooth spectral wheel — each a medium stroke with a soft matching
    # fill — laid out in hue order so the colours flow gently into one
    # another as they wrap around the ring. Tasteful, not neon.
    _HOME_RING_PALETTE = (
        '#e0605a,#f6cbc8',   # coral red
        '#e0803a,#f6ddc6',   # orange
        '#e0a13a,#f6e6c6',   # amber
        '#8faf3f,#e3edc6',   # lime
        '#5aa65a,#cfe8cf',   # green
        '#4db89b,#c7ece0',   # mint
        '#3f9b8e,#bfe2db',   # teal
        '#4a90d9,#cee0f6',   # sky
        '#6a6ad0,#d5d5f2',   # indigo
        '#9b6ac0,#e4d5f0',   # violet
        '#a05a8c,#e4cddb',   # plum
        '#d95a9b,#f6cde0',   # rose
    )

    def _home_icon_color(self):
        # The centre XO anchors the ring in a calm muted violet.
        try:
            from sugar3.graphics.xocolor import XoColor
            return XoColor('#7b74b4,#d7d1ef')
        except Exception:
            return self._home_xo_color()

    def _home_ring_color(self, index, total):
        # Spread the spectral wheel evenly across however many activities
        # there are, so the ring is always a full, balanced rainbow —
        # whether there are three icons or thirty.
        try:
            from sugar3.graphics.xocolor import XoColor
            palette = self._HOME_RING_PALETTE
            if total <= 0:
                total = 1
            pos = int(round(index / float(total) * len(palette))) % len(palette)
            return XoColor(palette[pos])
        except Exception:
            return self._home_icon_color()

    def _create_home_center_icon(self):
        kwargs = {
            'pixel_size': style.XLARGE_ICON_SIZE,
        }
        kwargs.update(_brand_icon_kwargs('file_name'))
        xo_color = self._home_icon_color()
        if xo_color is not None:
            kwargs['xo_color'] = xo_color
        icon = CanvasIcon(**kwargs)
        icon.set_tooltip_text(_('Create a new activity'))
        icon.connect('button-release-event',
                     self.__home_center_release_cb)
        icon.show()
        return icon

    def _create_home_ring_icon(self, project, index=0, total=1):
        kwargs = {
            'pixel_size': style.STANDARD_ICON_SIZE,
            'cache': True,
        }
        xo_color = self._home_ring_color(index, total)
        if xo_color is not None:
            kwargs['xo_color'] = xo_color
        if project['icon_path']:
            icon = CanvasIcon(file_name=project['icon_path'], **kwargs)
        else:
            icon = CanvasIcon(icon_name='computer-xo', **kwargs)
        icon.connect('button-release-event',
                     self.__home_icon_release_cb, project)

        caption = '%s · %s' % (
            project['template'] or _('activity'),
            time.strftime('%b %d, %Y',
                          time.localtime(project['mtime'])))
        if not self._attach_home_icon_palette(icon, project, caption):
            icon.set_tooltip_text(
                '%s\n%s' % (project['name'], caption))
        icon.show()
        return icon

    def _attach_home_icon_palette(self, icon, project, caption):
        """Give a ring icon Sugar's hover/right-click palette.

        Returns False when the palette stack is unavailable so the
        caller can fall back to a plain tooltip.
        """
        try:
            from sugar3.graphics.palette import Palette
            from sugar3.graphics.palettemenu import PaletteMenuBox
            from sugar3.graphics.palettemenu import PaletteMenuItem

            palette = Palette(project['name'])
            palette.props.secondary_text = caption

            menu_box = PaletteMenuBox()
            open_item = PaletteMenuItem(text_label=_('Open'))
            open_item.connect('activate',
                              self.__home_palette_open_cb, project)
            menu_box.append_item(open_item)
            modify_item = PaletteMenuItem(text_label=_('Modify'))
            modify_item.connect('activate',
                                self.__home_palette_modify_cb, project)
            menu_box.append_item(modify_item)
            menu_box.show_all()
            palette.set_content(menu_box)

            icon.set_palette(palette)
            icon.connect_to_palette_pop_events(palette)
            return True
        except Exception:
            logging.debug('Palette unavailable for home icons',
                          exc_info=True)
            return False

    def _refresh_home_projects(self):
        if self._home_ring is None:
            return

        from core.projects import list_generated_projects

        projects = list_generated_projects()
        icons = [self._create_home_ring_icon(project, index, len(projects))
                 for index, project in enumerate(projects)]
        self._home_ring_icons = icons
        self._home_ring.set_items(icons)

        if self._home_status_label is not None:
            self._home_status_label.set_text('')
        if projects:
            self._home_ring.show()
            self._home_empty_box.hide()
        else:
            self._home_ring.hide()
            self._home_empty_box.show()

    def _go_home(self):
        self._set_activity_tools_open(False)
        self._use_studio_layout()
        self._refresh_home_projects()
        self._stack.set_visible_child_name('home')

    def _create_create_view(self):
        container = Gtk.VBox(spacing=style.zoom(10))
        container.set_hexpand(True)

        try:
            create_icon = Icon(pixel_size=style.zoom(54),
                               **_brand_icon_kwargs())
            create_icon.set_halign(Gtk.Align.CENTER)
            container.pack_start(create_icon, False, False, style.zoom(4))
            create_icon.show()
        except Exception:
            logging.exception('Could not create prompt-screen icon')

        title = Gtk.Label()
        title.set_text(_('What will you make today?'))
        title.get_style_context().add_class('create-ai-hero-title')
        title.set_justify(Gtk.Justification.CENTER)
        title.set_halign(Gtk.Align.CENTER)
        container.pack_start(title, False, False, style.zoom(6))
        title.show()

        subtitle = Gtk.Label(_('Describe a learning activity and Sugar will '
                               'build it with you.'))
        subtitle.get_style_context().add_class('create-ai-builder-subtitle')
        subtitle.set_justify(Gtk.Justification.CENTER)
        subtitle.set_halign(Gtk.Align.CENTER)
        container.pack_start(subtitle, False, False, style.zoom(2))
        subtitle.show()

        prompt_box = Gtk.EventBox()
        self._prompt_box = prompt_box
        prompt_box.get_style_context().add_class('create-ai-prompt-box')
        prompt_box.set_above_child(False)
        prompt_box.set_hexpand(True)
        # Keep the composer at the wider reference-ready width from the
        # outset.  Otherwise its natural width follows the changing status
        # text and visibly jumps when an image attachment becomes ready.
        prompt_box.set_size_request(style.zoom(860), -1)
        prompt_box.set_margin_start(style.zoom(20))
        prompt_box.set_margin_end(style.zoom(20))
        prompt_box.set_halign(Gtk.Align.CENTER)
        container.pack_start(prompt_box, False, False, style.zoom(10))
        prompt_box.show()

        prompt_inner = Gtk.VBox(spacing=style.zoom(8))
        prompt_inner.set_border_width(style.zoom(9))
        prompt_box.add(prompt_inner)
        prompt_inner.show()

        prompt_scroll = Gtk.ScrolledWindow()
        prompt_scroll.set_policy(Gtk.PolicyType.NEVER,
                                 Gtk.PolicyType.AUTOMATIC)
        prompt_scroll.set_min_content_height(style.zoom(96))
        prompt_scroll.set_max_content_height(style.zoom(96))
        prompt_scroll.set_propagate_natural_height(False)
        prompt_inner.pack_start(prompt_scroll, False, False, 0)
        prompt_scroll.show()

        text = Gtk.TextView()
        self._prompt_text = text
        text.set_can_focus(True)
        text.set_editable(True)
        text.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        text.set_left_margin(style.zoom(4))
        text.set_right_margin(style.zoom(4))
        text.set_top_margin(style.zoom(6))
        text.set_bottom_margin(style.zoom(6))
        text.get_style_context().add_class('create-ai-textview')
        text.get_buffer().connect('changed',
                                  self.__prompt_buffer_changed_cb)
        text.connect('button-press-event',
                     self.__prompt_button_press_event_cb)
        text.connect('key-press-event', self.__prompt_key_press_event_cb)
        text.connect('focus-in-event',
                     lambda w, e: prompt_box.get_style_context().add_class(
                         'create-ai-prompt-box-focused'))
        text.connect('focus-out-event',
                     lambda w, e: prompt_box.get_style_context().remove_class(
                         'create-ai-prompt-box-focused'))
        text.set_size_request(-1, style.zoom(96))
        prompt_scroll.add(text)
        text.show()
        self._set_prompt_placeholder()

        divider = Gtk.EventBox()
        divider.get_style_context().add_class('create-ai-prompt-divider')
        divider.set_size_request(-1, 1)
        prompt_inner.pack_start(divider, False, False, 0)
        divider.show()

        actions = Gtk.EventBox()
        actions.get_style_context().add_class('create-ai-prompt-actions')
        actions.set_above_child(False)
        prompt_inner.pack_start(actions, False, False, 0)
        actions.show()

        bottom_row = Gtk.HBox(spacing=style.zoom(8))
        bottom_row.set_border_width(style.zoom(8))
        actions.add(bottom_row)
        bottom_row.show()

        hint_icon = Gtk.Button()
        add_icon = Icon(
            pixel_size=style.SMALL_ICON_SIZE,
            **_prompt_control_icon_kwargs('example', 'list-add'))
        add_icon.show()
        hint_icon.set_image(add_icon)
        hint_icon.get_style_context().add_class('create-ai-plus')
        hint_icon.set_valign(Gtk.Align.CENTER)
        hint_icon.set_tooltip_text(
            _('Try an example: treasure-map quest where teams solve clues '
              'and explain each step.'))
        hint_icon.connect('clicked', self.__prompt_example_clicked_cb)
        bottom_row.pack_start(hint_icon, False, False, 0)
        hint_icon.show()

        prompt_reference = ToolButton(
            tooltip=_('Add a PNG or JPEG as visual and layout guidance'))
        self._prompt_reference_button = prompt_reference
        prompt_reference.set_valign(Gtk.Align.CENTER)
        prompt_reference.get_accessible().set_name(
            _('Add reference image'))
        prompt_reference.connect(
            'clicked', self.__reference_image_clicked_cb)
        bottom_row.pack_start(prompt_reference, False, False, 0)
        prompt_reference.show()

        prompt_reference_clear = Gtk.Button.new_with_label('×')
        self._prompt_reference_clear = prompt_reference_clear
        prompt_reference_clear.set_relief(Gtk.ReliefStyle.NONE)
        prompt_reference_clear.get_style_context().add_class(
            'create-ai-prompt-reference-clear')
        prompt_reference_clear.set_valign(Gtk.Align.CENTER)
        prompt_reference_clear.set_tooltip_text(_('Remove reference image'))
        prompt_reference_clear.get_accessible().set_name(
            _('Remove reference image'))
        prompt_reference_clear.set_no_show_all(True)
        prompt_reference_clear.connect(
            'clicked', self.__reference_image_clear_cb)
        bottom_row.pack_start(prompt_reference_clear, False, False, 0)
        prompt_reference_clear.hide()
        self._update_reference_image_ui()

        enhance_chip = Gtk.Button()
        self._enhance_chip = enhance_chip
        enhance_chip.set_relief(Gtk.ReliefStyle.NONE)
        enhance_chip.get_style_context().add_class('create-ai-prompt-chip')
        enhance_chip.get_style_context().add_class(
            'create-ai-prompt-chip-active')
        enhance_content, enhance_value = self._build_chip_content(
            _('Enhance'), _('Auto'))
        enhance_chip.add(enhance_content)
        self._enhance_chip_value_label = enhance_value
        enhance_chip.set_tooltip_text(
            _('Short prompts are enhanced automatically; click to preview '
              'the enhanced brief now'))
        enhance_chip.connect('clicked', self.__enhance_button_clicked_cb)
        bottom_row.pack_start(enhance_chip, False, False, 0)
        enhance_chip.show()

        send_btn = Gtk.Button()
        self._prompt_send_button = send_btn
        send_icon = Icon(
            pixel_size=style.SMALL_ICON_SIZE,
            **_prompt_control_icon_kwargs('send', 'go-up'))
        send_icon.show()
        send_btn.set_image(send_icon)
        send_btn.get_style_context().add_class('create-ai-send')
        send_btn.set_size_request(style.zoom(36), style.zoom(36))
        send_btn.set_valign(Gtk.Align.CENTER)
        send_btn.set_tooltip_text(_('Generate the activity'))
        send_btn.connect('clicked', self.__send_button_clicked_cb)
        bottom_row.pack_end(send_btn, False, False, 0)
        send_btn.show()

        enhance_btn = Gtk.Button.new_with_label('✨ ' + _('Enhance'))
        self._enhance_button = enhance_btn
        enhance_btn.set_relief(Gtk.ReliefStyle.NONE)
        enhance_btn.get_style_context().add_class('create-ai-prompt-chip')
        enhance_btn.set_valign(Gtk.Align.CENTER)
        enhance_btn.set_tooltip_text(
            _('Expand your idea into a detailed brief you can edit'))
        enhance_btn.connect('clicked', self.__enhance_button_clicked_cb)
        # Prompt enhancement remains available through the Enhance / Auto
        # chip and still runs as part of generation.  Keep this widget alive
        # for the enhancement lifecycle, but do not show the duplicate manual
        # action in the compact composer toolbar.
        enhance_btn.set_no_show_all(True)
        bottom_row.pack_end(enhance_btn, False, False, style.zoom(6))
        enhance_btn.hide()

        thinking = Gtk.Label(_('Ready'))
        self._prompt_status_label = thinking
        thinking.get_style_context().add_class('create-ai-prompt-status')
        thinking.set_valign(Gtk.Align.CENTER)
        # Status updates continue to drive the workflow internally.  They are
        # intentionally hidden here because the selected learning-area cards
        # and the generation view already communicate the useful state.
        thinking.set_no_show_all(True)
        bottom_row.pack_end(thinking, False, False, 0)
        thinking.hide()

        code_size_combo = Gtk.ComboBoxText()
        self._code_size_combo = code_size_combo
        for size_id, size_label in (
                ('compact', _('~500 lines')),
                ('standard', _('~1000 lines')),
                ('full', _('Full output')),
        ):
            code_size_combo.append(size_id, size_label)
        code_size_combo.set_active_id(
            self._selected_options.get('code_size', 'standard'))
        code_size_combo.get_style_context().add_class(
            'create-ai-provider-combo')
        code_size_combo.set_valign(Gtk.Align.CENTER)
        code_size_combo.connect('changed', self.__code_size_combo_changed_cb)
        bottom_row.pack_end(code_size_combo, False, False, 0)
        code_size_combo.show()

        provider_selector = self._create_provider_selector()

        model_chip = Gtk.MenuButton()
        model_chip.set_relief(Gtk.ReliefStyle.NONE)
        model_chip.get_style_context().add_class('create-ai-prompt-chip')
        model_content, model_value = self._build_chip_content(
            _('Model'),
            self._get_provider_label(self._selected_options['provider']),
            caret=True)
        model_chip.add(model_content)
        self._provider_chip_value_label = model_value
        model_popover = Gtk.Popover.new(model_chip)
        model_popover.get_style_context().add_class('create-ai-popover')
        model_popover.set_position(Gtk.PositionType.BOTTOM)
        model_popover.add(provider_selector)
        model_chip.set_popover(model_popover)
        bottom_row.pack_end(model_chip, False, False, 0)
        model_chip.show()

        cards_caption = Gtk.Label(_('Select one or more learning areas...'))
        cards_caption.get_style_context().add_class(
            'create-ai-template-caption')
        cards_caption.set_halign(Gtk.Align.CENTER)
        container.pack_start(cards_caption, False, False, style.zoom(6))
        cards_caption.show()

        cards_row = Gtk.HBox(spacing=style.zoom(10))
        cards_row.set_halign(Gtk.Align.CENTER)
        container.pack_start(cards_row, False, False, 0)
        cards_row.show()

        self._option_buttons['template'] = []
        self._template_card_icons = {}
        self._template_card_buttons = {}
        fan_offsets = [0, 6, 12, 12, 6, 0]
        for index, (value, card_title, card_detail, icon_name) in \
                enumerate(self._get_learning_area_options()):
            card = self._create_template_card(value, card_title,
                                              card_detail, icon_name)
            card.set_margin_top(
                style.zoom(fan_offsets[index % len(fan_offsets)]))
            if value in self._selected_learning_areas():
                card.get_style_context().add_class(
                    'create-ai-option-card-active')
            cards_row.pack_start(card, False, False, 0)
            card.show()
        self._update_template_card_icons()

        template_hint = Gtk.Label(
            _('Learning area: logic and math activities for puzzles, '
              'patterns, and reasoning.'))
        self._template_hint = template_hint
        template_hint.get_style_context().add_class('create-ai-meta-note')
        template_hint.set_halign(Gtk.Align.CENTER)
        template_hint.set_justify(Gtk.Justification.CENTER)
        # Keep the selected learning-area description available to the
        # controller without repeating it below the already-selected cards.
        template_hint.set_no_show_all(True)
        container.pack_start(template_hint, False, False, style.zoom(2))
        template_hint.hide()

        planner_hint = Gtk.Label()
        planner_hint.get_style_context().add_class('create-ai-meta-note')
        self._planner_hint = planner_hint
        planner_hint.set_halign(Gtk.Align.CENTER)
        planner_hint.set_justify(Gtk.Justification.CENTER)
        planner_hint.set_line_wrap(True)
        planner_hint.set_max_width_chars(132)
        # Provider choice and validation remain active; this explanatory
        # footer is redundant with the model control and generation flow.
        planner_hint.set_no_show_all(True)
        container.pack_start(planner_hint, False, False, 0)
        planner_hint.hide()
        self._update_planner_hint()

        return container

    def _get_learning_area_options(self):
        return [
            ('logic_math', _('Logic & math'), _('Puzzles & patterns'),
             'insert-table'),
            ('science', _('Science'), _('Explore & measure'),
             'system-search'),
            ('language', _('Language'), _('Stories & words'),
             'edit-description'),
            ('tools_utils', _('Tools'), _('Build helpful tools'),
             'preferences-system'),
            ('games', _('Games'), _('Play loops & score'),
             'media-playback-start'),
            ('creation', _('Creation'), _('Make & express'),
             'toolbar-colors'),
        ]

    # A distinct (stroke, fill) colour per learning area so each card's
    # icon carries its own vibrant hue instead of flat grey.
    _LEARNING_AREA_COLORS = {
        'logic_math': ('#c94e32', '#fff3f0'),    # coral
        'science': ('#25786f', '#f3fffc'),       # teal
        'language': ('#256fb5', '#f4f9ff'),      # sky
        'tools_utils': ('#75489b', '#fcf8ff'),   # violet
        'games': ('#397e3d', '#f4fff4'),         # green
        'creation': ('#b87312', '#fff9ec'),      # amber
    }

    def _build_chip_content(self, caption, value, caret=False):
        box = Gtk.VBox(spacing=0)

        caption_label = Gtk.Label(caption)
        caption_label.get_style_context().add_class('create-ai-chip-caption')
        caption_label.set_xalign(0)
        box.pack_start(caption_label, False, False, 0)
        caption_label.show()

        value_row = Gtk.HBox(spacing=style.zoom(4))
        box.pack_start(value_row, False, False, 0)
        value_row.show()

        value_label = Gtk.Label(value)
        value_label.get_style_context().add_class('create-ai-chip-value')
        value_label.set_xalign(0)
        value_label.set_ellipsize(Pango.EllipsizeMode.END)
        value_label.set_max_width_chars(14)
        value_row.pack_start(value_label, False, False, 0)
        value_label.show()

        if caret:
            caret_label = Gtk.Label('▾')
            caret_label.get_style_context().add_class('create-ai-chip-caret')
            value_row.pack_start(caret_label, False, False, 0)
            caret_label.show()

        box.show()
        return box, value_label

    def _create_template_card(self, value, title, detail, icon_name):
        button = Gtk.Button()
        button.set_relief(Gtk.ReliefStyle.NONE)
        button.get_style_context().add_class('create-ai-template-card')
        button.set_size_request(style.zoom(150), style.zoom(150))
        button.connect('clicked', self.__option_card_clicked_cb,
                       'template', value)

        content = Gtk.VBox(spacing=style.zoom(4))
        content.set_border_width(style.zoom(10))
        button.add(content)
        content.show()

        # Bundle the official Sugar artwork instead of asking the desktop
        # theme for similarly named icons.  That keeps these cards visually
        # Sugar-native on GNOME, inside Sugar, and in portable builds.
        badge = Gtk.EventBox()
        badge.get_style_context().add_class('create-ai-area-badge')
        badge.get_style_context().add_class('create-ai-area-%s' % value)
        badge.set_halign(Gtk.Align.CENTER)
        badge.set_valign(Gtk.Align.CENTER)
        badge.set_size_request(style.zoom(64), style.zoom(64))
        stroke_color, fill_color = self._LEARNING_AREA_COLORS[value]
        icon = Icon(pixel_size=style.STANDARD_ICON_SIZE,
                    stroke_color=stroke_color,
                    fill_color=fill_color,
                    **_learning_area_icon_kwargs(value, icon_name))
        icon.set_halign(Gtk.Align.CENTER)
        icon.set_valign(Gtk.Align.CENTER)
        badge.add(icon)
        icon.show()
        content.pack_start(badge, True, True, 0)
        badge.show()

        title_label = Gtk.Label(title)
        title_label.get_style_context().add_class('create-ai-option-title')
        title_label.set_justify(Gtk.Justification.CENTER)
        content.pack_start(title_label, False, False, 0)
        title_label.show()

        detail_label = Gtk.Label(detail)
        detail_label.get_style_context().add_class('create-ai-option-detail')
        detail_label.set_justify(Gtk.Justification.CENTER)
        detail_label.set_line_wrap(True)
        detail_label.set_max_width_chars(16)
        content.pack_start(detail_label, False, False, 0)
        detail_label.show()

        self._template_card_icons[value] = icon
        self._template_card_buttons[value] = button
        self._option_buttons['template'].append(button)
        return button

    def _update_template_card_icons(self):
        for value, icon in self._template_card_icons.items():
            stroke_color, fill_color = self._LEARNING_AREA_COLORS[value]
            icon.props.stroke_color = stroke_color
            icon.props.fill_color = fill_color

    def _selected_learning_areas(self):
        valid = [value for value, unused_title, unused_detail, unused_icon
                 in self._get_learning_area_options()]
        selected = self._selected_options.get('learning_areas', ())
        if not isinstance(selected, (list, tuple)):
            selected = ()
        clean = []
        for value in selected:
            if value in valid and value not in clean:
                clean.append(value)
        if not clean:
            fallback = self._selected_options.get('template', 'logic_math')
            clean = [fallback if fallback in valid else 'logic_math']
        return clean

    def _set_learning_area_card_states(self):
        selected = self._selected_learning_areas()
        for value, button in self._template_card_buttons.items():
            context = button.get_style_context()
            if value in selected:
                context.add_class('create-ai-option-card-active')
            else:
                context.remove_class('create-ai-option-card-active')
        self._update_template_card_icons()

    def __enhance_button_clicked_cb(self, button):
        self._start_prompt_enhancement()

    def _start_prompt_enhancement(self):
        if self._enhance_running:
            return
        prompt = '' if self._prompt_is_placeholder else \
            self._get_prompt_text()
        if not prompt:
            self._set_enhance_chip_state(
                _('Type first'),
                _('Type your activity idea, then press Enhance'))
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(
                    _('Type your idea first, then press Enhance'))
            return

        # Use the service resolver, just like generation and guided planning.
        # It loads credentials saved in AODCredentialStore; the former direct
        # provider factory only saw environment variables and therefore made
        # Enhance fail even when the selected model was configured in the UI.
        provider = self._resolve_active_provider()
        if provider is None:
            self._set_enhance_chip_state(
                _('Needs AI'),
                _('Configure an AI provider before enhancing the prompt'))
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(
                    _('Enhance needs a configured AI provider'))
            return

        self._enhance_running = True
        self._set_enhance_chip_state(
            _('Working...'), _('Enhancing your activity idea'), False)
        if self._enhance_button is not None:
            self._enhance_button.set_sensitive(False)
        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text(
                _('Enhancing your idea...'))

        def worker():
            from llm.enhance import enhance_prompt
            spec = self._guided_spec_for_prompt(prompt)
            text, enhanced = enhance_prompt(provider, prompt, spec)
            GObject.idle_add(self.__enhance_finished_cb, text, enhanced)

        threading.Thread(target=worker, daemon=True).start()

    def __enhance_finished_cb(self, text, enhanced):
        self._enhance_running = False
        if self._enhance_chip is not None:
            self._enhance_chip.set_sensitive(True)
        if self._enhance_button is not None:
            self._enhance_button.set_sensitive(True)
        if enhanced:
            self._set_prompt_text(text)
            self._prompt_already_enhanced = True
            self._set_enhance_chip_state(
                _('Done'),
                _('Prompt enhanced. You can edit it or generate the activity.'))
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(
                    _('Enhanced — edit it if you like, then Send'))
        else:
            self._set_enhance_chip_state(
                _('Try again'),
                _('The model could not enhance the prompt; it is unchanged.'))
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(
                    _('Could not enhance right now; your prompt is '
                      'unchanged'))
        return False

    def _set_enhance_chip_state(self, value, tooltip=None, sensitive=True):
        if self._enhance_chip_value_label is not None:
            self._enhance_chip_value_label.set_text(value)
        if self._enhance_chip is not None:
            self._enhance_chip.set_sensitive(sensitive)
            if tooltip:
                self._enhance_chip.set_tooltip_text(tooltip)

    # ----- Guided generation: questions -> plan -> discuss -> build -----

    def _resolve_active_provider(self):
        """Return the AI provider generation will actually use, or None.

        Resolves through the service so stored/runtime credentials are
        honoured (same path generation takes).  Returns None when the
        effective choice is the local template, so the guided flow is
        skipped and one-shot local generation still works.
        """
        from service.service import get_service

        service = get_service()
        try:
            provider_name = self._resolve_generation_provider_name(service)
        except Exception:
            logging.exception('Could not compute provider for guided flow')
            provider_name = self._selected_options.get('provider', 'default')
        try:
            return service.resolve_provider(provider_name)
        except Exception:
            logging.exception('Could not resolve provider for guided flow')
            return None

    def _guided_spec_for_prompt(self, prompt, display_prompt=None):
        from core.spec import ActivitySpec
        from core.spec import name_from_prompt

        age_band_map = {
            'primary': 'ages 6-9',
            'middle': 'ages 10-13',
            'senior': 'ages 14+',
            'all': 'all',
        }
        age_band = age_band_map.get(
            self._selected_options.get('age_band', 'all'), 'all')
        learning_areas = self._selected_learning_areas()
        return ActivitySpec(
            name=name_from_prompt(display_prompt or prompt),
            prompt=prompt,
            category=learning_areas[0],
            categories=tuple(learning_areas),
            license_id=self._get_selected_license()['spdx'],
            code_size=self._selected_options.get('code_size', 'standard'),
            age_band=age_band,
        )

    def _create_guided_page(self):
        """Themed questionnaire/plan page hosted in the studio preview."""
        page = Gtk.VBox(spacing=style.zoom(9))

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_propagate_natural_height(True)
        scroller.set_max_content_height(style.zoom(680))

        frame = Gtk.EventBox()
        frame.get_style_context().add_class('create-ai-preview-frame')

        # Fill the card width and align to the top, like the real preview.
        align = Gtk.Alignment(xalign=0.5, yalign=0.0, xscale=1, yscale=0)
        align.set_padding(style.zoom(14), style.zoom(14),
                          style.zoom(14), style.zoom(14))
        body = Gtk.VBox(spacing=style.zoom(16))
        body.set_border_width(style.zoom(18))
        body.set_hexpand(True)
        body.set_halign(Gtk.Align.FILL)
        self._guided_body = body
        align.add(body)
        frame.add(align)
        scroller.add(frame)
        page.pack_start(scroller, True, True, 0)

        status = Gtk.Label('')
        status.set_halign(Gtk.Align.START)
        status.get_style_context().add_class('create-ai-meta-note')
        self._guided_status_label = status
        page.pack_start(status, False, False, 0)

        self._guided_view = page
        page.show_all()
        return page

    def __content_stack_child_changed_cb(self, *args):
        self._apply_content_fill()

    def _apply_content_fill(self):
        """Fill vertically on the studio; centre the shorter screens."""
        if self._content_alignment is None:
            return
        if self._stack.get_visible_child_name() == 'studio':
            self._content_alignment.set(0.5, 0.0, 1.0, 1.0)
        else:
            self._content_alignment.set(0.5, 0.46, 1.0, 0.0)

    def _enter_guided_studio(self):
        """Show the guided page inside the studio preview column."""
        self._stack.set_visible_child_name('studio')
        if self._studio_mode_stack is not None:
            self._studio_mode_stack.set_visible_child_name('guided')
        # Switching from the create page gives the nested pane a sequence of
        # progressively larger allocations. Keep a closed sidebar pinned to
        # the current right edge during that transition so it cannot flash
        # while the question worker is running.
        self._enforce_closed_sidebar_position()
        GObject.idle_add(self._enforce_closed_sidebar_position)
        self._set_studio_tabs_locked(True)

    def _set_studio_tabs_locked(self, locked):
        """Lock the Preview/Review/Versions tabs during the guided flow so
        the questionnaire cannot be navigated away from mid-answer."""
        sensitive = not locked
        for widget in (self._studio_preview_tab, self._studio_review_tab,
                       self._studio_versions_tab):
            if widget is not None:
                widget.set_sensitive(sensitive)
        for pill in self._studio_action_pills:
            pill.set_sensitive(sensitive)
        if self._sidebar_toggle_button is not None:
            self._sidebar_toggle_button.set_sensitive(
                sensitive and self._generation_result is not None and
                not self._has_active_generation_job())

    def _clear_guided_body(self):
        if self._guided_body is None:
            return
        # Destroy (not just remove) so any running tick animations stop.
        for child in self._guided_body.get_children():
            child.destroy()

    def _show_guided_message(self, message):
        """Animated 'thinking' state — a pulsing Sugar XO plus shimmer text,
        matching the look of the generation screen."""
        self._clear_guided_body()

        outer = Gtk.VBox(spacing=style.zoom(12))
        outer.set_halign(Gtk.Align.CENTER)
        outer.set_valign(Gtk.Align.CENTER)
        outer.set_margin_top(style.zoom(50))
        outer.set_margin_bottom(style.zoom(40))

        try:
            icon = CanvasIcon(icon_name='computer-xo',
                              pixel_size=style.zoom(120))
            xo_color = self._home_icon_color()
            if xo_color is not None:
                icon.props.xo_color = xo_color
            icon.set_halign(Gtk.Align.CENTER)
            outer.pack_start(icon, False, False, 0)
            icon.add_tick_callback(self._guided_pulse_tick)
        except Exception:
            logging.exception('Could not build guided thinking icon')

        title = Gtk.Label(message)
        title.get_style_context().add_class('create-ai-guided-title')
        title.set_justify(Gtk.Justification.CENTER)
        outer.pack_start(title, False, False, 0)

        fun = Gtk.Label(self._generation_fun_messages()[0])
        fun.get_style_context().add_class('create-ai-generation-fun')
        fun.set_justify(Gtk.Justification.CENTER)
        fun.set_line_wrap(True)
        fun.set_max_width_chars(60)
        outer.pack_start(fun, False, False, 0)
        fun.add_tick_callback(self._guided_shimmer_tick)

        self._guided_body.pack_start(outer, True, True, 0)
        self._guided_body.show_all()

    def _guided_pulse_tick(self, widget, frame_clock):
        t = frame_clock.get_frame_time() / 1000000.0
        wave = 0.5 + 0.5 * math.sin(t * 2.3)
        widget.set_opacity(0.6 + 0.4 * wave)
        return GLib.SOURCE_CONTINUE

    def _guided_shimmer_tick(self, widget, frame_clock):
        t = frame_clock.get_frame_time() / 1000000.0
        wave = 0.5 + 0.5 * math.sin(t * 3.1)
        widget.set_opacity(0.4 + 0.6 * wave)
        return GLib.SOURCE_CONTINUE

    def _begin_guided_generation(self, prompt, display_prompt=None):
        if self._guided_running:
            return
        display_prompt = display_prompt or prompt
        try:
            provider = self._resolve_active_provider()
            spec = None
            if provider is not None:
                spec = self._guided_spec_for_prompt(prompt, display_prompt)
        except Exception:
            logging.exception(
                'Guided generation setup failed; using direct flow')
            provider = None
        if provider is None or spec is None:
            # No AI provider configured (or setup failed) — fall back to
            # the direct one-shot flow so local-template generation works.
            logging.warning(
                'Guided flow skipped (no AI provider); direct generation')
            self._submit_generation_from_prompt(
                prompt,
                chat_prompt=display_prompt,
                display_prompt=display_prompt,
            )
            return
        self._guided_state = {
            'prompt': prompt,
            'display_prompt': display_prompt,
            'spec': spec,
            'provider': provider,
            'questions': [],
            'answers': {},
            'answers_text': '',
            'answer_widgets': {},
            'plan_text': '',
            'discussion': [],
            'auto_enhanced': False,
        }
        self._guided_running = True
        from llm.enhance import needs_enhancement
        auto_enhance = (
            self._selected_options.get('enhance', 'on') == 'on' and
            not self._prompt_already_enhanced and
            needs_enhancement(prompt)
        )
        self._guided_state['auto_enhanced'] = \
            self._prompt_already_enhanced
        self._show_guided_message(
            _('Enhancing your idea…') if auto_enhance else
            _('Thinking about a few good questions…'))
        self._enter_guided_studio()

        def worker():
            from dataclasses import replace
            from llm.clarify import generate_questions
            guided_prompt = prompt
            guided_spec = spec
            was_enhanced = False
            if auto_enhance:
                from llm.enhance import enhance_prompt
                guided_prompt, was_enhanced = enhance_prompt(
                    provider, prompt, spec)
                if was_enhanced:
                    guided_spec = replace(spec, prompt=guided_prompt)
                    GObject.idle_add(
                        self._show_guided_message,
                        _('Enhanced — checking whether anything important '
                          'is still unclear…'))
            questions = generate_questions(provider, guided_spec)
            GObject.idle_add(
                self._guided_questions_ready,
                questions,
                guided_prompt if was_enhanced else '',
                guided_spec if was_enhanced else None,
            )

        threading.Thread(target=worker, daemon=True).start()

    def _guided_questions_ready(self, questions, enhanced_prompt='',
                                enhanced_spec=None):
        self._guided_running = False
        state = self._guided_state
        if not state:
            return False
        if enhanced_prompt and enhanced_spec is not None:
            # Keep the learner-facing chat message untouched, but use the
            # enhanced brief for every downstream AI call and for generation.
            state['prompt'] = enhanced_prompt
            state['spec'] = enhanced_spec
            state['auto_enhanced'] = True
            self._set_prompt_text(enhanced_prompt)
            self._prompt_already_enhanced = True
            self._set_enhance_chip_state(
                _('Done'),
                _('Prompt was enhanced automatically and sent to the AI.'))
        state['questions'] = questions
        try:
            if questions:
                self._show_questions_page(questions)
            else:
                self._commit_guided_and_build()
        except Exception:
            logging.exception('Guided questions render failed; building')
            prompt = state.get('prompt', '')
            display_prompt = state.get('display_prompt', prompt)
            self._guided_state = None
            self._set_studio_tabs_locked(False)
            self._submit_generation_from_prompt(
                prompt,
                chat_prompt=display_prompt,
                display_prompt=display_prompt,
            )
        return False

    def _show_questions_page(self, questions):
        self._clear_guided_body()
        state = self._guided_state
        getters = {}

        header = Gtk.HBox(spacing=style.zoom(12))
        header.set_hexpand(True)

        heading = Gtk.VBox(spacing=style.zoom(4))
        heading.set_hexpand(True)
        header.pack_start(heading, True, True, 0)

        title = Gtk.Label(_('Shape your activity'))
        title.get_style_context().add_class('create-ai-guided-title')
        title.set_halign(Gtk.Align.START)
        title.set_xalign(0)
        heading.pack_start(title, False, False, 0)

        count = Gtk.Label(
            _('%d questions · about 1 minute') % len(questions))
        count.get_style_context().add_class('create-ai-guided-count')
        count.set_valign(Gtk.Align.CENTER)
        header.pack_end(count, False, False, 0)

        self._guided_body.pack_start(header, False, False, 0)

        for index, question in enumerate(questions):
            getters[question['id']] = self._render_question(question, index)

        footer = Gtk.HBox(spacing=style.zoom(8))
        footer.get_style_context().add_class('create-ai-guided-footer')
        footer.set_margin_top(style.zoom(4))

        footer_note = Gtk.Label(
            _('You can skip any question or add your own answer.'))
        footer_note.get_style_context().add_class(
            'create-ai-guided-footer-note')
        footer_note.set_xalign(0)
        footer.pack_start(footer_note, True, True, 0)

        footer_actions = Gtk.HBox(spacing=style.zoom(8))
        footer.pack_end(footer_actions, False, False, 0)

        skip = Gtk.Button(label=_('Skip questions'))
        skip.get_style_context().add_class('create-ai-guided-skip')
        skip.connect('clicked', self.__guided_skip_clicked_cb)
        footer_actions.pack_start(skip, False, False, 0)

        cont = Gtk.Button(label=_('Continue →'))
        cont.get_style_context().add_class('create-ai-studio-primary')
        cont.set_size_request(style.zoom(132), style.zoom(40))
        cont.connect('clicked', self.__guided_continue_clicked_cb)
        footer_actions.pack_start(cont, False, False, 0)
        self._guided_body.pack_start(footer, False, False, 0)

        state['answer_widgets'] = getters
        self._guided_body.show_all()
        if self._guided_status_label is not None:
            self._guided_status_label.set_text('')

    def _add_other_entry(self, box):
        """Add an 'Other…' write-in field to a choice question."""
        entry = Gtk.Entry()
        entry.set_placeholder_text(_('Something else (optional)…'))
        entry.get_style_context().add_class('create-ai-guided-entry')
        entry.set_halign(Gtk.Align.START)
        entry.set_size_request(style.zoom(360), style.zoom(38))
        box.pack_start(entry, False, False, 0)
        return entry

    def _make_guided_chip(self, label):
        chip = Gtk.ToggleButton(label=label)
        chip._guided_value = label
        chip.set_relief(Gtk.ReliefStyle.NONE)
        chip.get_style_context().add_class('create-ai-guided-chip')
        chip_label = chip.get_child()
        if isinstance(chip_label, Gtk.Label):
            chip_label.set_line_wrap(True)
            chip_label.set_max_width_chars(34)
            chip_label.set_justify(Gtk.Justification.CENTER)
        return chip

    def _sync_guided_chip(self, chip):
        ctx = chip.get_style_context()
        if chip.get_active():
            ctx.add_class('create-ai-guided-chip-active')
            chip.set_label('✓ %s' % chip._guided_value)
        else:
            ctx.remove_class('create-ai-guided-chip-active')
            chip.set_label(chip._guided_value)

    def __guided_multi_chip_toggled_cb(self, chip):
        self._sync_guided_chip(chip)

    def __guided_single_chip_toggled_cb(self, chip, siblings, guard):
        if guard.get('busy'):
            return
        if chip.get_active():
            guard['busy'] = True
            for other in siblings:
                if other is not chip and other.get_active():
                    other.set_active(False)
            guard['busy'] = False
        for sibling in siblings:
            self._sync_guided_chip(sibling)

    def _new_guided_flowbox(self):
        flow = Gtk.FlowBox()
        flow.set_selection_mode(Gtk.SelectionMode.NONE)
        # Three columns prevent long model-generated choices from becoming
        # cramped single-line pills on wide screens; FlowBox still reduces
        # the column count responsively when the preview is narrower.
        flow.set_max_children_per_line(3)
        flow.set_min_children_per_line(1)
        flow.set_column_spacing(style.zoom(6))
        flow.set_row_spacing(style.zoom(6))
        flow.set_homogeneous(False)
        flow.set_halign(Gtk.Align.FILL)
        flow.set_hexpand(True)
        return flow

    def _render_question(self, question, index=0):
        card = Gtk.VBox(spacing=style.zoom(11))
        card.get_style_context().add_class('create-ai-guided-card')

        question_header = Gtk.HBox(spacing=style.zoom(10))
        question_header.set_hexpand(True)

        number = Gtk.Label(str(index + 1))
        number.get_style_context().add_class('create-ai-guided-number')
        number.set_halign(Gtk.Align.CENTER)
        number.set_valign(Gtk.Align.START)
        question_header.pack_start(number, False, False, 0)

        label = Gtk.Label(question['label'])
        label.get_style_context().add_class('create-ai-guided-question')
        label.set_halign(Gtk.Align.START)
        label.set_line_wrap(True)
        label.set_xalign(0)
        label.set_hexpand(True)
        question_header.pack_start(label, True, True, 0)

        qtype = question.get('type', 'text')
        options = question.get('options', [])
        type_labels = {
            'single': _('Choose one'),
            'multi': _('Choose any'),
            'text': _('Optional'),
        }
        type_hint = Gtk.Label(type_labels.get(qtype, _('Optional')))
        type_hint.get_style_context().add_class('create-ai-guided-type')
        type_hint.set_valign(Gtk.Align.START)
        question_header.pack_end(type_hint, False, False, 0)
        card.pack_start(question_header, False, False, 0)

        if qtype == 'single' and options:
            flow = self._new_guided_flowbox()
            chips = []
            guard = {'busy': False}
            for option in options:
                chip = self._make_guided_chip(option)
                chip.connect('toggled',
                             self.__guided_single_chip_toggled_cb,
                             chips, guard)
                chips.append(chip)
                flow.add(chip)
            card.pack_start(flow, False, False, 0)
            other = self._add_other_entry(card)
            self._guided_body.pack_start(card, False, False, 0)

            def getter(chips=chips, other=other):
                typed = other.get_text().strip()
                if typed:
                    return typed
                for chip in chips:
                    if chip.get_active():
                        return chip._guided_value
                return ''
            return getter

        if qtype == 'multi' and options:
            flow = self._new_guided_flowbox()
            chips = []
            for option in options:
                chip = self._make_guided_chip(option)
                chip.connect('toggled',
                             self.__guided_multi_chip_toggled_cb)
                chips.append(chip)
                flow.add(chip)
            card.pack_start(flow, False, False, 0)
            other = self._add_other_entry(card)
            self._guided_body.pack_start(card, False, False, 0)

            def getter(chips=chips, other=other):
                values = [chip._guided_value for chip in chips
                          if chip.get_active()]
                typed = other.get_text().strip()
                if typed:
                    values.append(typed)
                return values
            return getter

        entry = Gtk.Entry()
        entry.set_placeholder_text(
            _('Add details, preferences, or anything I should preserve…'))
        entry.get_style_context().add_class('create-ai-guided-entry')
        entry.set_hexpand(True)
        card.pack_start(entry, False, False, 0)
        self._guided_body.pack_start(card, False, False, 0)

        def getter(entry=entry):
            return entry.get_text().strip()
        return getter

    def __guided_continue_clicked_cb(self, button):
        self._collect_guided_answers()
        self._commit_guided_and_build()

    def __guided_skip_clicked_cb(self, button):
        if self._guided_state is not None:
            self._guided_state['answers'] = {}
        self._commit_guided_and_build()

    def _commit_guided_and_build(self):
        """Fold the answers into the prompt and start building directly —
        no separate plan-review step."""
        state = self._guided_state
        if not state:
            return
        from llm.clarify import format_answers
        state['answers_text'] = format_answers(
            state.get('questions', []), state.get('answers', {}))
        self._start_guided_build()

    def _collect_guided_answers(self):
        state = self._guided_state
        if not state:
            return
        answers = {}
        for qid, getter in state.get('answer_widgets', {}).items():
            try:
                answers[qid] = getter()
            except Exception:
                logging.exception(
                    'Could not read guided answer for %r', qid)
                answers[qid] = ''
        state['answers'] = answers

    def _begin_plan_phase(self):
        state = self._guided_state
        if not state or self._guided_running:
            return
        from llm.clarify import format_answers

        answers_text = format_answers(
            state['questions'], state.get('answers', {}))
        state['answers_text'] = answers_text
        discussion = '\n'.join(state['discussion']) \
            if state['discussion'] else ''
        provider = state['provider']
        spec = state['spec']

        self._show_plan_page()
        self._guided_running = True

        def stream_cb(partial):
            GObject.idle_add(self._plan_stream_update, partial)

        def worker():
            from llm.clarify import generate_plan_proposal
            plan = generate_plan_proposal(
                provider, spec, answers_text, discussion,
                stream_callback=stream_cb)
            GObject.idle_add(self._plan_ready, plan)

        threading.Thread(target=worker, daemon=True).start()

    def _show_plan_page(self):
        self._clear_guided_body()
        state = self._guided_state

        title = Gtk.Label(_("Here's the plan"))
        title.get_style_context().add_class('create-ai-guided-title')
        title.set_halign(Gtk.Align.START)
        title.set_xalign(0)
        self._guided_body.pack_start(title, False, False, 0)

        plan_card = Gtk.EventBox()
        plan_card.get_style_context().add_class('create-ai-guided-card')
        plan_card_box = Gtk.VBox(spacing=style.zoom(8))
        plan_card.add(plan_card_box)

        # A small pulsing XO + shimmer line while the model drafts.
        state['plan_drafting'] = True
        drafting = Gtk.HBox(spacing=style.zoom(10))
        try:
            icon = CanvasIcon(icon_name='computer-xo',
                              pixel_size=style.zoom(42))
            xo_color = self._home_icon_color()
            if xo_color is not None:
                icon.props.xo_color = xo_color
            drafting.pack_start(icon, False, False, 0)
            icon.add_tick_callback(self._guided_pulse_tick)
        except Exception:
            logging.exception('Could not build drafting icon')
        drafting_label = Gtk.Label(_('Drafting a plan…'))
        drafting_label.get_style_context().add_class(
            'create-ai-generation-fun')
        drafting.pack_start(drafting_label, False, False, 0)
        drafting_label.add_tick_callback(self._guided_shimmer_tick)
        state['drafting_box'] = drafting
        plan_card_box.pack_start(drafting, False, False, 0)

        plan_label = Gtk.Label('')
        plan_label.set_halign(Gtk.Align.FILL)
        plan_label.set_xalign(0.0)
        plan_label.set_yalign(0.0)
        plan_label.set_line_wrap(True)
        plan_label.set_selectable(True)
        plan_label.set_hexpand(True)
        plan_label.set_no_show_all(True)
        state['plan_label'] = plan_label
        plan_card_box.pack_start(plan_label, True, True, 0)
        self._guided_body.pack_start(plan_card, True, True, 0)

        adjust_row = Gtk.HBox(spacing=style.zoom(6))
        adjust_row.set_margin_top(style.zoom(10))
        adjust_row.set_no_show_all(True)
        entry = Gtk.Entry()
        entry.set_placeholder_text(
            _('Ask for a change, e.g. "add a timer"'))
        entry.get_style_context().add_class('create-ai-guided-entry')
        entry.connect('activate', self.__guided_adjust_activate_cb)
        state['adjust_entry'] = entry
        adjust_row.pack_start(entry, True, True, 0)
        entry.show()
        send_change = Gtk.Button(label=_('Send'))
        send_change.connect('clicked', self.__guided_adjust_clicked_cb)
        state['adjust_button'] = send_change
        adjust_row.pack_start(send_change, False, False, 0)
        send_change.show()
        state['adjust_row'] = adjust_row
        self._guided_body.pack_start(adjust_row, False, False, 0)

        footer = Gtk.HBox(spacing=style.zoom(8))
        footer.set_margin_top(style.zoom(6))
        back = Gtk.Button(label=_('Back'))
        back.connect('clicked', self.__guided_back_clicked_cb)
        footer.pack_start(back, False, False, 0)
        build = Gtk.Button(label=_('Build it'))
        build.get_style_context().add_class('create-ai-studio-primary')
        build.set_no_show_all(True)
        build.connect('clicked', self.__guided_build_clicked_cb)
        state['build_button'] = build
        footer.pack_end(build, False, False, 0)
        self._guided_body.pack_start(footer, False, False, 0)

        self._guided_body.show_all()

    def _reveal_plan_content(self):
        state = self._guided_state
        if not state:
            return
        state['plan_drafting'] = False
        drafting = state.get('drafting_box')
        if drafting is not None:
            drafting.hide()
        label = state.get('plan_label')
        if label is not None:
            label.show()

    def _plan_stream_update(self, partial):
        state = self._guided_state
        if not state or 'plan_label' not in state:
            return False
        text = (partial or '').strip()
        if not text:
            return False
        self._reveal_plan_content()
        state['plan_label'].set_opacity(1.0)
        state['plan_label'].set_text(text)
        return False

    def _plan_ready(self, plan):
        self._guided_running = False
        state = self._guided_state
        if not state:
            return False
        state['plan_text'] = plan
        self._reveal_plan_content()
        label = state.get('plan_label')
        if label is not None:
            try:
                label.set_markup(self._plan_to_markup(plan))
            except Exception:
                label.set_text(plan)
            self._fade_in_widget(label)
        adjust_row = state.get('adjust_row')
        if adjust_row is not None:
            adjust_row.show()
            self._fade_in_widget(adjust_row)
        build = state.get('build_button')
        if build is not None:
            build.show()
            self._fade_in_widget(build)
        return False

    def _plan_to_markup(self, plan):
        """Render the light markdown plan as Pango markup: bold headings,
        real bullets, and a dropped 'reply with…' footer."""
        lines = []
        for raw in (plan or '').splitlines():
            if raw.strip().lower().startswith('reply with any changes'):
                continue
            esc = GLib.markup_escape_text(raw)
            esc = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', esc)
            esc = re.sub(r'^(\s*)[-*]\s+', r'\1•  ', esc)
            lines.append(esc)
        markup = '\n'.join(lines).strip('\n')
        # Collapse runs of blank lines to a single gap.
        markup = re.sub(r'\n{3,}', '\n\n', markup)
        return markup

    def _fade_in_widget(self, widget):
        clock = {'t0': None}

        def tick(target, frame_clock):
            now = frame_clock.get_frame_time() / 1000000.0
            if clock['t0'] is None:
                clock['t0'] = now
            progress = min(1.0, (now - clock['t0']) / 0.35)
            target.set_opacity(progress)
            return GLib.SOURCE_CONTINUE if progress < 1.0 \
                else GLib.SOURCE_REMOVE

        widget.set_opacity(0.0)
        widget.add_tick_callback(tick)

    def __guided_adjust_activate_cb(self, entry):
        self._submit_guided_adjustment()

    def __guided_adjust_clicked_cb(self, button):
        self._submit_guided_adjustment()

    def _submit_guided_adjustment(self):
        state = self._guided_state
        if not state or self._guided_running:
            return
        entry = state.get('adjust_entry')
        if entry is None:
            return
        text = entry.get_text().strip()
        if not text:
            return
        entry.set_text('')
        if text.lower() in ('build it', 'build', 'looks good', 'go',
                            'lets do this', "let's do this"):
            self._start_guided_build()
            return
        state['discussion'].append('User: %s' % text)
        self._begin_plan_phase()

    def __guided_back_clicked_cb(self, button):
        questions = self._guided_state.get('questions') \
            if self._guided_state else None
        if questions:
            self._show_questions_page(questions)
        else:
            self._exit_guided()

    def _exit_guided(self):
        self._guided_state = None
        self._guided_running = False
        self._set_studio_tabs_locked(False)
        self._stack.set_visible_child_name('create')

    def __guided_build_clicked_cb(self, button):
        self._start_guided_build()

    def _start_guided_build(self):
        state = self._guided_state
        if not state:
            return
        from llm.clarify import build_activity_prompt

        enriched = build_activity_prompt(
            state['prompt'],
            state.get('answers_text', ''),
            state.get('plan_text', ''))
        original = state.get('display_prompt', state['prompt'])
        self._guided_state = None
        self._guided_running = False
        self._set_studio_tabs_locked(False)
        self._submit_generation_from_prompt(
            enriched,
            chat_prompt=original,
            display_prompt=original,
            already_enhanced=bool(state.get('auto_enhanced')),
        )

    def _create_provider_selector(self):
        selector = Gtk.VBox(spacing=style.zoom(9))
        selector.set_border_width(style.zoom(14))
        selector.set_size_request(style.zoom(340), -1)

        heading = Gtk.Label(_('AI model'))
        heading.get_style_context().add_class('create-ai-provider-heading')
        heading.set_xalign(0)
        selector.pack_start(heading, False, False, 0)
        heading.show()

        subtitle = Gtk.Label(
            _('Choose who generates your activity. API keys stay private '
              'in your Sugar profile.'))
        subtitle.get_style_context().add_class('create-ai-meta-note')
        subtitle.set_xalign(0)
        subtitle.set_line_wrap(True)
        subtitle.set_max_width_chars(46)
        selector.pack_start(subtitle, False, False, 0)
        subtitle.show()

        combo = Gtk.ComboBoxText()
        self._provider_combo = combo
        for provider_name, label in self._get_provider_options():
            combo.append(provider_name, label)
        initial_provider = self._initial_provider_option()
        self._selected_options['provider'] = initial_provider
        combo.set_active_id(initial_provider)
        combo.set_size_request(-1, style.zoom(40))
        combo.get_style_context().add_class('create-ai-provider-combo')
        combo.connect('changed', self.__provider_combo_changed_cb)
        selector.pack_start(combo, False, False, 0)
        combo.show()

        # Servers the learner runs are set up by address and model name.
        self._provider_endpoint_entry = self._create_provider_field(
            selector, _('Server address'))
        self._provider_model_entry = self._create_provider_field(
            selector, _('Model name'))

        key_row = Gtk.HBox(spacing=style.zoom(6))
        self._provider_key_row = key_row
        selector.pack_start(key_row, False, False, 0)
        key_row.show()

        key_entry = Gtk.Entry()
        self._provider_key_entry = key_entry
        key_entry.set_visibility(False)
        key_entry.set_invisible_char('*')
        key_entry.set_input_purpose(Gtk.InputPurpose.PASSWORD)
        key_entry.set_placeholder_text(_('Paste your API key here'))
        key_entry.set_tooltip_text(
            _('Keys stay in your Sugar profile and are never added to '
              'generated activities.'))
        key_entry.set_size_request(-1, style.zoom(40))
        key_entry.get_style_context().add_class('create-ai-provider-entry')
        key_entry.connect('key-press-event',
                          self.__provider_key_entry_key_press_event_cb)
        key_entry.connect('paste-clipboard',
                          self.__provider_key_entry_paste_clipboard_cb)
        key_row.pack_start(key_entry, True, True, 0)
        key_entry.show()

        paste_button = Gtk.Button.new_with_label(_('Paste'))
        self._provider_paste_button = paste_button
        paste_button.set_size_request(style.zoom(72), style.zoom(40))
        paste_button.get_style_context().add_class(
            'create-ai-provider-button')
        paste_button.connect('clicked', self.__provider_paste_clicked_cb)
        key_row.pack_start(paste_button, False, False, 0)
        paste_button.show()

        action_row = Gtk.HBox(spacing=style.zoom(6))
        selector.pack_start(action_row, False, False, 0)
        action_row.show()

        remove_button = Gtk.Button.new_with_label(_('Remove key'))
        self._provider_remove_button = remove_button
        remove_button.set_size_request(style.zoom(104), style.zoom(40))
        remove_button.get_style_context().add_class(
            'create-ai-provider-button')
        remove_button.connect('clicked', self.__provider_remove_clicked_cb)
        action_row.pack_start(remove_button, False, False, 0)
        remove_button.show()

        apply_button = Gtk.Button.new_with_label(_('Save key'))
        self._provider_apply_button = apply_button
        apply_button.set_size_request(style.zoom(104), style.zoom(40))
        apply_button.get_style_context().add_class(
            'create-ai-provider-primary')
        apply_button.connect('clicked', self.__provider_apply_clicked_cb)
        action_row.pack_end(apply_button, False, False, 0)
        apply_button.show()

        # model_switch_row (opencode-go specific)
        model_switch_row = Gtk.HBox(spacing=style.zoom(6))
        self._provider_model_switch_row = model_switch_row
        model_switch_row.set_halign(Gtk.Align.CENTER)
        selector.pack_start(model_switch_row, False, False, 0)

        for label, model in (
                (_('Kimi K2.6'), 'kimi-k2.6'),
                (_('Kimi K2.7 Code'), 'kimi-k2.7-code')):
            model_button = Gtk.Button.new_with_label(label)
            model_button.get_style_context().add_class(
                'create-ai-provider-button')
            model_button.connect(
                'clicked', self.__provider_model_switch_clicked_cb, model)
            model_switch_row.pack_start(model_button, False, False, 0)
            model_button.show()
        model_switch_row.hide()

        status = Gtk.Label(_('Ready'))
        self._provider_status_label = status
        status.get_style_context().add_class('create-ai-provider-status')
        status.set_xalign(0)
        status.set_line_wrap(True)
        status.set_max_width_chars(46)
        selector.pack_start(status, False, False, 0)
        status.show()

        self._update_provider_controls()
        selector.show()
        return selector

    def _create_provider_field(self, selector, label_text):
        """Add a labelled text field and return its entry."""
        field = Gtk.VBox(spacing=style.zoom(3))
        selector.pack_start(field, False, False, 0)

        label = Gtk.Label(label_text)
        label.get_style_context().add_class('create-ai-meta-note')
        label.set_xalign(0)
        field.pack_start(label, False, False, 0)
        label.show()

        entry = Gtk.Entry()
        label.set_mnemonic_widget(entry)
        entry.set_size_request(-1, style.zoom(40))
        entry.get_style_context().add_class('create-ai-provider-entry')
        entry.connect('activate', self.__provider_apply_clicked_cb)
        field.pack_start(entry, False, False, 0)
        entry.show()
        return entry

    def _get_provider_options(self):
        return [
            ('default', _('Automatic')),
            ('freemodel', _('FreeModel')),
            ('openrouter', _('OpenRouter')),
            ('gemini', _('Gemini')),
            ('openai', _('OpenAI')),
            ('deepseek', _('DeepSeek')),
            ('qwen', _('Qwen')),
            ('moonshot', _('Moonshot')),
            ('opencode', _('OpenCode Zen')),
            ('opencode-go', _('OpenCode Go')),
            ('claude', _('Claude')),
            ('sugar-ai', _('Sugar-AI')),
            ('ollama', _('Ollama')),
            ('local-server', _('Local server')),
        ]

    def _get_provider_label(self, provider_name):
        labels = dict(self._get_provider_options())
        return labels.get(provider_name, provider_name)

    def _initial_provider_option(self):
        try:
            from service.service import get_service

            provider_name = get_service().preferred_provider_name()
        except Exception:
            logging.exception('Could not read preferred AOD provider')
            return 'default'

        options = dict(self._get_provider_options())
        if provider_name in options and provider_name != 'local-template':
            return provider_name
        return 'default'

    def _get_license_options(self):
        return [
            {
                'value': 'mit',
                'label': _('MIT'),
                'card_detail': _('Simple\npermissive'),
                'spdx': 'MIT',
                'description': _('Short permissive license'),
            },
            {
                'value': 'gplv3_plus',
                'label': _('GPLv3+'),
                'card_detail': _('Sugar\nshare-alike'),
                'spdx': 'GPL-3.0-or-later',
                'description': _('Share-alike default for Sugar activities'),
            },
            {
                'value': 'apache_2',
                'label': _('Apache'),
                'card_detail': _('Patent\ngrant'),
                'spdx': 'Apache-2.0',
                'description': _('Permissive license with patent grant'),
            },
            {
                'value': 'agplv3',
                'label': _('AGPLv3'),
                'card_detail': _('Network\nshare-alike'),
                'spdx': 'AGPL-3.0-or-later',
                'description': _('Network share-alike license'),
            },
            {
                'value': 'lgplv3',
                'label': _('LGPLv3'),
                'card_detail': _('Library\nshare-alike'),
                'spdx': 'LGPL-3.0-or-later',
                'description': _('Library-focused copyleft license'),
            },
            {
                'value': 'mpl_2',
                'label': _('MPL-2.0'),
                'card_detail': _('File-level\nshare-alike'),
                'spdx': 'MPL-2.0',
                'description': _('File-level copyleft license'),
            },
            {
                'value': 'bsd_3',
                'label': _('BSD-3'),
                'card_detail': _('Permissive\nattribution'),
                'spdx': 'BSD-3-Clause',
                'description': _('Permissive license with attribution'),
            },
        ]

    def _get_selected_license(self):
        selected = self._selected_options.get('license', 'mit')
        for option in self._get_license_options():
            if option['value'] == selected:
                return option
        return self._get_license_options()[0]

    def _create_option_card(self, group_name, value, title, detail,
                            card_width=142, card_height=76,
                            detail_width=15):
        button = Gtk.Button()
        button.set_relief(Gtk.ReliefStyle.NONE)
        button.get_style_context().add_class('create-ai-option-card')
        button.set_size_request(style.zoom(card_width),
                                style.zoom(card_height))
        button.connect('clicked', self.__option_card_clicked_cb,
                       group_name, value)

        content = Gtk.VBox(spacing=style.zoom(2))
        content.set_border_width(style.zoom(7))
        button.add(content)
        content.show()

        title_label = Gtk.Label(title)
        title_label.get_style_context().add_class('create-ai-option-title')
        title_label.set_justify(Gtk.Justification.CENTER)
        title_label.set_line_wrap(True)
        title_label.set_max_width_chars(detail_width)
        content.pack_start(title_label, False, False, 0)
        title_label.show()

        detail_label = Gtk.Label(detail)
        detail_label.get_style_context().add_class('create-ai-option-detail')
        detail_label.set_justify(Gtk.Justification.CENTER)
        detail_label.set_line_wrap(True)
        detail_label.set_max_width_chars(detail_width)
        content.pack_start(detail_label, True, True, 0)
        detail_label.show()

        self._option_buttons[group_name].append(button)
        return button

    def _create_studio_view(self):
        workspace = Gtk.EventBox()
        workspace.get_style_context().add_class('create-ai-studio-workspace')
        workspace.set_margin_top(style.zoom(6))

        studio = Gtk.VBox(spacing=style.zoom(12))
        studio.set_border_width(style.zoom(12))
        workspace.add(studio)
        studio.show()

        # One draggable split keeps chat beside the preview. Activity Tools
        # is a temporary overlay on the preview, not a third resizable pane.
        body = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        body.get_style_context().add_class('create-ai-studio-body')
        self._body_paned = body
        studio.pack_start(body, True, True, 0)
        body.show()

        # shrink=False keeps the side panes from ever being dragged
        # narrower than their content — so text reflows within range
        # instead of being clipped. The preview absorbs the slack.
        self._studio_left_panel = self._create_studio_left_panel()
        body.pack1(self._studio_left_panel, False, False)

        tools_overlay = Gtk.Overlay()
        self._activity_tools_overlay = tools_overlay
        body.pack2(tools_overlay, True, False)
        tools_overlay.show()

        # Keep a full-width preview as the base layer. Activity Tools is an
        # overlay drawer, so opening it never squeezes the generated activity
        # into an unusable strip on a narrow display.
        inner = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self._inner_paned = inner
        tools_overlay.add(inner)
        inner.show()

        inner.pack1(self._create_studio_preview_panel(), True, True)
        self._studio_right_panel = self._create_learning_sidebar()
        revealer = Gtk.Revealer()
        self._sidebar_revealer = revealer
        revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_LEFT)
        revealer.set_transition_duration(240)
        revealer.set_halign(Gtk.Align.END)
        revealer.set_valign(Gtk.Align.FILL)
        revealer.set_vexpand(True)
        # Keep the preview toolbar visible while the drawer covers only the
        # activity workspace, as shown in the approved mockups.
        revealer.set_margin_top(style.zoom(50))
        revealer.add(self._studio_right_panel)
        tools_overlay.add_overlay(revealer)
        revealer.set_no_show_all(True)
        revealer.hide()

        body.set_position(style.zoom(455))
        # The right divider needs the pane's real width, known only
        # after allocation, so seat it once on the first size-allocate.
        inner.connect('size-allocate', self.__inner_paned_size_allocate_cb)

        footer = Gtk.HBox(spacing=style.zoom(8))
        footer.get_style_context().add_class('create-ai-studio-footer')
        footer.set_halign(Gtk.Align.END)
        studio.pack_start(footer, False, False, 0)
        footer.show()

        footer.pack_start(self._create_plain_button(_('Back'),
                                                    self.__studio_back_cb),
                          False, False, 0)
        footer.pack_start(self._create_plain_button(_('Rebuild'),
                                                    self.__studio_rebuild_cb),
                          False, False, 0)
        footer.pack_start(self._create_plain_button(
            _('Export XO'), self.__export_xo_cb),
            False, False, 0)
        footer.pack_start(self._create_plain_button(
            _('Export Flatpak'), self.__export_flatpak_cb),
            False, False, 0)
        footer.pack_start(self._create_primary_button(
            _('Install & Open'), self.__install_and_open_cb),
            False, False, 0)

        workspace.show()
        return workspace

    def _use_centered_layout(self):
        self._content_alignment.props.xalign = 0.5
        self._content_alignment.props.yalign = 0.46
        self._content_alignment.props.xscale = 1
        self._content_alignment.props.yscale = 0

    def _use_studio_layout(self):
        self._content_alignment.props.xalign = 0.5
        self._content_alignment.props.yalign = 0
        self._content_alignment.props.xscale = 1
        self._content_alignment.props.yscale = 1

    def _create_studio_left_panel(self):
        panel = Gtk.EventBox()
        panel.get_style_context().add_class('create-ai-studio-side')
        # Small minimum so the divider has a real range; the chat text
        # wraps down to this width instead of being clipped.
        panel.set_size_request(style.zoom(300), -1)

        box = Gtk.VBox(spacing=style.zoom(11))
        box.set_border_width(style.zoom(14))
        panel.add(box)
        box.show()

        self._chat_scroll = Gtk.ScrolledWindow()
        self._chat_scroll.set_policy(Gtk.PolicyType.NEVER,
                                     Gtk.PolicyType.AUTOMATIC)
        self._chat_scroll.set_max_content_height(style.zoom(420))
        self._chat_scroll.set_propagate_natural_height(True)
        self._chat_scroll.get_style_context().add_class(
            'create-ai-chat-scroll')
        box.pack_start(self._chat_scroll, True, True, 0)
        self._chat_scroll.show()

        self._chat_messages_box = Gtk.VBox(spacing=style.zoom(6))
        self._chat_messages_box.set_border_width(style.zoom(4))
        self._chat_scroll.add_with_viewport(self._chat_messages_box)
        self._chat_messages_box.show()

        chat_messages = [
            (_('Ready. Generate an activity, then select a preview part to '
               'refine it.'), False),
        ]
        for message, from_user in chat_messages:
            self._append_chat_message(message, from_user, scroll=False)

        suggestions = Gtk.VBox(spacing=style.zoom(6))
        self._chat_suggestions = suggestions
        suggestions.set_no_show_all(True)
        box.pack_start(suggestions, False, False, 0)

        suggestions_label = Gtk.Label(
            _('Suggested refinements — choose one, edit it, then Send'))
        suggestions_label.set_xalign(0)
        suggestions_label.set_line_wrap(True)
        suggestions_label.get_style_context().add_class(
            'create-ai-refinement-suggestions-label')
        suggestions.pack_start(suggestions_label, False, False, 0)
        suggestions_label.show()

        suggestions_flow = Gtk.FlowBox()
        self._chat_suggestions_flow = suggestions_flow
        suggestions_flow.set_selection_mode(Gtk.SelectionMode.NONE)
        suggestions_flow.set_homogeneous(False)
        suggestions_flow.set_min_children_per_line(1)
        suggestions_flow.set_max_children_per_line(2)
        suggestions_flow.set_column_spacing(style.zoom(6))
        suggestions_flow.set_row_spacing(style.zoom(6))
        suggestions.pack_start(suggestions_flow, False, False, 0)
        suggestions_flow.show()
        suggestions.hide()

        composer = Gtk.EventBox()
        composer.get_style_context().add_class('create-ai-chat-composer')
        box.pack_start(composer, False, False, 0)
        composer.show()

        composer_box = Gtk.HBox(spacing=style.zoom(10))
        composer_box.set_border_width(style.zoom(11))
        composer.add(composer_box)
        composer_box.show()

        self._chat_entry = Gtk.Entry()
        self._chat_entry.set_placeholder_text(
            _('Type a refinement...'))
        self._chat_entry.get_style_context().add_class(
            'create-ai-chat-entry')
        self._chat_entry.connect('activate', self.__chat_entry_activate_cb)
        composer_box.pack_start(self._chat_entry, True, True, 0)
        self._chat_entry.show()

        send_button = Gtk.Button.new_with_label(_('Send'))
        send_button.get_style_context().add_class('create-ai-chat-send')
        send_button.connect('clicked', self.__chat_send_clicked_cb)
        composer_box.pack_start(send_button, False, False, 0)
        send_button.show()

        panel.show()
        return panel

    def _append_chat_message(self, text, from_user=False, scroll=True,
                             reference=None):
        if self._chat_messages_box is None:
            return

        if from_user:
            self._add_chat_bubble(
                text, from_user=True, scroll=scroll, reference=reference)
            return

        self._post_ai_reply(
            self._chat_messages_box, self.__scroll_chat_to_bottom, text,
            max_chars=40, typing=scroll)

    def _post_ai_reply(self, box, scroll_cb, text, max_chars=40, typing=True):
        # An AI reply lands as its own little series of bubbles — one per
        # paragraph — each drifting in and streaming after the one before it
        # settles. When it is a live reply a short typing indicator beats
        # first, so it reads like someone composing rather than a wall of
        # text appearing at once.
        paragraphs = [p.strip() for p in re.split(r'\n\s*\n', text)
                      if p.strip()]
        if not paragraphs:
            return

        def begin():
            self._stream_paragraphs(box, scroll_cb, paragraphs, 0, max_chars)

        if typing:
            typing_row = self._show_typing_bubble(box, scroll_cb)

            def after_typing():
                self._remove_typing_bubble(typing_row)
                begin()
                return False
            GLib.timeout_add(620, after_typing)
        else:
            begin()

    def _stream_paragraphs(self, box, scroll_cb, paragraphs, index, max_chars):
        if index >= len(paragraphs):
            return
        last = index == len(paragraphs) - 1

        def on_done():
            # A short, gentle beat before the next block appears.
            def next_block():
                self._stream_paragraphs(
                    box, scroll_cb, paragraphs, index + 1, max_chars)
                return False
            GLib.timeout_add(200, next_block)

        self._add_chat_bubble(
            paragraphs[index], from_user=False, scroll=True,
            stream=True, on_done=None if last else on_done,
            box=box, scroll_cb=scroll_cb, max_chars=max_chars)

    def _create_ai_avatar(self):
        """Sparky's round avatar — a white lightning bolt on amber."""
        area = Gtk.DrawingArea()
        area.set_size_request(style.zoom(30), style.zoom(30))
        area.connect('draw', self._draw_ai_avatar)
        return area

    def _draw_ai_avatar(self, area, cr):
        w = area.get_allocated_width()
        h = area.get_allocated_height()
        cx, cy = w / 2.0, h / 2.0
        r = min(w, h) / 2.0
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.set_source_rgb(0.96, 0.64, 0.14)  # warm amber
        cr.fill()
        s = r * 0.95
        pts = [(0.10, -0.60), (-0.28, 0.06), (-0.02, 0.06),
               (-0.12, 0.60), (0.30, -0.10), (0.02, -0.10)]
        cr.set_source_rgb(1, 1, 1)
        cr.move_to(cx + pts[0][0] * s, cy + pts[0][1] * s)
        for dx, dy in pts[1:]:
            cr.line_to(cx + dx * s, cy + dy * s)
        cr.close_path()
        cr.fill()
        return False

    def _create_user_avatar(self):
        """The student's round avatar — a simple person silhouette."""
        area = Gtk.DrawingArea()
        area.set_size_request(style.zoom(30), style.zoom(30))
        area.connect('draw', self._draw_user_avatar)
        return area

    def _draw_user_avatar(self, area, cr):
        w = area.get_allocated_width()
        h = area.get_allocated_height()
        size = min(w, h)
        cx, cy = w / 2.0, h / 2.0
        cr.arc(cx, cy, size / 2.0, 0, 2 * math.pi)
        cr.set_source_rgb(0.24, 0.65, 0.58)  # teal chip
        cr.fill()
        cr.set_source_rgba(1, 1, 1, 0.95)
        cr.arc(cx, cy - size * 0.10, size * 0.17, 0, 2 * math.pi)  # head
        cr.fill()
        cr.arc(cx, cy + size * 0.42, size * 0.30, math.pi, 2 * math.pi)
        cr.fill()  # shoulders
        return False

    def _wrap_ai_row(self, inner, name=None):
        """Lay an AI bubble out as a character message: avatar + name above
        the bubble, left-aligned with a trailing spacer."""
        row = Gtk.HBox(spacing=style.zoom(8))
        avatar = self._create_ai_avatar()
        avatar.set_valign(Gtk.Align.START)
        row.pack_start(avatar, False, False, 0)
        avatar.show()

        col = Gtk.VBox(spacing=style.zoom(2))
        name_label = Gtk.Label(name or _('Sparky'))
        name_label.get_style_context().add_class('create-ai-chat-name')
        name_label.set_xalign(0)
        col.pack_start(name_label, False, False, 0)
        name_label.show()
        col.pack_start(inner, False, False, 0)
        col.show()
        row.pack_start(col, False, False, 0)
        row._name_label = name_label

        spacer = Gtk.Label()
        row.pack_start(spacer, True, True, 0)
        spacer.show()
        return row

    _GENERATION_STEP_DEFS = (
        ('planning', 'Thinking through your idea'),
        ('grounding', 'Looking at real activities for ideas'),
        ('writing', 'Building your activity'),
        ('validating', 'Making sure it works'),
        ('packaging', 'Getting it ready to play'),
    )
    _STEP_SUBLINES = {
        'planning': 'Working out the screens, controls, and how it plays…',
        'grounding': 'Peeking at real Sugar activities for good ideas…',
        'writing': 'Writing it in Python, piece by piece…',
        'validating': 'Running it to make sure nothing breaks…',
        'packaging': 'Wrapping it up so you can open and play it…',
    }
    _STATUS_TO_STEP = {
        'planning': 0, 'grounding': 1, 'provider': 2, 'generating': 2,
        'validating': 3, 'packaging': 4,
    }

    def _make_step_icon(self, pos='middle'):
        area = Gtk.DrawingArea()
        area.set_size_request(style.zoom(22), style.zoom(32))
        area._step_state = 'pending'
        area._step_phase = 0.0
        area._step_tick = 0
        area._step_pos = pos
        area.connect('draw', self._draw_step_icon)
        return area

    def _draw_step_icon(self, area, cr):
        w = area.get_allocated_width()
        h = area.get_allocated_height()
        cx, cy = w / 2.0, h / 2.0
        r = style.zoom(7)
        pos = getattr(area, '_step_pos', 'middle')
        state = getattr(area, '_step_state', 'pending')
        done = state == 'done'

        # Connecting timeline line — the segment above/below the node.
        gap = r + style.zoom(2)
        cr.set_line_width(max(1.5, style.zoom(2)))
        if pos not in ('first', 'only'):
            if done:
                cr.set_source_rgba(0.42, 0.36, 0.78, 0.55)
            else:
                cr.set_source_rgba(0.55, 0.55, 0.62, 0.30)
            cr.move_to(cx, 0)
            cr.line_to(cx, cy - gap)
            cr.stroke()
        if pos not in ('last', 'only'):
            if done:
                cr.set_source_rgba(0.42, 0.36, 0.78, 0.55)
            else:
                cr.set_source_rgba(0.55, 0.55, 0.62, 0.30)
            cr.move_to(cx, cy + gap)
            cr.line_to(cx, h)
            cr.stroke()

        # The node itself.
        if state == 'done':
            cr.set_source_rgb(0.42, 0.36, 0.78)
            cr.arc(cx, cy, r, 0, 2 * math.pi)
            cr.fill()
            cr.set_source_rgb(1, 1, 1)
            cr.set_line_width(max(1.5, style.zoom(2)))
            cr.move_to(cx - r * 0.42, cy + r * 0.02)
            cr.line_to(cx - r * 0.06, cy + r * 0.36)
            cr.line_to(cx + r * 0.46, cy - r * 0.34)
            cr.stroke()
        elif state == 'active':
            cr.set_source_rgb(1, 1, 1)
            cr.arc(cx, cy, r, 0, 2 * math.pi)
            cr.fill()
            cr.set_line_width(max(1.5, style.zoom(2)))
            cr.set_source_rgba(0.42, 0.36, 0.78, 0.22)
            cr.arc(cx, cy, r, 0, 2 * math.pi)
            cr.stroke()
            cr.set_source_rgb(0.42, 0.36, 0.78)
            start = (getattr(area, '_step_phase', 0.0) * 3.4) % (2 * math.pi)
            cr.arc(cx, cy, r, start, start + math.pi * 0.7)
            cr.stroke()
        else:
            cr.set_source_rgb(1, 1, 1)
            cr.arc(cx, cy, r, 0, 2 * math.pi)
            cr.fill()
            cr.set_line_width(max(1.0, style.zoom(1.4)))
            cr.set_source_rgba(0.55, 0.55, 0.6, 0.45)
            cr.arc(cx, cy, r, 0, 2 * math.pi)
            cr.stroke()
        return False

    def _stagger_fade(self, row):
        self._fade_in_widget(row, rise=0)
        return False

    def _set_step_state(self, area, state):
        area._step_state = state
        tid = getattr(area, '_step_tick', 0)
        if state == 'active':
            if not tid:
                def tick(widget, frame_clock):
                    widget._step_phase = \
                        frame_clock.get_frame_time() / 1.0e6
                    widget.queue_draw()
                    return GLib.SOURCE_CONTINUE
                area._step_tick = area.add_tick_callback(tick)
        elif tid:
            try:
                area.remove_tick_callback(tid)
            except Exception:
                pass
            area._step_tick = 0
        area.queue_draw()

    def _start_generation_steps(self):
        box = self._chat_messages_box
        if box is None:
            return
        self._remove_generation_steps()

        inner = Gtk.VBox(spacing=style.zoom(7))
        inner.set_margin_top(style.zoom(7))
        inner.set_margin_bottom(style.zoom(7))
        inner.set_margin_start(style.zoom(12))
        inner.set_margin_end(style.zoom(12))
        self._step_rows = {}
        self._step_labels = {}
        step_rows = []
        total = len(self._GENERATION_STEP_DEFS)
        for i, (key, text) in enumerate(self._GENERATION_STEP_DEFS):
            if total == 1:
                pos = 'only'
            elif i == 0:
                pos = 'first'
            elif i == total - 1:
                pos = 'last'
            else:
                pos = 'middle'
            srow = Gtk.HBox(spacing=style.zoom(6))
            icon = self._make_step_icon(pos)
            icon.set_valign(Gtk.Align.CENTER)
            srow.pack_start(icon, False, False, 0)
            icon.show()
            label = Gtk.Label(_(text))
            label.get_style_context().add_class('create-ai-step-label')
            label.get_style_context().add_class('create-ai-step-label-pending')
            label.set_xalign(0)
            label.set_line_wrap(False)
            label.set_valign(Gtk.Align.CENTER)
            srow.pack_start(label, False, False, 0)
            label.show()
            inner.pack_start(srow, False, False, 0)
            srow.show()
            step_rows.append(srow)
            self._step_rows[key] = icon
            self._step_labels[key] = label

        sub = Gtk.Label('')
        sub.get_style_context().add_class('create-ai-generation-fun')
        sub.set_xalign(0)
        sub.set_line_wrap(True)
        sub.set_max_width_chars(38)
        sub.set_margin_top(style.zoom(3))
        sub.set_margin_start(style.zoom(24))
        sub.set_no_show_all(True)
        inner.pack_start(sub, False, False, 0)
        self._step_sub_label = sub
        inner.show()

        bubble = Gtk.EventBox()
        bubble.get_style_context().add_class('create-ai-chat-bubble')
        bubble.get_style_context().add_class('create-ai-chat-bubble-ai')
        bubble.add(inner)
        bubble.show()

        row = self._wrap_ai_row(bubble, name=_('Sparky is working…'))
        box.pack_start(row, False, False, 0)
        row.show()
        self._step_widget = row
        self._step_index = -1
        self._fade_in_widget(row)
        # Steps ease in one after another for a calm, reflective reveal.
        for i, srow in enumerate(step_rows):
            srow.set_opacity(0.0)
            GLib.timeout_add(140 + i * 95, self._stagger_fade, srow)
        GObject.idle_add(self.__scroll_chat_to_bottom)

    def _emphasise_step_label(self, key, mode):
        """mode: 'pending' | 'active' | 'done'."""
        label = self._step_labels.get(key)
        if label is None:
            return
        ctx = label.get_style_context()
        ctx.remove_class('create-ai-step-label-pending')
        ctx.remove_class('create-ai-step-label-active')
        if mode == 'pending':
            ctx.add_class('create-ai-step-label-pending')
        elif mode == 'active':
            ctx.add_class('create-ai-step-label-active')

    def _set_step_substatus(self, text):
        label = self._step_sub_label
        if label is None:
            return
        text = (text or '').strip()
        if text and self._step_index >= 0:
            label.set_text(text)
            label.show()
        else:
            label.set_text('')
            label.hide()

    def _update_generation_steps(self, status):
        if not self._step_rows:
            return
        idx = self._STATUS_TO_STEP.get(status)
        if idx is None:
            return
        for i, (key, _text) in enumerate(self._GENERATION_STEP_DEFS):
            icon = self._step_rows.get(key)
            if icon is None:
                continue
            if i < idx:
                self._set_step_state(icon, 'done')
                self._emphasise_step_label(key, 'done')
            elif i == idx:
                self._set_step_state(icon, 'active')
                self._emphasise_step_label(key, 'active')
        if idx > self._step_index:
            self._step_index = idx
        active_key = self._GENERATION_STEP_DEFS[idx][0]
        self._set_step_substatus(_(self._STEP_SUBLINES.get(active_key, '')))

    def _finish_generation_steps(self):
        if not self._step_rows:
            return
        for key, _text in self._GENERATION_STEP_DEFS:
            icon = self._step_rows.get(key)
            if icon is not None:
                self._set_step_state(icon, 'done')
            self._emphasise_step_label(key, 'done')
        self._set_step_substatus('')
        widget = self._step_widget
        if widget is not None:
            name_label = getattr(widget, '_name_label', None)
            if name_label is not None:
                name_label.set_text(_('Sparky · Done'))

    def _fail_generation_steps(self):
        for key, _text in self._GENERATION_STEP_DEFS:
            icon = self._step_rows.get(key) if self._step_rows else None
            if icon is not None and \
                    getattr(icon, '_step_state', '') == 'active':
                self._set_step_state(icon, 'pending')

    def _remove_generation_steps(self):
        for icon in (self._step_rows or {}).values():
            tid = getattr(icon, '_step_tick', 0)
            if tid:
                try:
                    icon.remove_tick_callback(tid)
                except Exception:
                    pass
        self._step_rows = {}
        self._step_labels = {}
        self._step_sub_label = None
        widget = self._step_widget
        if widget is not None:
            try:
                widget.destroy()
            except Exception:
                pass
        self._step_widget = None
        self._step_index = -1

    def _wrap_user_row(self, inner):
        """Student message: trailing spacer, blue bubble, avatar on the far
        right — mirrors the character layout on the other side."""
        row = Gtk.HBox(spacing=style.zoom(8))
        spacer = Gtk.Label()
        row.pack_start(spacer, True, True, 0)
        spacer.show()
        row.pack_start(inner, False, False, 0)
        avatar = self._create_user_avatar()
        avatar.set_valign(Gtk.Align.START)
        row.pack_start(avatar, False, False, 0)
        avatar.show()
        return row

    def _create_typing_dots(self):
        """A small AI bubble's worth of three dots that pulse in sequence."""
        area = Gtk.DrawingArea()
        area.set_size_request(style.zoom(38), style.zoom(16))
        area.connect('draw', self._draw_typing_dots)
        area._typing_phase = 0.0

        def tick(widget, frame_clock):
            widget._typing_phase = frame_clock.get_frame_time() / 1.0e6
            widget.queue_draw()
            return GLib.SOURCE_CONTINUE

        area._typing_tick_id = area.add_tick_callback(tick)
        return area

    def _draw_typing_dots(self, area, cr):
        width = area.get_allocated_width()
        height = area.get_allocated_height()
        phase = getattr(area, '_typing_phase', 0.0)
        count = 3
        radius = style.zoom(3)
        gap = style.zoom(9)
        span = (count - 1) * gap
        x0 = (width - span) / 2.0
        cy = height / 2.0
        for i in range(count):
            wave = math.sin(phase * 4.2 - i * 0.7)
            alpha = 0.30 + 0.50 * (0.5 + 0.5 * wave)
            lift = style.zoom(2) * (0.5 + 0.5 * wave)
            cr.set_source_rgba(0.42, 0.36, 0.78, alpha)
            cr.arc(x0 + i * gap, cy - lift, radius, 0, 2 * math.pi)
            cr.fill()
        return False

    def _show_typing_bubble(self, box, scroll_cb):
        """Add a pulsing 'typing…' bubble; returns the row to remove later."""
        if box is None:
            return None
        bubble = Gtk.EventBox()
        bubble.get_style_context().add_class('create-ai-chat-bubble')
        bubble.get_style_context().add_class('create-ai-chat-bubble-ai')
        bubble.get_style_context().add_class('create-ai-chat-typing')
        dots = self._create_typing_dots()
        dots.set_margin_top(style.zoom(8))
        dots.set_margin_bottom(style.zoom(8))
        dots.set_margin_start(style.zoom(12))
        dots.set_margin_end(style.zoom(12))
        bubble.add(dots)
        dots.show()
        bubble.show()

        row = self._wrap_ai_row(bubble, name=_('Sparky is thinking…'))
        row._typing_dots = dots
        box.pack_start(row, False, False, 0)
        row.show()
        self._fade_in_widget(row)
        if scroll_cb is not None:
            GObject.idle_add(scroll_cb)
        return row

    def _remove_typing_bubble(self, row):
        if row is None:
            return
        # Cancel the dots' frame-clock callback before the widget goes away
        # so it never fires on a destroyed widget.
        dots = getattr(row, '_typing_dots', None)
        if dots is not None:
            tick_id = getattr(dots, '_typing_tick_id', 0)
            if tick_id:
                try:
                    dots.remove_tick_callback(tick_id)
                except Exception:
                    pass
        try:
            row.destroy()
        except Exception:
            pass

    def _add_chat_bubble(self, text, from_user=False, scroll=True,
                         stream=False, on_done=None, box=None,
                         scroll_cb=None, max_chars=40, reference=None):
        if box is None:
            box = self._chat_messages_box
        if box is None:
            if on_done is not None:
                on_done()
            return
        if scroll_cb is None:
            scroll_cb = self.__scroll_chat_to_bottom

        bubble = Gtk.EventBox()
        bubble.get_style_context().add_class('create-ai-chat-bubble')
        if from_user:
            bubble.get_style_context().add_class('create-ai-chat-bubble-user')
        else:
            bubble.get_style_context().add_class('create-ai-chat-bubble-ai')

        label = Gtk.Label()
        label.get_style_context().add_class('create-ai-chat-text')
        label.set_line_wrap(True)
        label.set_max_width_chars(max_chars)
        label.set_xalign(0)
        label.set_margin_top(style.zoom(5))
        label.set_margin_bottom(style.zoom(5))
        label.set_margin_start(style.zoom(10))
        label.set_margin_end(style.zoom(10))
        if reference is None:
            bubble.add(label)
            label.show()
        else:
            content = Gtk.VBox(spacing=style.zoom(2))
            bubble.add(content)
            content.show()
            try:
                from ui.reference_image import reference_thumbnail
                thumbnail = reference_thumbnail(
                    reference, style.zoom(180))
                image_frame = Gtk.EventBox()
                image_frame.get_style_context().add_class(
                    'create-ai-chat-reference')
                image_frame.set_margin_top(style.zoom(8))
                image_frame.set_margin_start(style.zoom(8))
                image_frame.set_margin_end(style.zoom(8))
                image = Gtk.Image.new_from_pixbuf(thumbnail)
                image.set_tooltip_text(
                    _('Reference: %s') % reference.source_name)
                image_frame.add(image)
                content.pack_start(image_frame, False, False, 0)
                image.show()
                image_frame.show()
            except Exception:
                logging.exception(
                    'Could not show the chat reference thumbnail')
            content.pack_start(label, False, False, 0)
            label.show()
        bubble.show()

        if from_user:
            row = self._wrap_user_row(bubble)
        else:
            row = self._wrap_ai_row(bubble)

        box.pack_start(row, False, False, 0)
        row.show()

        # Every bubble drifts in with a soft fade; streamed ones then
        # reveal their text in gentle word-chunks as it lands.
        self._fade_in_widget(row)
        if stream:
            self._stream_chat_text(label, text, scroll_cb=scroll_cb,
                                   on_done=on_done)
        else:
            label.set_text(text)
            if on_done is not None:
                on_done()

        if scroll:
            GObject.idle_add(scroll_cb)

    def _fade_in_widget(self, widget, duration=340000.0, rise=None):
        # A soft entrance: the bubble drifts up a few pixels while it
        # fades in, easing to a gentle stop — calmer than a plain fade.
        if rise is None:
            rise = style.zoom(12)
        widget.set_opacity(0.0)
        widget.set_margin_top(rise)
        state = {'start': None}

        def tick(w, frame_clock):
            now = frame_clock.get_frame_time()
            if state['start'] is None:
                state['start'] = now
            progress = min(1.0, (now - state['start']) / duration)
            eased = 1.0 - (1.0 - progress) ** 3
            w.set_opacity(eased)
            w.set_margin_top(int(round(rise * (1.0 - eased))))
            if progress >= 1.0:
                w.set_opacity(1.0)
                w.set_margin_top(0)
                return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE

        widget.add_tick_callback(tick)

    def _stream_chat_text(self, label, text, scroll=True, on_done=None,
                          scroll_cb=None):
        # Reveal the text a few characters at a time, always snapping to
        # the next word boundary so words never appear half-formed. The
        # original string is sliced so newlines and spacing stay intact.
        if scroll_cb is None and scroll:
            scroll_cb = self.__scroll_chat_to_bottom
        total = len(text)
        if total == 0:
            if on_done is not None:
                on_done()
            return
        state = {'n': 0}

        def step():
            n = min(total, state['n'] + 7)
            while n < total and not text[n].isspace():
                n += 1
            state['n'] = n
            label.set_text(text[:n])
            if scroll_cb is not None:
                scroll_cb()
            if n >= total:
                label.set_text(text)
                if on_done is not None:
                    on_done()
                return False
            return True

        label.set_text('')
        GLib.timeout_add(24, step)

    def _append_chat_status(self, text, scroll=True):
        # Process-status lines ("- Generating activity", "- Planner: ...")
        # are intentionally not shown in the chat: the sidebar keeps only
        # the real conversation. Kept as a no-op so callers stay valid.
        return

    def __scroll_chat_to_bottom(self):
        if self._chat_scroll is None:
            return False

        adjustment = self._chat_scroll.get_vadjustment()
        adjustment.set_value(adjustment.get_upper() -
                             adjustment.get_page_size())
        return False

    def _create_studio_preview_panel(self):
        shell = Gtk.EventBox()
        shell.get_style_context().add_class('create-ai-preview-shell')

        panel = Gtk.VBox(spacing=style.zoom(8))
        panel.set_border_width(style.zoom(11))
        shell.add(panel)
        panel.show()

        top = Gtk.HBox(spacing=style.zoom(8))
        panel.pack_start(top, False, False, 0)
        top.show()

        title = Gtk.Label(_('Classroom preview'))
        self._preview_toolbar_title = title
        title.get_style_context().add_class('create-ai-studio-section-title')
        title.set_xalign(0)
        # The preview shares the studio width with the chat at Sugar's
        # 1024px canvas size.  Let the descriptive title yield space to the
        # actionable controls instead of overlapping the Activity Tools icon.
        title.set_ellipsize(Pango.EllipsizeMode.END)
        title.set_tooltip_text(_('Classroom preview'))
        top.pack_start(title, True, True, 0)
        title.show()

        self._preview_fullscreen_button = self._create_plain_button(
            _('⛶ Fullscreen'), self.__preview_fullscreen_toggle_cb)
        top.pack_end(self._preview_fullscreen_button, False, False, 0)

        # Live-edit is toggled right here on the preview, in the corner;
        # describing the change happens in the chat on the left.
        live_toggle = Gtk.HBox(spacing=0)
        live_toggle.get_style_context().add_class(
            'create-ai-live-toggle-group')
        live_toggle.set_valign(Gtk.Align.CENTER)
        live_caption = Gtk.Label(_('Live edit'))
        live_caption.get_style_context().add_class('create-ai-meta-note')
        self._live_edit_on_button = self._create_live_toggle_button(
            _('On'), True)
        self._live_edit_off_button = self._create_live_toggle_button(
            _('Off'), False)
        self._live_edit_on_button.set_tooltip_text(
            _('Click or drag on the preview to pick a target, then '
              'describe the change in the chat.'))
        self._live_edit_off_button.set_tooltip_text(
            _('Play mode: clicks go straight to the activity.'))
        live_toggle.pack_start(self._live_edit_on_button, False, False, 0)
        live_toggle.pack_start(self._live_edit_off_button, False, False, 0)
        live_toggle.show_all()
        top.pack_end(live_toggle, False, False, style.zoom(4))
        top.pack_end(live_caption, False, False, 0)
        live_caption.show()

        top.pack_end(self._create_plain_button(
            _('Review and install'), self.__review_and_install_cb),
            False, False, 0)

        self._sidebar_toggle_button = self._create_plain_button(
            _('🔧 Change'), self.__sidebar_toggle_cb)
        self._sidebar_toggle_button.get_style_context().add_class(
            'create-ai-activity-tools-trigger')
        self._sidebar_toggle_button.get_accessible().set_name(
            _('Open Activity Tools'))
        top.pack_end(self._sidebar_toggle_button, False, False, 0)

        tabs = Gtk.HBox(spacing=style.zoom(8))
        panel.pack_start(tabs, False, False, 0)
        tabs.show()
        self._studio_preview_tab = self._create_studio_tab(_('Preview'), True)
        self._studio_preview_tab.connect('clicked',
                                         self.__studio_tab_clicked_cb,
                                         'preview')
        tabs.pack_start(self._studio_preview_tab, False, False, 0)

        self._studio_review_tab = self._create_studio_tab(_('Review'), False)
        self._studio_review_tab.connect('clicked',
                                        self.__studio_tab_clicked_cb,
                                        'review')
        tabs.pack_start(self._studio_review_tab, False, False, 0)

        self._studio_versions_tab = self._create_studio_tab(
            _('Versions'), False)
        self._studio_versions_tab.connect('clicked',
                                          self.__studio_tab_clicked_cb,
                                          'versions')
        tabs.pack_start(self._studio_versions_tab, False, False, 0)

        modes = Gtk.HBox(spacing=style.zoom(6))
        panel.pack_start(modes, False, False, 0)
        modes.show()
        self._studio_action_pills = []
        for label, tab_name in ((_('Make'), 'review'), (_('Play'), 'preview'),
                                (_('Share'), 'versions')):
            pill = self._create_action_pill(label, tab_name)
            self._studio_action_pills.append(pill)
            modes.pack_start(pill, False, False, 0)

        self._studio_mode_stack = Gtk.Stack()
        self._studio_mode_stack.set_transition_type(
            Gtk.StackTransitionType.CROSSFADE)
        self._studio_mode_stack.set_transition_duration(140)
        panel.pack_start(self._studio_mode_stack, True, True, 0)
        self._studio_mode_stack.show()

        preview_page = Gtk.VBox(spacing=style.zoom(9))
        preview_scroll = Gtk.ScrolledWindow()
        preview_scroll.set_policy(Gtk.PolicyType.NEVER,
                                  Gtk.PolicyType.AUTOMATIC)
        preview_scroll.set_propagate_natural_height(True)
        preview_scroll.set_max_content_height(style.zoom(680))
        preview_scroll.add(self._create_preview_frame())
        preview_page.pack_start(preview_scroll, True, True, 0)
        preview_scroll.show()
        self._ask_bar = self._create_ask_bar()
        preview_page.pack_start(self._ask_bar, False, False, 0)
        self._studio_mode_stack.add_named(preview_page, 'preview')
        preview_page.show()

        review_page = self._create_review_page()
        self._studio_mode_stack.add_named(review_page, 'review')
        review_page.show()

        versions_page = self._create_versions_page()
        self._studio_mode_stack.add_named(versions_page, 'versions')
        versions_page.show()

        guided_page = self._create_guided_page()
        self._studio_mode_stack.add_named(guided_page, 'guided')
        guided_page.show()

        self._studio_mode_stack.set_visible_child_name('preview')

        shell.show()
        return shell

    def _create_preview_frame(self):
        frame = Gtk.EventBox()
        frame.get_style_context().add_class('create-ai-preview-frame')
        frame.show()

        frame_box = Gtk.VBox(spacing=style.zoom(6))
        frame_box.set_border_width(style.zoom(10))
        frame.add(frame_box)
        frame_box.show()

        preview_align = Gtk.Alignment(xalign=0.5, yalign=0.48, xscale=1,
                                      yscale=1)
        frame_box.pack_start(preview_align, True, True, 0)
        preview_align.show()
        preview_align.add(self._create_activity_preview())

        help_text = Gtk.Label(
            _('Live edit: click a part or drag across an area, then '
              'describe the change.'))
        help_text.get_style_context().add_class('create-ai-meta-note')
        help_text.set_xalign(0)
        frame_box.pack_start(help_text, False, False, 0)
        help_text.show()

        return frame

    def _create_activity_preview(self):
        preview = Gtk.VBox()
        preview.get_style_context().add_class('create-ai-activity-preview')
        preview.set_border_width(style.zoom(18))

        empty = Gtk.Alignment(xalign=0.5, yalign=0.5, xscale=1, yscale=1)
        preview.pack_start(empty, True, True, 0)
        empty.show()

        content = Gtk.VBox(spacing=style.zoom(8))
        content.set_halign(Gtk.Align.FILL)
        content.set_valign(Gtk.Align.FILL)
        self._preview_content_box = content
        empty.add(content)
        content.show()

        self._show_empty_activity_preview()
        preview.show()
        return preview

    def _clear_activity_preview(self):
        self._detach_live_edit_handlers()
        if self._preview_content_box is None:
            return
        for child in self._preview_content_box.get_children():
            self._preview_content_box.remove(child)
        self._live_preview_canvas = None
        self._preview_shell = None
        self._select_start = None
        self._select_rect = None
        self._select_point = None
        if self._live_preview_activity is not None:
            try:
                from preview.runner import dispose_activity_preview
                dispose_activity_preview(self._live_preview_activity)
            except Exception:
                pass
            self._live_preview_activity = None
        self._preview_empty_title = None
        self._preview_empty_note = None
        self._preview_generation_spinner = None
        self._preview_generation_progress = None
        self._preview_generation_stage = None
        self._preview_generation_xo = None
        self._preview_generation_fun = None
        self._preview_generation_canvas = None
        self._generation_anim_start_us = None
        self._generation_anim_done = False
        self._generation_final_rgb = None
        self._generation_fun_next = None
        self._generation_target_fraction = None
        self._generation_shown_fraction = 0.0
        self._generation_fraction_mix = 0.0
        self._generation_done_at = None
        self._generation_fade_widgets = []
        self._preview_generation_steps = []
        self._preview_generation_step_boxes = []

    def _show_empty_activity_preview(self):
        self._clear_activity_preview()

        title = Gtk.Label(_('Activity preview'))
        self._preview_empty_title = title
        title.get_style_context().add_class('create-ai-preview-title')
        title.set_justify(Gtk.Justification.CENTER)
        self._preview_content_box.pack_start(title, False, False, 0)
        title.show()

        note = Gtk.Label(_('Your activity preview will appear here. '
                           'Describe an idea and press Generate to begin.'))
        self._preview_empty_note = note
        note.get_style_context().add_class('create-ai-meta-note')
        note.set_justify(Gtk.Justification.CENTER)
        note.set_line_wrap(True)
        note.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        note.set_max_width_chars(70)
        self._preview_content_box.pack_start(note, False, False, 0)
        note.show()

    def _show_generation_activity_preview(self):
        self._clear_activity_preview()

        self._generation_anim_start_us = None
        self._generation_anim_t = 0.0
        self._generation_anim_done = False
        self._generation_final_rgb = None
        self._generation_fun_next = None
        self._generation_fun_alpha = 1.0
        self._generation_stage_message = ''
        self._generation_stage_next = None
        self._generation_stage_alpha = 0.0
        self._generation_target_fraction = None
        self._generation_shown_fraction = 0.0
        self._generation_fraction_mix = 0.0
        self._generation_done_at = None
        self._generation_fade_widgets = []

        # A balanced pair of expanding spacers keeps the whole group
        # optically centred in the preview panel, whatever its height.
        top_spacer = Gtk.Box()
        self._preview_content_box.pack_start(top_spacer, True, True, 0)
        top_spacer.show()

        group = Gtk.VBox(spacing=style.zoom(10))
        group.set_valign(Gtk.Align.CENTER)
        self._preview_content_box.pack_start(group, False, False, 0)
        group.show()

        # The XO is drawn straight onto the canvas (not an overlaid
        # widget) so it can be transformed — it spins a full turn in 3D
        # space while it builds.
        self._preview_generation_xo = None
        self._xo_surface = None
        self._xo_surface_key = None
        canvas = None
        try:
            size = style.zoom(220)
            canvas = Gtk.DrawingArea()
            canvas.set_size_request(size, size)
            canvas.connect('draw', self._draw_generation_canvas)
            self._preview_generation_canvas = canvas
            canvas.set_halign(Gtk.Align.CENTER)
            canvas.set_valign(Gtk.Align.CENTER)
            canvas.set_margin_top(style.zoom(18))
            canvas.set_margin_bottom(style.zoom(14))
            group.pack_start(canvas, False, False, 0)
            canvas.show()
            canvas.add_tick_callback(self._generation_canvas_tick)
        except Exception:
            logging.exception('Could not create generation canvas')

        title = Gtk.Label(_('Building your activity'))
        self._preview_empty_title = title
        title.get_style_context().add_class('create-ai-preview-title')
        title.set_justify(Gtk.Justification.CENTER)
        title.set_margin_top(style.zoom(6))
        group.pack_start(title, False, False, 0)
        title.show()

        # No verbose note during the build — the hero is the percentage.
        self._preview_empty_note = None

        # A large, light percentage that counts smoothly up — the calm
        # centrepiece of the whole screen.
        percent = Gtk.Label('0%')
        self._preview_generation_percent = percent
        percent.get_style_context().add_class('create-ai-generation-percent')
        percent.set_justify(Gtk.Justification.CENTER)
        percent.set_margin_top(style.zoom(4))
        group.pack_start(percent, False, False, 0)
        percent.show()

        # A slim, rounded progress bar with a soft gradient fill sits
        # under the number — the quiet linear companion to the big count.
        bar = Gtk.DrawingArea()
        self._preview_generation_bar = bar
        bar.set_size_request(style.zoom(210), style.zoom(6))
        bar.set_halign(Gtk.Align.CENTER)
        bar.set_margin_top(style.zoom(10))
        bar.connect('draw', self._draw_generation_bar)
        group.pack_start(bar, False, False, 0)
        bar.show()

        if canvas is None:
            # No orbit canvas to close into a progress ring, so fall
            # back to the plain bar.
            progress = Gtk.ProgressBar()
            self._preview_generation_progress = progress
            progress.set_size_request(style.zoom(280), style.zoom(8))
            progress.set_halign(Gtk.Align.CENTER)
            progress.get_style_context().add_class(
                'create-ai-generation-progress')
            group.pack_start(progress, False, False, style.zoom(6))
            progress.show()

        stage = Gtk.Label()
        self._preview_generation_stage = stage
        stage.get_style_context().add_class('create-ai-generation-stage')
        stage.set_justify(Gtk.Justification.CENTER)
        stage.set_line_wrap(True)
        stage.set_max_width_chars(60)
        stage.set_margin_top(style.zoom(2))
        group.pack_start(stage, False, False, style.zoom(4))
        stage.show()

        fun = Gtk.Label(self._generation_fun_messages()[0])
        self._preview_generation_fun = fun
        fun.get_style_context().add_class('create-ai-generation-fun')
        fun.set_justify(Gtk.Justification.CENTER)
        fun.set_line_wrap(True)
        fun.set_max_width_chars(60)
        group.pack_start(fun, False, False, style.zoom(2))
        fun.show()

        bottom_spacer = Gtk.Box()
        self._preview_content_box.pack_start(bottom_spacer, True, True, 0)
        bottom_spacer.show()

        self._preview_generation_steps = []
        self._preview_generation_step_boxes = []

        if canvas is not None:
            # Staggered entrance: each element fades in a beat after
            # the previous one, driven by the canvas frame tick. The
            # canvas fades itself in via its own entrance alpha.
            self._generation_fade_widgets = [
                (title, 0.12), (percent, 0.22), (bar, 0.30), (fun, 0.42)]
            for widget, _unused in self._generation_fade_widgets:
                widget.set_opacity(0.0)

    def _create_review_page(self):
        review = Gtk.EventBox()
        review.get_style_context().add_class('create-ai-review-shell')

        box = Gtk.HBox(spacing=style.zoom(12))
        box.set_border_width(style.zoom(10))
        review.add(box)
        box.show()

        files_panel = Gtk.EventBox()
        files_panel.get_style_context().add_class('create-ai-review-files')
        files_panel.set_size_request(style.zoom(250), -1)
        box.pack_start(files_panel, False, False, 0)
        files_panel.show()

        files_box = Gtk.VBox(spacing=style.zoom(4))
        files_box.set_border_width(style.zoom(8))
        files_panel.add(files_box)
        files_box.show()

        for filename, file_key in [
                (_('README.md'), 'readme'),
                (_('LICENSE'), 'license'),
                (_('activity/'), 'activity_dir'),
                (_('activity.py'), 'activity_py'),
                (_('aod_plan.json'), 'plan_json'),
                (_('setup.py'), 'setup_py')]:
            files_box.pack_start(
                self._create_review_file_button(filename, file_key),
                False, False, 0)

        code_panel = Gtk.EventBox()
        code_panel.get_style_context().add_class('create-ai-review-code')
        box.pack_start(code_panel, True, True, 0)
        code_panel.show()

        code_box = Gtk.VBox(spacing=style.zoom(8))
        code_box.set_border_width(style.zoom(12))
        code_panel.add(code_box)
        code_box.show()

        header = Gtk.HBox(spacing=style.zoom(8))
        code_box.pack_start(header, False, False, 0)
        header.show()

        title_box = Gtk.VBox(spacing=style.zoom(3))
        header.pack_start(title_box, True, True, 0)
        title_box.show()

        title = Gtk.Label()
        self._review_title_label = title
        title.get_style_context().add_class('create-ai-review-title')
        title.set_xalign(0)
        title_box.pack_start(title, False, False, 0)
        title.show()

        summary = Gtk.Label()
        self._review_summary_label = summary
        summary.get_style_context().add_class('create-ai-review-summary')
        summary.set_xalign(0)
        summary.set_line_wrap(True)
        title_box.pack_start(summary, False, False, 0)
        summary.show()

        header.pack_end(self._create_plain_button(_('Explain file'), None),
                        False, False, 0)
        header.pack_end(self._create_plain_button(_('Explain project'), None),
                        False, False, 0)

        meta = Gtk.Label()
        self._review_meta_label = meta
        meta.get_style_context().add_class('create-ai-review-meta')
        meta.set_xalign(0)
        code_box.pack_start(meta, False, False, 0)
        meta.show()

        source_frame = Gtk.EventBox()
        source_frame.get_style_context().add_class('create-ai-code-frame')
        code_box.pack_start(source_frame, True, True, 0)
        source_frame.show()

        source_scroll = Gtk.ScrolledWindow()
        self._review_source_scroll = source_scroll
        source_scroll.set_policy(Gtk.PolicyType.AUTOMATIC,
                                 Gtk.PolicyType.AUTOMATIC)
        source_frame.add(source_scroll)
        source_scroll.show()

        code_label = Gtk.Label()
        self._review_code_label = code_label
        code_label.get_style_context().add_class('create-ai-code-text')
        code_label.set_xalign(0)
        code_label.set_yalign(0)
        code_label.set_selectable(True)
        code_label.set_line_wrap(False)
        code_label.set_margin_top(style.zoom(10))
        code_label.set_margin_bottom(style.zoom(10))
        code_label.set_margin_start(style.zoom(12))
        code_label.set_margin_end(style.zoom(12))
        source_scroll.add_with_viewport(code_label)
        code_label.show()

        review.show()
        self._set_review_file('activity_py')
        return review

    def _create_review_file_button(self, filename, file_key):
        button = Gtk.Button.new_with_label(filename)
        button.set_relief(Gtk.ReliefStyle.NONE)
        button.get_style_context().add_class('create-ai-review-file')
        if file_key == 'activity_py':
            button.get_style_context().add_class('create-ai-review-file-active')
        button.connect('clicked', self.__review_file_clicked_cb, file_key)
        self._review_file_buttons.append((button, file_key))
        button.show()
        return button

    def _get_review_file_data(self, file_key):
        if self._generation_result is not None:
            return self._get_generated_review_file_data(file_key)
        if self._review_generation_context:
            return self._get_live_generation_review_file_data(file_key)

        license_info = self._get_selected_license()
        license_label = license_info['label']
        license_spdx = license_info['spdx']
        plan_data = {
            'template': self._selected_options['template'],
            'planner': self._selected_options['planner'],
            'policy': self._selected_options['policy'],
            'license': {
                'name': license_label,
                'spdx': license_spdx,
            },
            'checks': [
                'activity imports allowed',
                'Journal hooks present',
                'license metadata present',
                'preview can render without network',
            ],
            'live_edits': [],
        }
        files = {
            'readme': {
                'title': _('README.md'),
                'summary': _('Introduces the generated activity, learner '
                             'goal, classroom flow, license, and install '
                             'steps.'),
                'meta': _('Source (editable)    README.md • Markdown • '
                          'Generated'),
                'language': 'markdown',
                'code': _(
                    '# Learning Activity\n\n'
                    'A Sugar activity generated from the learner prompt.\n\n'
                    '## Classroom goal\n'
                    '- Make something playful and visible.\n'
                    '- Try it in the preview canvas.\n'
                    '- Share the finished activity as an XO bundle.\n\n'
                    '## License\n'
                    'Selected license: %(license)s (%(spdx)s).\n\n'
                    '## Next steps\n'
                    'Use the live edit prompt to refine copy, layout, '
                    'behavior, and Journal saving.') % {
                        'license': license_label,
                        'spdx': license_spdx,
                    },
            },
            'license': {
                'title': _('LICENSE'),
                'summary': _('Contains the selected license text for the '
                             'generated activity bundle.'),
                'meta': _('Legal file    LICENSE • Text • %s') %
                        license_spdx,
                'language': 'text',
                'code': _(
                    '%(license)s\n\n'
                    'SPDX-License-Identifier: %(spdx)s\n\n'
                    'The exported Sugar activity will include the full '
                    '%(license)s license text here. Source files and bundle '
                    'metadata will use the same SPDX identifier.') % {
                        'license': license_label,
                        'spdx': license_spdx,
                    },
            },
            'activity_dir': {
                'title': _('activity/'),
                'summary': _('Contains the Sugar bundle metadata, license, '
                             'icon, and localization files used when '
                             'packaging.'),
                'meta': _('Bundle folder    activity/ • Sugar metadata • '
                          'Generated'),
                'language': 'tree',
                'code': _(
                    'activity/\n'
                    '  activity.info\n'
                    '  activity.svg\n'
                    '  locale/\n\n'
                    'activity.info declares the bundle id, title, launcher, '
                    'icon, supported Sugar version, and license: %(spdx)s.')
                    % {'spdx': license_spdx},
            },
            'activity_py': {
                'title': _('activity.py'),
                'summary': _('Defines the generated Sugar activity, toolbar, '
                             'canvas placeholder, Journal hooks, and preview '
                             'bridge.'),
                'meta': _('Source (editable)    activity.py • Python • '
                          'Generated'),
                'language': 'python',
                'code': (
                    '# SPDX-License-Identifier: %s\n'
                    '\n'
                    'from gi.repository import Gtk\n'
                    '\n'
                    'from sugar3.activity import activity\n'
                    'from sugar3.activity.widgets import ActivityToolbarButton\n'
                    'from sugar3.activity.widgets import StopButton\n'
                    'from sugar3.graphics.toolbarbox import ToolbarBox\n'
                    '\n'
                    '\n'
                    'class GeneratedActivity(activity.Activity):\n'
                    '    def __init__(self, handle):\n'
                    '        activity.Activity.__init__(self, handle)\n'
                    '        self.max_participants = 1\n'
                    '        self._build_toolbar()\n'
                    '        self._build_canvas()\n'
                    '\n'
                    '    def _build_toolbar(self):\n'
                    '        toolbar_box = ToolbarBox()\n'
                    '        toolbar = toolbar_box.toolbar\n'
                    '        toolbar.insert(ActivityToolbarButton(self), 0)\n'
                    '        toolbar.insert(StopButton(self), -1)\n'
                    '        self.set_toolbar_box(toolbar_box)\n'
                    '        toolbar_box.show_all()\n'
                    '\n'
                    '    def _build_canvas(self):\n'
                    '        canvas = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)\n'
                    '        canvas.set_border_width(24)\n'
                    '        title = Gtk.Label(label="Activity preview")\n'
                    '        title.set_justify(Gtk.Justification.CENTER)\n'
                    '        canvas.pack_start(title, True, True, 0)\n'
                    '        self.set_canvas(canvas)\n'
                    '        canvas.show_all()\n'
                    '\n'
                    '    def write_file(self, file_path):\n'
                    '        """Save learner work into the Journal."""\n'
                    '        pass\n'
                    '\n'
                    '    def read_file(self, file_path):\n'
                    '        """Restore learner work from the Journal."""\n'
                    '        pass\n') % license_spdx,
            },
            'plan_json': {
                'title': _('aod_plan.json'),
                'summary': _('Stores the AI plan, safety notes, selected '
                             'template, license, and live edit history.'),
                'meta': _('Plan artifact    aod_plan.json • JSON • Generated'),
                'language': 'json',
                'code': json.dumps(plan_data, indent=2) + '\n',
            },
            'setup_py': {
                'title': _('setup.py'),
                'summary': _('Packages the generated project as a Sugar '
                             'activity bundle.'),
                'meta': _('Build script    setup.py • Python • Generated'),
                'language': 'python',
                'code': (
                    'from sugar3.activity import bundlebuilder\n'
                    '\n'
                    '\n'
                    'if __name__ == "__main__":\n'
                    '    bundlebuilder.start()\n'),
            },
        }
        return files[file_key]

    def _get_live_generation_review_file_data(self, file_key):
        context = self._review_generation_context
        stage = context.get('stage', 'queued')
        progress = int(context.get('progress', 0.0) * 100)
        provider = context.get('provider', _('Provider'))
        prompt = context.get('prompt', '')
        message = context.get('message', _('Starting generation'))
        draft_source = context.get('draft_activity_source', '')
        repair_history = context.get('repair_history', [])
        repair_diagnostics = context.get('repair_diagnostics', {})
        mode = _('Refinement') if context.get('is_refinement') else \
            _('Generation')
        checklist = [
            _('Sugar Activity subclass'),
            _('Toolbar and Stop button'),
            _('Full-window GTK canvas'),
            _('Journal read/write hooks'),
            _('Prompt-specific interaction checks'),
        ]
        plan_data = {
            'mode': mode,
            'provider': provider,
            'stage': stage,
            'progress_percent': progress,
            'message': message,
            'prompt': prompt,
            'draft_activity_source_available': bool(draft_source),
            'draft_activity_source_chars': len(draft_source),
            'repair_attempts': len([
                event for event in repair_history
                if isinstance(event, dict) and event.get('attempt', 0) > 0
            ]),
            'repair_history': repair_history,
            'latest_repair_diagnostics': repair_diagnostics,
            'checks_pending': checklist,
        }
        common_meta = _('%(mode)s in progress    %(provider)s - '
                        '%(progress)d%%') % {
                            'mode': mode,
                            'provider': provider,
                            'progress': progress,
                        }

        activity_summary = _(
            'Live generation status. The model-generated source will '
            'appear here when the code is ready.')
        activity_meta = common_meta
        activity_code = (
            '# activity.py is being generated by %(provider)s\n'
            '# Stage: %(stage)s\n'
            '# Progress: %(progress)d%%\n'
            '# Status: %(message)s\n'
            '# Prompt: %(prompt)s\n'
            '\n'
            '# Sugar will replace this temporary scaffold with the\n'
            '# generated source once the model finishes writing it.\n'
            '\n'
            'from sugar3.activity import activity\n'
            '\n'
            '\n'
            'class GeneratedActivity(activity.Activity):\n'
            '    pass  # waiting for model-generated code\n') % {
                'provider': provider,
                'stage': stage,
                'progress': progress,
                'message': message,
                'prompt': prompt,
            }
        if draft_source:
            if stage == 'failed':
                activity_summary = _(
                    'The model wrote this activity.py but generation '
                    'encountered an error. The reasons are shown in the '
                    'preview panel and the chat. You can read the draft '
                    'here, then try a smaller prompt or a different model.')
                activity_meta = _(
                    'Draft source    %(provider)s - generation failed'
                ) % {
                    'provider': provider,
                }
            else:
                activity_summary = _(
                    'Draft activity.py returned by the model. Sugar is '
                    'assembling the project.')
                activity_meta = _(
                    'Draft source    %(provider)s - assembling - %(progress)d%%'
                ) % {
                    'provider': provider,
                    'progress': progress,
                }
            activity_code = draft_source

        files = {
            'activity_py': {
                'title': _('activity.py'),
                'summary': activity_summary,
                'meta': activity_meta,
                'language': 'python',
                'code': activity_code,
            },
            'plan_json': {
                'title': _('aod_plan.json'),
                'summary': _('Live generation plan and progress status.'),
                'meta': common_meta,
                'language': 'json',
                'code': json.dumps(plan_data, indent=2,
                                   sort_keys=True) + '\n',
            },
            'readme': {
                'title': _('README.md'),
                'summary': _('The generated README will describe classroom '
                             'use after generation completes.'),
                'meta': common_meta,
                'language': 'markdown',
                'code': _(
                    '# Activity generation in progress\n\n'
                    '- Provider: %(provider)s\n'
                    '- Stage: %(stage)s\n'
                    '- Progress: %(progress)d%%\n'
                    '- Current status: %(message)s\n\n'
                    'Prompt:\n\n'
                    '> %(prompt)s\n') % {
                        'provider': provider,
                        'stage': stage,
                        'progress': progress,
                        'message': message,
                        'prompt': prompt,
                    },
            },
            'license': {
                'title': _('LICENSE'),
                'summary': _('The selected license will be bundled with the '
                             'generated activity.'),
                'meta': common_meta,
                'language': 'text',
                'code': _('License file will be written after generation.\n'),
            },
            'activity_dir': {
                'title': _('activity/'),
                'summary': _('Sugar bundle metadata will be assembled after '
                             'the code is generated.'),
                'meta': common_meta,
                'language': 'tree',
                'code': _('activity/\n  activity.info\n  activity.svg\n'),
            },
            'setup_py': {
                'title': _('setup.py'),
                'summary': _('Packaging script will be written after '
                             'generation.'),
                'meta': common_meta,
                'language': 'python',
                'code': _('from sugar3.activity import bundlebuilder\n\n'
                          '# written after activity.py is generated\n'),
            },
        }
        return files[file_key]

    def _get_generated_review_file_data(self, file_key):
        result = self._generation_result
        path_by_key = {
            'readme': 'README.md',
            'license': 'LICENSE',
            'activity_py': 'activity.py',
            'plan_json': 'aod_plan.json',
            'setup_py': 'setup.py',
        }
        metadata = {
            'readme': (
                _('README.md'),
                _('Explains the generated learning goal and classroom flow.'),
                'markdown',
            ),
            'license': (
                _('LICENSE'),
                _('Contains the selected activity license.'),
                'text',
            ),
            'activity_py': (
                _('activity.py'),
                _('Runnable GTK3 and Sugar activity source.'),
                'python',
            ),
            'plan_json': (
                _('aod_plan.json'),
                _('Records the normalized plan and provider details.'),
                'json',
            ),
            'setup_py': (
                _('setup.py'),
                _('Builds the generated project as an XO bundle.'),
                'python',
            ),
        }

        if file_key == 'activity_dir':
            paths = sorted(
                path for path in result.files if path.startswith('activity/')
            )
            return {
                'title': _('activity/'),
                'summary': _('Sugar bundle metadata and icon files.'),
                'meta': _('Generated directory    %s') % result.bundle_id,
                'language': 'tree',
                'code': '\n'.join(paths) + '\n',
            }

        relative_path = path_by_key[file_key]
        title, summary, language = metadata[file_key]
        return {
            'title': title,
            'summary': summary,
            'meta': _('Generated file    %s') % relative_path,
            'language': language,
            'code': result.files.get(
                relative_path,
                _('The generated file is unavailable.'),
            ),
        }

    def _set_review_file(self, file_key):
        if self._review_title_label is None:
            return

        data = self._get_review_file_data(file_key)
        self._current_review_file = file_key
        self._review_title_label.set_text(data['title'])
        self._review_summary_label.set_text(data['summary'])
        self._review_meta_label.set_text(data['meta'])
        self._review_code_label.set_markup(
            self._format_code_markup(data['code'], data['language']))

        for button, key in self._review_file_buttons:
            button.get_style_context().remove_class(
                'create-ai-review-file-active')
            if key == file_key:
                button.get_style_context().add_class(
                    'create-ai-review-file-active')

    def _create_versions_page(self):
        versions = Gtk.EventBox()
        versions.get_style_context().add_class('create-ai-versions-shell')

        box = Gtk.HBox(spacing=style.zoom(12))
        box.set_border_width(style.zoom(10))
        versions.add(box)
        box.show()

        history_panel = Gtk.EventBox()
        history_panel.get_style_context().add_class(
            'create-ai-version-history')
        history_panel.set_size_request(style.zoom(285), -1)
        box.pack_start(history_panel, False, False, 0)
        history_panel.show()

        history_box = Gtk.VBox(spacing=style.zoom(8))
        history_box.set_border_width(style.zoom(10))
        history_panel.add(history_box)
        history_box.show()

        history_title = Gtk.Label(_('VERSION HISTORY'))
        history_title.get_style_context().add_class(
            'create-ai-version-heading')
        history_title.set_xalign(0)
        history_box.pack_start(history_title, False, False, 0)
        history_title.show()

        history_scroll = Gtk.ScrolledWindow()
        history_scroll.set_policy(Gtk.PolicyType.NEVER,
                                  Gtk.PolicyType.AUTOMATIC)
        history_box.pack_start(history_scroll, True, True, 0)
        history_scroll.show()

        version_list = Gtk.VBox(spacing=style.zoom(9))
        self._version_history_box = version_list
        version_list.set_border_width(style.zoom(2))
        history_scroll.add_with_viewport(version_list)
        version_list.show()

        self._refresh_version_history()

        content = Gtk.VBox(spacing=style.zoom(9))
        box.pack_start(content, True, True, 0)
        content.show()

        switch_row = Gtk.HBox(spacing=style.zoom(8))
        content.pack_start(switch_row, False, False, 0)
        switch_row.show()

        self._version_source_button = self._create_version_switch_button(
            _('View Source'), 'source')
        switch_row.pack_start(self._version_source_button, False, False, 0)

        self._version_diff_button = self._create_version_switch_button(
            _('Diff View'), 'diff')
        switch_row.pack_start(self._version_diff_button, False, False, 0)

        compare_row = Gtk.HBox(spacing=style.zoom(8))
        content.pack_start(compare_row, False, False, 0)
        compare_row.show()

        compare_label = Gtk.Label(_('Compare'))
        compare_label.get_style_context().add_class('create-ai-meta-label')
        compare_label.set_xalign(0)
        compare_row.pack_start(compare_label, False, False, 0)
        compare_label.show()

        self._version_compare_before = self._create_version_compare_combo()
        compare_row.pack_start(self._version_compare_before, False, False, 0)

        arrow = Gtk.Label(_('->'))
        arrow.get_style_context().add_class('create-ai-meta-note')
        compare_row.pack_start(arrow, False, False, 0)
        arrow.show()

        self._version_compare_after = self._create_version_compare_combo()
        compare_row.pack_start(self._version_compare_after, False, False, 0)
        self._populate_version_compare(self._get_version_history())

        title = Gtk.Label()
        self._version_title_label = title
        title.get_style_context().add_class('create-ai-review-title')
        title.set_xalign(0)
        content.pack_start(title, False, False, 0)
        title.show()

        meta = Gtk.Label()
        self._version_meta_label = meta
        meta.get_style_context().add_class('create-ai-review-meta')
        meta.set_xalign(0)
        content.pack_start(meta, False, False, 0)
        meta.show()

        source_frame = Gtk.EventBox()
        source_frame.get_style_context().add_class('create-ai-code-frame')
        content.pack_start(source_frame, True, True, 0)
        source_frame.show()

        source_scroll = Gtk.ScrolledWindow()
        source_scroll.set_policy(Gtk.PolicyType.AUTOMATIC,
                                 Gtk.PolicyType.AUTOMATIC)
        source_frame.add(source_scroll)
        source_scroll.show()

        code_label = Gtk.Label()
        self._version_code_label = code_label
        code_label.get_style_context().add_class('create-ai-code-text')
        code_label.set_xalign(0)
        code_label.set_yalign(0)
        code_label.set_selectable(True)
        code_label.set_line_wrap(False)
        code_label.set_margin_top(style.zoom(10))
        code_label.set_margin_bottom(style.zoom(10))
        code_label.set_margin_start(style.zoom(12))
        code_label.set_margin_end(style.zoom(12))
        source_scroll.add_with_viewport(code_label)
        code_label.show()

        versions.show()
        self._set_versions_mode('diff')
        return versions

    def _refresh_version_history(self):
        if self._version_history_box is None:
            return

        for child in self._version_history_box.get_children():
            self._version_history_box.remove(child)
        self._version_history_buttons = []

        versions = self._get_version_history()
        keys = [version['key'] for version in versions]
        if keys and self._selected_version not in keys:
            self._selected_version = keys[-1]

        if versions:
            for version in versions:
                self._version_history_box.pack_start(
                    self._create_version_card(version),
                    False,
                    False,
                    0,
                )
        else:
            placeholder = Gtk.Label(
                _('No versions yet. Generate an activity, then refine it — '
                  'each version is saved here so you can compare them.'))
            placeholder.get_style_context().add_class('create-ai-meta-note')
            placeholder.set_line_wrap(True)
            placeholder.set_xalign(0)
            placeholder.set_max_width_chars(30)
            self._version_history_box.pack_start(
                placeholder, False, False, 0)
        self._version_history_box.show_all()

        self._populate_version_compare(versions)

        if self._version_title_label is not None:
            self._set_versions_mode(self._version_mode)

    def _get_version_history(self):
        revisions = self._get_session_revisions()
        if revisions:
            versions = []
            for index, revision in enumerate(revisions, 1):
                summary = revision.result_summary or {}
                prompt = ' '.join((revision.prompt or '').split())
                if len(prompt) > 72:
                    prompt = prompt[:69].rstrip() + '...'
                activity_name = summary.get('activity_name') or \
                    self._get_prompt_text() or _('Generated activity')
                provider = summary.get('provider', '')
                model = summary.get('model', '')
                if model:
                    provider = '%s / %s' % (provider, model)
                detail = prompt or summary.get('template', '')
                if provider:
                    detail = '%s • %s' % (provider, detail)
                versions.append({
                    'key': revision.revision_id,
                    'label': _('v%d') % index,
                    'date': time.strftime(
                        '%Y-%m-%d %H:%M:%S',
                        time.localtime(revision.created_at),
                    ),
                    'summary': _('%(name)s\n%(detail)s') % {
                        'name': activity_name,
                        'detail': detail,
                    },
                    'revision': revision,
                })
            return versions

        return []

    def _get_session_revisions(self):
        if not self._aod_session_id:
            return []

        from service.service import get_service

        session = get_service().get_session(self._aod_session_id)
        if session is None:
            return []
        return list(session.revisions)

    def _create_version_card(self, version):
        card = Gtk.EventBox()
        card.get_style_context().add_class('create-ai-version-card')
        if version['key'] == self._selected_version:
            card.get_style_context().add_class('create-ai-version-card-active')
        card.add_events(Gdk.EventMask.BUTTON_RELEASE_MASK)
        card.connect('button-release-event',
                     self.__version_card_button_release_cb, version['key'])
        self._version_history_buttons.append((card, version['key']))

        box = Gtk.VBox(spacing=style.zoom(7))
        box.set_border_width(style.zoom(10))
        card.add(box)
        box.show()

        header = Gtk.HBox(spacing=style.zoom(8))
        box.pack_start(header, False, False, 0)
        header.show()

        chip = Gtk.Label(version['label'])
        chip.get_style_context().add_class('create-ai-version-chip')
        header.pack_start(chip, False, False, 0)
        chip.show()

        date = Gtk.Label(version['date'])
        date.get_style_context().add_class('create-ai-version-date')
        date.set_xalign(1)
        header.pack_start(date, True, True, 0)
        date.show()

        summary = Gtk.Label(version['summary'])
        summary.get_style_context().add_class('create-ai-studio-note-label')
        summary.set_xalign(0)
        summary.set_line_wrap(True)
        summary.set_max_width_chars(28)
        box.pack_start(summary, False, False, 0)
        summary.show()

        action = Gtk.Label(_('View Source'))
        action.get_style_context().add_class('create-ai-version-card-action')
        action.set_justify(Gtk.Justification.CENTER)
        box.pack_start(action, False, False, 0)
        action.show()

        card.show()
        return card

    def _create_version_switch_button(self, label, mode):
        button = Gtk.Button.new_with_label(label)
        button.set_relief(Gtk.ReliefStyle.NONE)
        button.get_style_context().add_class('create-ai-version-switch')
        button.connect('clicked', self.__version_switch_clicked_cb, mode)
        button.show()
        return button

    def _create_version_compare_combo(self):
        combo = Gtk.ComboBoxText()
        combo.get_style_context().add_class('create-ai-version-compare-pill')
        combo.connect('changed', self.__version_compare_changed_cb)
        combo.show()
        return combo

    def __version_compare_changed_cb(self, combo):
        before = self._version_compare_before
        after = self._version_compare_after
        if before is not None and before.get_active_id():
            self._diff_before = before.get_active_id()
        if after is not None and after.get_active_id():
            self._diff_after = after.get_active_id()
        if self._version_mode == 'diff':
            self._set_version_diff()

    def _populate_version_compare(self, versions):
        """Fill the before/after compare dropdowns from the real revisions.

        Resets to the most useful comparison — the newest revision against
        the one it was refined from — which is what refreshes after a new
        generation. Manual picks persist until the next generation, since
        combo changes do not refresh the history.
        """
        before = self._version_compare_before
        after = self._version_compare_after
        if before is None or after is None:
            return

        keys = [version['key'] for version in versions]
        self._diff_after = keys[-1] if keys else ''
        self._diff_before = self._parent_version_key(self._diff_after, keys)

        for combo in (before, after):
            combo.handler_block_by_func(self.__version_compare_changed_cb)
            combo.remove_all()
            for version in versions:
                combo.append(version['key'], version['label'])
            combo.set_active_id(
                self._diff_before if combo is before else self._diff_after)
            combo.handler_unblock_by_func(self.__version_compare_changed_cb)

        can_compare = len(keys) >= 2
        before.set_sensitive(can_compare)
        after.set_sensitive(can_compare)

    def _parent_version_key(self, version_key, keys):
        """The key to diff against: the recorded parent revision if it is in
        the history, else the previous entry, else the first."""
        if not keys:
            return ''
        revision = self._revision_for_key(version_key)
        if revision is not None and revision.parent_revision_id in keys:
            return revision.parent_revision_id
        if version_key in keys:
            index = keys.index(version_key)
            if index > 0:
                return keys[index - 1]
        return keys[0]

    def _set_versions_mode(self, mode):
        self._version_mode = mode
        if self._version_source_button is not None:
            self._version_source_button.get_style_context().remove_class(
                'create-ai-version-switch-active')
        if self._version_diff_button is not None:
            self._version_diff_button.get_style_context().remove_class(
                'create-ai-version-switch-active')

        if mode == 'source':
            if self._version_source_button is not None:
                self._version_source_button.get_style_context().add_class(
                    'create-ai-version-switch-active')
            self._set_version_source(self._selected_version)
        else:
            if self._version_diff_button is not None:
                self._version_diff_button.get_style_context().add_class(
                    'create-ai-version-switch-active')
            self._set_version_diff()

    def _set_version_source(self, version_key):
        if self._version_title_label is None:
            return

        self._selected_version = version_key
        for card, key in self._version_history_buttons:
            card.get_style_context().remove_class(
                'create-ai-version-card-active')
            if key == version_key:
                card.get_style_context().add_class(
                    'create-ai-version-card-active')

        self._version_title_label.set_text(
            _('Source - %s (read-only)') %
            self._version_label_for_key(version_key))
        self._version_meta_label.set_text(
            _('activity.py • Python • generated version snapshot'))
        self._version_code_label.set_markup(
            self._format_code_markup(
                self._get_version_source(version_key), 'python'))

    def _set_version_diff(self):
        if self._version_title_label is None:
            return

        self._version_title_label.set_text(_('Diff View'))
        before, after = self._get_version_diff_pair()
        if before and after:
            lines = self._get_version_diff_lines()
            added = sum(1 for marker, unused in lines if marker == '+')
            removed = sum(1 for marker, unused in lines if marker == '-')
            self._version_meta_label.set_text(
                _('%(before)s -> %(after)s  •  +%(added)d / -%(removed)d '
                  'lines  •  activity.py') % {
                      'before': self._version_label_for_key(before),
                      'after': self._version_label_for_key(after),
                      'added': added,
                      'removed': removed,
                  })
        else:
            self._version_meta_label.set_text(
                _('Refine this activity at least once to compare two '
                  'versions.'))
        self._version_code_label.set_markup(self._format_diff_markup())

    def _get_version_source(self, version_key):
        source = self._read_revision_source(version_key)
        if source:
            return source
        return _('# No saved source for this version yet.')

    def _get_version_diff_lines(self):
        before, after = self._get_version_diff_pair()
        if before and after:
            before_source = self._get_version_source(before).splitlines()
            after_source = self._get_version_source(after).splitlines()
            lines = []
            for line in difflib.ndiff(before_source, after_source):
                if line.startswith('?'):
                    continue
                marker = line[:1]
                text = line[2:]
                if marker not in ('+', '-'):
                    marker = ' '
                lines.append((marker, text))
            return lines or [(' ', '# No source changes between these '
                                  'versions.')]

        return [(' ', '# Generate an activity and refine it to compare '
                      'versions here.')]

    def _get_version_diff_pair(self):
        revisions = self._get_session_revisions()
        revision_ids = [revision.revision_id for revision in revisions]

        # Prefer the explicit before/after chosen in the compare dropdowns.
        before = self._diff_before
        after = self._diff_after
        if before in revision_ids and after in revision_ids and \
                before != after:
            return before, after

        if len(revisions) < 2:
            return '', ''

        selected = self._selected_version
        if selected not in revision_ids:
            selected = revision_ids[-1]
        index = revision_ids.index(selected)
        if index == 0:
            index = 1
        return revision_ids[index - 1], revision_ids[index]

    def _version_label_for_key(self, version_key):
        for version in self._get_version_history():
            if version['key'] == version_key:
                return version['label']
        return version_key

    def _revision_for_key(self, version_key):
        for revision in self._get_session_revisions():
            if revision.revision_id == version_key:
                return revision
        return None

    def _read_revision_source(self, version_key):
        revision = self._revision_for_key(version_key)
        if revision is None:
            return ''

        if self._generation_result is not None and \
                version_key == self._aod_active_revision_id:
            files = getattr(self._generation_result, 'files', {})
            if isinstance(files, dict):
                source = files.get('activity.py', '')
                if source:
                    return source

        summary = revision.result_summary or {}
        project_path = summary.get('project_path', '')
        if not project_path:
            return ''
        source_path = os.path.join(project_path, 'activity.py')
        try:
            with open(source_path, encoding='utf-8') as source_file:
                return source_file.read()
        except OSError:
            return ''

    def _format_diff_markup(self):
        lines = self._get_version_diff_lines()
        width = len(str(len(lines)))
        markup_lines = []

        for number, (marker, line) in enumerate(lines, 1):
            line_number = self._span(str(number).rjust(width),
                                     self._CODE_COLORS['line_number'])
            if marker == '+':
                sign = self._span('+', self._CODE_COLORS['diff_added'],
                                  bold=True)
                code = self._highlight_python_line(line)
                markup = line_number + self._escape_code_markup('  ') + \
                    sign + self._escape_code_markup(' ') + code + \
                    self._escape_code_markup(
                        ' ' * max(8, 92 - len(line)))
                markup_lines.append(
                    self._background(markup,
                                     self._CODE_COLORS['diff_added_bg']))
            elif marker == '-':
                sign = self._span('-', self._CODE_COLORS['diff_deleted'],
                                  bold=True)
                code = self._highlight_python_line(line)
                markup = line_number + self._escape_code_markup('  ') + \
                    sign + self._escape_code_markup(' ') + code + \
                    self._escape_code_markup(
                        ' ' * max(8, 92 - len(line)))
                markup_lines.append(
                    self._background(markup,
                                     self._CODE_COLORS['diff_deleted_bg']))
            else:
                markup_lines.append(
                    line_number + self._escape_code_markup('    ') +
                    self._highlight_python_line(line))

        return '\n'.join(markup_lines)

    def _format_code_markup(self, code, language):
        lines = code.split('\n')
        width = len(str(max(1, len(lines))))
        markup_lines = []

        for number, line in enumerate(lines, 1):
            line_number = str(number).rjust(width)
            markup_lines.append(
                self._span(line_number, self._CODE_COLORS['line_number']) +
                self._escape_code_markup('  ') +
                self._highlight_code_line(line, language))

        return '\n'.join(markup_lines)

    def _highlight_code_line(self, line, language):
        if language == 'python':
            return self._highlight_python_line(line)
        if language == 'json':
            return self._highlight_json_line(line)
        if language == 'markdown':
            return self._highlight_markdown_line(line)
        return self._escape_code_markup(line)

    def _highlight_python_line(self, line):
        code, comment = self._split_python_comment(line)
        highlighted = self._highlight_python_code(code)
        if comment:
            highlighted += self._span(comment, self._CODE_COLORS['comment'])
        return highlighted

    def _highlight_python_code(self, code):
        token_re = re.compile(
            r'(\"[^\"\\]*(?:\\.[^\"\\]*)*\"|'
            r'\'[^\'\\]*(?:\\.[^\'\\]*)*\'|'
            r'\b\d+(?:\.\d+)?\b|'
            r'\b[A-Za-z_][A-Za-z0-9_]*\b)')
        parts = []
        cursor = 0

        for match in token_re.finditer(code):
            start, end = match.span()
            token = match.group(0)
            parts.append(self._escape_code_markup(code[cursor:start]))
            prefix = code[:start]

            if token.startswith('"') or token.startswith("'"):
                parts.append(self._span(token, self._CODE_COLORS['string']))
            elif token in self._PYTHON_KEYWORDS:
                color = self._CODE_COLORS['keyword']
                if token in ('True', 'False', 'None'):
                    color = self._CODE_COLORS['constant']
                parts.append(self._span(token, color, bold=True))
            elif re.search(r'\bclass\s+$', prefix):
                parts.append(self._span(token, self._CODE_COLORS['class_name'],
                                        bold=True))
            elif re.search(r'\bdef\s+$', prefix):
                parts.append(self._span(token, self._CODE_COLORS['function'],
                                        bold=True))
            elif token in self._PYTHON_TYPES:
                parts.append(self._span(token, self._CODE_COLORS['class_name']))
            elif re.match(r'^\d', token):
                parts.append(self._span(token, self._CODE_COLORS['number']))
            elif start > 0 and code[start - 1] == '.':
                parts.append(self._span(token, self._CODE_COLORS['property']))
            else:
                parts.append(self._escape_code_markup(token))

            cursor = end

        parts.append(self._escape_code_markup(code[cursor:]))
        return ''.join(parts)

    def _highlight_json_line(self, line):
        token_re = re.compile(
            r'(\"[^\"\\]*(?:\\.[^\"\\]*)*\"|'
            r'\b(?:true|false|null)\b|'
            r'-?\b\d+(?:\.\d+)?\b)')
        parts = []
        cursor = 0

        for match in token_re.finditer(line):
            start, end = match.span()
            token = match.group(0)
            parts.append(self._escape_code_markup(line[cursor:start]))
            if token.startswith('"'):
                if line[end:].lstrip().startswith(':'):
                    parts.append(self._span(token,
                                            self._CODE_COLORS['property']))
                else:
                    parts.append(self._span(token,
                                            self._CODE_COLORS['string']))
            elif token in ('true', 'false', 'null'):
                parts.append(self._span(token,
                                        self._CODE_COLORS['constant'],
                                        bold=True))
            else:
                parts.append(self._span(token, self._CODE_COLORS['number']))
            cursor = end

        parts.append(self._escape_code_markup(line[cursor:]))
        return ''.join(parts)

    def _highlight_markdown_line(self, line):
        stripped = line.lstrip()
        if stripped.startswith('#'):
            return self._span(line, self._CODE_COLORS['markdown'], bold=True)
        if stripped.startswith('-'):
            indent = line[:len(line) - len(stripped)]
            return self._escape_code_markup(indent) + \
                self._span(stripped[0], self._CODE_COLORS['keyword'],
                           bold=True) + \
                self._escape_code_markup(stripped[1:])
        return self._escape_code_markup(line)

    def _split_python_comment(self, line):
        quote = None
        escaped = False

        for index, char in enumerate(line):
            if escaped:
                escaped = False
                continue
            if char == '\\':
                escaped = True
                continue
            if quote is not None:
                if char == quote:
                    quote = None
                continue
            if char in ('"', "'"):
                quote = char
                continue
            if char == '#':
                return line[:index], line[index:]

        return line, ''

    def _span(self, text, color, bold=False):
        weight = ' weight="bold"' if bold else ''
        return '<span foreground="%s"%s>%s</span>' % (
            color, weight, self._escape_code_markup(text))

    def _background(self, markup, color):
        return '<span background="%s">%s</span>' % (color, markup)

    def _escape_code_markup(self, text):
        return text.replace('&', '&amp;') \
            .replace('<', '&lt;') \
            .replace('>', '&gt;') \
            .replace('\t', '&#160;&#160;&#160;&#160;') \
            .replace(' ', '&#160;')

    def _create_ask_bar(self):
        bar = Gtk.EventBox()
        bar.get_style_context().add_class('create-ai-ask-bar')
        bar.set_halign(Gtk.Align.CENTER)
        bar.set_size_request(style.zoom(720), -1)

        row = Gtk.HBox(spacing=style.zoom(8))
        row.set_border_width(style.zoom(6))
        bar.add(row)
        row.show()

        mode_group = Gtk.HBox(spacing=0)
        mode_group.get_style_context().add_class('create-ai-ask-mode-group')
        mode_group.set_valign(Gtk.Align.CENTER)
        row.pack_start(mode_group, False, False, 0)
        mode_group.show()

        edit_button = Gtk.Button.new_with_label(_('Edit'))
        self._ask_bar_edit_on = edit_button
        edit_button.set_relief(Gtk.ReliefStyle.NONE)
        edit_button.get_style_context().add_class('create-ai-ask-mode')
        if self._live_edit_enabled:
            edit_button.get_style_context().add_class(
                'create-ai-ask-mode-active')
        edit_button.set_tooltip_text(
            _('Edit mode: click or drag on the preview to pick a target.'))
        edit_button.connect('clicked', self.__live_toggle_clicked_cb, True)
        mode_group.pack_start(edit_button, False, False, 0)
        edit_button.show()

        play_button = Gtk.Button.new_with_label(_('Play'))
        self._ask_bar_edit_off = play_button
        play_button.set_relief(Gtk.ReliefStyle.NONE)
        play_button.get_style_context().add_class('create-ai-ask-mode')
        if not self._live_edit_enabled:
            play_button.get_style_context().add_class(
                'create-ai-ask-mode-active')
        play_button.set_tooltip_text(
            _('Play mode: try the activity like a learner.'))
        play_button.connect('clicked', self.__live_toggle_clicked_cb, False)
        mode_group.pack_start(play_button, False, False, 0)
        play_button.show()

        plus = Gtk.Button()
        plus_icon = Icon(pixel_size=style.SMALL_ICON_SIZE,
                         stroke_color='#c3a6f4',
                         fill_color='#493860',
                         **_sugar_action_icon_kwargs('list-add'))
        plus_icon.show()
        plus.set_image(plus_icon)
        plus.set_relief(Gtk.ReliefStyle.NONE)
        plus.get_style_context().add_class('create-ai-ask-plus')
        plus.set_valign(Gtk.Align.CENTER)
        plus.set_tooltip_text(_('Target the whole activity again'))
        plus.connect('clicked', self.__ask_bar_reset_target_cb)
        row.pack_start(plus, False, False, 0)
        plus.show()
        self._ask_bar_plus = plus

        target = Gtk.Label(self._live_edit_target)
        self._ask_bar_target_label = target
        target.get_style_context().add_class('create-ai-ask-target')
        target.set_valign(Gtk.Align.CENTER)
        target.set_ellipsize(Pango.EllipsizeMode.END)
        target.set_max_width_chars(18)
        target.set_tooltip_text(
            _('Click a part of the preview, or drag across an area, '
              'to change just that part.'))
        row.pack_start(target, False, False, 0)
        target.show()

        entry = Gtk.Entry()
        self._ask_bar_entry = entry
        entry.set_placeholder_text(
            _('Describe a change for the selected part')
            if self._live_edit_enabled else _('Ask anything'))
        entry.set_has_frame(False)
        entry.get_style_context().add_class('create-ai-ask-entry')
        entry.connect('activate', self.__ask_bar_send_cb)
        entry.connect('key-press-event',
                      self.__ask_bar_key_press_event_cb)
        row.pack_start(entry, True, True, 0)
        entry.show()

        reference = Gtk.Button()
        self._ask_bar_reference_button = reference
        reference.set_relief(Gtk.ReliefStyle.NONE)
        reference.get_style_context().add_class(
            'create-ai-ask-reference')
        reference.set_valign(Gtk.Align.CENTER)
        reference.set_tooltip_text(
            _('Add a PNG or JPEG as visual and layout guidance'))
        reference.get_accessible().set_name(_('Add reference image'))
        reference.connect('clicked', self.__reference_image_clicked_cb)
        row.pack_start(reference, False, False, 0)
        reference.show()

        clear_reference = Gtk.Button.new_with_label('×')
        self._ask_bar_reference_clear = clear_reference
        clear_reference.set_relief(Gtk.ReliefStyle.NONE)
        clear_reference.get_style_context().add_class(
            'create-ai-ask-reference-clear')
        clear_reference.set_valign(Gtk.Align.CENTER)
        clear_reference.set_tooltip_text(_('Remove reference image'))
        clear_reference.get_accessible().set_name(_('Remove reference image'))
        clear_reference.set_no_show_all(True)
        clear_reference.connect(
            'clicked', self.__reference_image_clear_cb)
        row.pack_start(clear_reference, False, False, 0)
        clear_reference.hide()
        self._update_reference_image_ui()

        status = Gtk.Label('')
        self._ask_bar_status_label = status
        status.get_style_context().add_class('create-ai-ask-status')
        status.set_valign(Gtk.Align.CENTER)
        status.set_ellipsize(Pango.EllipsizeMode.END)
        status.set_max_width_chars(24)
        row.pack_start(status, False, False, 0)
        status.show()

        send = Gtk.Button()
        self._ask_bar_send_button = send
        send_icon = Icon(pixel_size=style.SMALL_ICON_SIZE,
                         stroke_color='#ffffff',
                         fill_color='#f26440',
                         **_prompt_control_icon_kwargs('send', 'go-up'))
        send_icon.show()
        send.set_image(send_icon)
        send.set_relief(Gtk.ReliefStyle.NONE)
        send.get_style_context().add_class('create-ai-ask-send')
        send.set_valign(Gtk.Align.CENTER)
        send.set_tooltip_text(_('Apply the change'))
        send.connect('clicked', self.__ask_bar_send_cb)
        row.pack_start(send, False, False, 0)
        send.show()

        return bar

    def _set_live_edit_status(self, text):
        if self._live_edit_status_label is not None:
            self._live_edit_status_label.set_text(text)
        if self._ask_bar_status_label is not None:
            self._ask_bar_status_label.set_text(text)
            self._ask_bar_status_label.set_tooltip_text(text or None)

    def _set_reference_status(self, text):
        self._set_live_edit_status(text)
        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text(text)

    def __ask_bar_reset_target_cb(self, button):
        self._set_live_edit_target(_('activity canvas'))
        if self._ask_bar_entry is not None:
            self._ask_bar_entry.grab_focus()

    def __ask_bar_key_press_event_cb(self, entry, event):
        modifiers = Gtk.accelerator_get_default_mod_mask()
        state = event.state & modifiers
        ctrl = state & Gdk.ModifierType.CONTROL_MASK
        shift = state & Gdk.ModifierType.SHIFT_MASK
        paste_key = ctrl and event.keyval in (Gdk.KEY_v, Gdk.KEY_V)
        paste_key = paste_key or (
            shift and event.keyval == Gdk.KEY_Insert)
        if paste_key:
            return self._paste_reference_image_from_clipboard()
        return False

    def _paste_reference_image_from_clipboard(self):
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        try:
            has_image = clipboard.wait_is_image_available()
        except Exception:
            has_image = False
        if not has_image:
            return False
        if self._reference_loading_running or self._reference_analysis_running:
            self._set_reference_status(
                _('Wait for the current reference image to finish.'))
            return True

        self._reference_analysis_serial += 1
        serial = self._reference_analysis_serial
        self._reference_loading_running = True
        self._update_reference_image_ui()
        self._set_reference_status(_('Preparing the pasted image...'))
        clipboard.request_image(
            self.__reference_clipboard_image_received_cb, serial)
        return True

    def __reference_clipboard_image_received_cb(
            self, clipboard, pixbuf, serial):
        if serial != self._reference_analysis_serial:
            return
        if pixbuf is None:
            self._reference_image_loaded_cb(
                serial, None, _('Could not read the pasted image.'))
            return

        def worker():
            try:
                from ui.reference_image import normalize_reference_pixbuf
                reference = normalize_reference_pixbuf(pixbuf)
                error_text = ''
            except Exception as error:
                from llm.reference import sanitize_reference_error
                reference = None
                error_text = sanitize_reference_error(error)
            GObject.idle_add(
                self._reference_image_loaded_cb,
                serial, reference, error_text)

        threading.Thread(target=worker, daemon=True).start()

    def __reference_image_clicked_cb(self, button):
        if self._reference_loading_running or self._reference_analysis_running:
            return
        dialog = Gtk.FileChooserDialog(
            title=_('Add a reference image'),
            parent=self.get_toplevel(),
            action=Gtk.FileChooserAction.OPEN,
        )
        dialog.add_buttons(
            _('Cancel'), Gtk.ResponseType.CANCEL,
            _('Use Image'), Gtk.ResponseType.ACCEPT,
        )
        image_filter = Gtk.FileFilter()
        image_filter.set_name(_('PNG and JPEG images'))
        image_filter.add_mime_type('image/png')
        image_filter.add_mime_type('image/jpeg')
        image_filter.add_pattern('*.png')
        image_filter.add_pattern('*.jpg')
        image_filter.add_pattern('*.jpeg')
        dialog.add_filter(image_filter)
        privacy_note = Gtk.Label(
            _('A normalized copy is sent to a configured vision-capable AI '
              'provider for analysis. The image itself is not saved in '
              'activity history, the generated project, or the XO bundle. '
              'A short text description of its layout may be saved with '
              'the activity request.'))
        privacy_note.set_line_wrap(True)
        privacy_note.set_xalign(0)
        privacy_note.set_margin_start(style.zoom(12))
        privacy_note.set_margin_end(style.zoom(12))
        privacy_note.set_margin_top(style.zoom(8))
        privacy_note.set_margin_bottom(style.zoom(8))
        privacy_note.show()
        dialog.set_extra_widget(privacy_note)
        response = dialog.run()
        filename = dialog.get_filename()
        dialog.destroy()
        if response != Gtk.ResponseType.ACCEPT or not filename:
            return
        self._reference_analysis_serial += 1
        serial = self._reference_analysis_serial
        self._reference_loading_running = True
        self._update_reference_image_ui()
        self._set_reference_status(_('Preparing the reference image...'))

        def worker():
            try:
                from ui.reference_image import normalize_reference_image
                reference = normalize_reference_image(filename)
                error_text = ''
            except Exception as error:
                from llm.reference import sanitize_reference_error
                reference = None
                error_text = sanitize_reference_error(error)
            GObject.idle_add(
                self._reference_image_loaded_cb,
                serial, reference, error_text)

        threading.Thread(target=worker, daemon=True).start()

    def _reference_image_loaded_cb(self, serial, reference, error_text):
        if serial != self._reference_analysis_serial:
            return False
        self._reference_loading_running = False
        if error_text or reference is None:
            logging.warning('Reference image was rejected: %s', error_text)
            self._update_reference_image_ui()
            self._set_reference_status(error_text)
            return False
        self._reference_image = reference
        self._reference_pending_sha = ''
        self._reference_inflight_sha = ''
        self._reference_inflight_job_id = ''
        self._update_reference_image_ui()
        self._set_reference_status(
            _('Reference ready — add an instruction or press Send.'))
        if self._stack.get_visible_child_name() == 'create' and \
                self._prompt_text is not None:
            self._prompt_text.grab_focus()
        elif self._ask_bar_entry is not None:
            self._ask_bar_entry.grab_focus()
        return False

    def __reference_image_clear_cb(self, button):
        if self._reference_loading_running or self._reference_analysis_running:
            return
        self._clear_reference_image()
        self._set_reference_status(_('Reference image removed.'))

    def _clear_reference_image(self):
        self._reference_analysis_serial += 1
        self._reference_image = None
        self._reference_loading_running = False
        self._reference_pending_sha = ''
        self._reference_inflight_sha = ''
        self._reference_inflight_job_id = ''
        self._reference_analysis_running = False
        self._update_reference_image_ui()

    def _update_reference_image_ui(self):
        busy = self._reference_loading_running or \
            self._reference_analysis_running
        buttons = (
            self._prompt_reference_button,
            self._ask_bar_reference_button,
        )
        clear_buttons = (
            self._prompt_reference_clear,
            self._ask_bar_reference_clear,
        )
        thumbnail = None
        if self._reference_image is not None:
            try:
                from ui.reference_image import reference_thumbnail
                thumbnail = reference_thumbnail(
                    self._reference_image, style.zoom(28))
            except Exception:
                logging.exception('Could not show reference thumbnail')
        for button in buttons:
            if button is None:
                continue
            if thumbnail is None:
                icon = Icon(
                    pixel_size=style.SMALL_ICON_SIZE,
                    **_prompt_control_icon_kwargs(
                        'reference', 'insert-image'))
                icon.show()
                if isinstance(button, ToolButton):
                    button.set_icon_widget(icon)
                else:
                    button.set_image(icon)
                tooltip = _(
                    'Add a PNG or JPEG as visual and layout guidance')
            else:
                image = Gtk.Image.new_from_pixbuf(thumbnail)
                image.show()
                if isinstance(button, ToolButton):
                    button.set_icon_widget(image)
                else:
                    button.set_image(image)
                tooltip = _(
                    'Reference: %s') % self._reference_image.source_name
            if isinstance(button, ToolButton):
                button.set_tooltip(tooltip)
            else:
                button.set_tooltip_text(tooltip)
            button.set_sensitive(not busy)
        for clear_button in clear_buttons:
            if clear_button is None:
                continue
            if self._reference_image is None:
                clear_button.hide()
            else:
                clear_button.show()
            clear_button.set_sensitive(not busy)
        for send_button in (
                self._prompt_send_button, self._ask_bar_send_button):
            if send_button is not None:
                send_button.set_sensitive(not busy)

    def __ask_bar_send_cb(self, widget):
        if self._ask_bar_entry is None:
            return

        text = self._ask_bar_entry.get_text().strip()
        if self._reference_loading_running:
            self._set_reference_status(
                _('Wait for the reference image to finish preparing.'))
            return
        reference = self._reference_image
        if not text and reference is None:
            self._ask_bar_entry.grab_focus()
            self._set_live_edit_status(_('Describe the change first.'))
            return

        if reference is not None:
            if not text and self._generation_result is None:
                self._ask_bar_entry.grab_focus()
                self._set_live_edit_status(
                    _('Add what the activity should do before sending this '
                      'reference.'))
                return
            source = 'preview' if self._live_edit_enabled else 'chat'
            self._begin_reference_image_refinement(text, source)
            return

        self._ask_bar_entry.set_text('')
        if self._live_edit_enabled:
            # Edit mode: apply the change to the selected preview target
            # (defaults to the whole canvas when nothing was clicked).
            self._set_live_edit_status(_('Refining the selected part...'))
            self._submit_refinement_from_prompt(text, source='preview')
        else:
            # Play mode: refine the whole activity.  With no activity yet
            # this starts a fresh generation from the prompt.
            self._set_live_edit_status(_('Refining...'))
            self._submit_refinement_from_prompt(text, source='chat')

    def _begin_reference_image_refinement(self, text, source):
        if self._reference_loading_running or \
                self._reference_analysis_running or \
                self._reference_image is None:
            return
        if self._has_active_generation_job():
            self._set_live_edit_status(
                _('Wait for the current generation to finish.'))
            return

        from service.service import get_service

        service = get_service()
        provider_name = self._resolve_generation_provider_name(service)
        selected_provider = self._selected_options['provider']
        if provider_name == selected_provider and provider_name in (
                'gemini', 'openai', 'openrouter'):
            if not self._configure_selected_provider(persist=True):
                return
        candidates = self._reference_image_candidates(service, provider_name)
        if not candidates:
            self._continue_with_unanalyzed_reference(
                text, source,
                _('No separate vision analyzer is configured.'))
            return

        reference = self._reference_image
        serial = self._reference_analysis_serial
        self._reference_analysis_running = True
        self._update_reference_image_ui()
        provider_labels = ', '.join(
            provider.label for unused_name, provider in candidates)
        self._set_reference_status(
            _('Reading the reference with %s...') % provider_labels)

        def worker():
            from llm.providers import ProviderImageUnsupportedError
            brief = ''
            capability_error = ''
            last_error = ''
            for index, (unused_name, candidate) in enumerate(candidates):
                try:
                    brief = candidate.analyze_reference_image(
                        text, reference.data, reference.mime_type)
                    last_error = ''
                    break
                except ProviderImageUnsupportedError as error:
                    # A text-only model (e.g. a non-vision OpenRouter route)
                    # cannot read the image. Remember the cause and try the
                    # next vision-capable provider instead of failing here.
                    capability_error = capability_error or str(error)
                except Exception as error:
                    last_error = str(error)
                    if index < len(candidates) - 1:
                        logging.warning(
                            'Reference image analysis failed with %s; trying '
                            'the next vision provider: %s',
                            getattr(candidate, 'label', candidate),
                            ' '.join(str(error).split()))
            if capability_error and not brief:
                last_error = capability_error
            error_text = last_error or ''
            if error_text:
                from llm.reference import sanitize_reference_error
                error_text = sanitize_reference_error(error_text)
                logging.warning(
                    'Reference image analysis failed: %s', error_text)
            GObject.idle_add(
                self._reference_image_analysis_finished_cb,
                serial, reference.sha256, text, source, brief, error_text)

        threading.Thread(target=worker, daemon=True).start()

    def _reference_image_candidates(self, service, provider_name):
        """Return the ordered chain of vision-capable (name, provider) pairs.

        Starts with the generation provider the user selected; when the
        selected OpenRouter route is text-only (or otherwise fails to read
        the image), the analysis falls back through the other configured
        vision providers so an attached reference still works.  For
        OpenRouter the configured route is followed by known vision-capable
        routes on the same API key.
        """
        order = [provider_name]
        local_policy = self._selected_options.get('policy') in (
            'local', 'strict') or \
            self._selected_options.get('planner') == 'validate'
        if not local_policy:
            for candidate in ('openrouter', 'gemini', 'openai'):
                if candidate not in order:
                    order.append(candidate)
        from llm.providers import OpenAICompatibleProvider
        candidates = []
        seen_models = set()
        for candidate in order:
            try:
                provider = service.resolve_provider(candidate)
            except Exception:
                continue
            if provider is None:
                continue
            supports_images = getattr(
                provider, 'supports_image_input', lambda: False)
            if not supports_images():
                continue
            entries = [(candidate, provider)]
            if candidate == 'openrouter' and \
                    isinstance(provider, OpenAICompatibleProvider):
                for vision_model in _OPENROUTER_VISION_FALLBACK_MODELS:
                    if vision_model == provider.model:
                        continue
                    try:
                        clone = provider.__class__(
                            api_key=getattr(provider, '_api_key', ''),
                            model=vision_model,
                            endpoint=getattr(provider, '_endpoint', None),
                            provider_name=getattr(
                                provider, '_provider_name', 'openrouter'),
                        )
                    except Exception:
                        clone = None
                    if clone is not None and \
                            getattr(clone, 'supports_image_input', lambda: False)():
                        entries.append(('openrouter', clone))
            for name, entry in entries:
                model = getattr(entry, 'model', '')
                if (name, model) in seen_models:
                    continue
                seen_models.add((name, model))
                candidates.append((name, entry))
        return candidates

    def _resolve_reference_image_provider(self, service, provider_name):
        """Resolve a vision provider, with capability fallback for Auto."""
        candidates = [provider_name]
        local_policy = self._selected_options.get('policy') in (
            'local', 'strict') or \
            self._selected_options.get('planner') == 'validate'
        if self._selected_options.get('provider') == 'default' and \
                not local_policy:
            for candidate in ('gemini', 'openrouter', 'openai'):
                if candidate not in candidates:
                    candidates.append(candidate)
        for candidate in candidates:
            try:
                provider = service.resolve_provider(candidate)
            except Exception as error:
                from llm.reference import sanitize_reference_error
                logging.warning(
                    'Could not resolve reference image provider %s: %s',
                    candidate,
                    sanitize_reference_error(error),
                )
                continue
            supports_images = getattr(
                provider, 'supports_image_input', lambda: False)
            if provider is not None and supports_images():
                return candidate, provider
        return provider_name, None

    def _reference_image_analysis_finished_cb(
            self, serial, image_sha, text, source, brief, error_text):
        reference = self._reference_image
        if serial != self._reference_analysis_serial or \
                reference is None or reference.sha256 != image_sha:
            return False
        self._reference_analysis_running = False
        self._update_reference_image_ui()
        if error_text:
            self._continue_with_unanalyzed_reference(
                text, source, error_text)
            return False

        from llm.reference import combine_request_with_reference

        backend_request = combine_request_with_reference(text, brief)
        display_request = (
            _('%s (with reference image)') % text
            if text else _('Use the attached reference image')
        )
        self._reference_pending_sha = image_sha
        if source == 'create':
            self._set_reference_status(_('Reference understood.'))
            self._begin_guided_generation(
                backend_request,
                display_prompt=text,
            )
            return False
        if self._ask_bar_entry is not None:
            self._ask_bar_entry.set_text('')
        self._set_reference_status(_('Applying the reference...'))
        self._submit_refinement_from_prompt(
            backend_request,
            source=source,
            display_refinement=display_request,
        )
        return False

    def _continue_with_unanalyzed_reference(self, text, source,
                                            error_text=''):
        """Never let optional image analysis block activity generation.

        The in-memory image remains attached and is delivered directly to the
        code generator. If the selected route rejects image input, the
        provider adapter retries with the prompt alone. This makes a reference
        useful when possible without making it a prerequisite for building.
        """
        reference = self._reference_image
        if reference is None:
            return

        request = (text or '').strip()
        if not request:
            request = _(
                'Update the activity to follow the attached reference image.')
        detail = self._short_provider_status(error_text) if error_text else ''
        status = _(
            'Continuing with your prompt; the reference remains attached.')
        self._set_reference_status(status)
        if source != 'create':
            self._append_chat_status(
                _('%(status)s %(detail)s') % {
                    'status': status,
                    'detail': detail,
                })

        self._reference_pending_sha = reference.sha256
        if source == 'create':
            self._begin_guided_generation(
                request,
                display_prompt=text or request,
            )
            return

        if self._ask_bar_entry is not None:
            self._ask_bar_entry.set_text('')
        self._submit_refinement_from_prompt(
            request,
            source=source,
            display_refinement=(
                _('%s (with reference image)') % text
                if text else _('Use the attached reference image')),
        )

    def _create_learning_sidebar(self):
        """Build the optional two-direction Activity Tools drawer.

        The earlier Challenges/Reflections/Annotations learning dashboard was
        ignored in child testing.  The approved replacement stays closed
        during normal play and offers only two intentional maker journeys:
        change the activity, or understand how it works.
        """
        panel = Gtk.EventBox()
        panel.get_style_context().add_class('create-ai-learning-sidebar')
        panel.set_size_request(style.zoom(self._SIDEBAR_DEFAULT_WIDTH), -1)

        box = Gtk.VBox(spacing=style.zoom(10))
        box.set_border_width(style.zoom(14))
        panel.add(box)
        box.show()

        header = Gtk.HBox(spacing=style.zoom(8))
        box.pack_start(header, False, False, 0)
        header.show()

        title = Gtk.Label(_('🔧 Activity Tools'))
        self._activity_tools_title_label = title
        title.get_style_context().add_class('create-ai-activity-tools-title')
        title.set_xalign(0)
        header.pack_start(title, True, True, 0)
        title.show()

        close_button = Gtk.Button.new_with_label('×')
        self._activity_tools_close_button = close_button
        close_button.set_relief(Gtk.ReliefStyle.NONE)
        close_button.get_style_context().add_class(
            'create-ai-activity-tools-close')
        close_button.set_size_request(style.zoom(40), style.zoom(40))
        close_button.set_tooltip_text(_('Close Activity Tools'))
        close_button.get_accessible().set_name(_('Close Activity Tools'))
        close_button.connect('clicked', self.__activity_tools_close_cb)
        header.pack_end(close_button, False, False, 0)
        close_button.show()

        stack = Gtk.Stack()
        self._activity_tools_stack = stack
        stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        stack.set_transition_duration(180)
        box.pack_start(stack, True, True, 0)
        stack.show()

        stack.add_named(self._create_activity_tools_home(), 'home')
        stack.add_named(self._create_activity_tools_change_page(), 'change')
        stack.add_named(
            self._create_activity_tools_understand_page(), 'understand')

        self._show_activity_tools_page('home')
        self._refresh_activity_tools()
        panel.show()
        return panel

    def _create_activity_tools_home(self):
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        page = Gtk.VBox(spacing=style.zoom(14))
        page.set_border_width(style.zoom(2))
        scroll.add_with_viewport(page)

        subtitle = Gtk.Label(_('What do you want to do?'))
        subtitle.get_style_context().add_class(
            'create-ai-activity-tools-subtitle')
        subtitle.set_xalign(0)
        page.pack_start(subtitle, False, False, 0)

        change = self._create_activity_tools_choice(
            'view-refresh', _('Change this activity'),
            _('Difficulty, theme, levels, or rules'),
            _('Choose a safe change  ›'), 'change', primary=True)
        self._activity_tools_home_first_button = change
        page.pack_start(change, False, False, 0)
        page.pack_start(self._create_activity_tools_choice(
            'view-source', _('Understand & reflect'),
            _('Try it, notice what happens, and improve it'),
            _('Explore and reflect  ›'), 'understand'), False, False, 0)

        safe = Gtk.EventBox()
        safe.get_style_context().add_class(
            'create-ai-activity-tools-safety')
        safe_box = Gtk.VBox(spacing=style.zoom(5))
        safe_box.set_border_width(style.zoom(12))
        safe.add(safe_box)
        safe_title = Gtk.Label(_('The activity keeps running safely.'))
        safe_title.get_style_context().add_class(
            'create-ai-activity-tools-safety-title')
        safe_title.set_xalign(0)
        safe_box.pack_start(safe_title, False, False, 0)
        safe_note = Gtk.Label(
            _('Nothing changes until you choose and confirm an action. '
              'Validation stays on.'))
        safe_note.get_style_context().add_class(
            'create-ai-activity-tools-safety-note')
        safe_note.set_xalign(0)
        safe_note.set_line_wrap(True)
        safe_note.set_max_width_chars(34)
        safe_box.pack_start(safe_note, False, False, 0)
        page.pack_start(safe, False, False, style.zoom(10))
        scroll.show_all()
        return scroll

    def _create_activity_tools_choice(self, icon_name, title, detail, action,
                                      page, primary=False):
        button = Gtk.Button()
        button.set_relief(Gtk.ReliefStyle.NONE)
        button.get_style_context().add_class('create-ai-activity-tools-choice')
        if primary:
            button.get_style_context().add_class(
                'create-ai-activity-tools-choice-primary')
        button.get_accessible().set_name(title)
        button.set_tooltip_text(detail)
        button.connect('clicked', self.__activity_tools_choice_cb, page)

        row = Gtk.HBox(spacing=style.zoom(12))
        row.set_border_width(style.zoom(12))
        button.add(row)

        symbol = Gtk.Label('↻' if icon_name == 'view-refresh' else '?')
        symbol.get_style_context().add_class(
            'create-ai-activity-tools-choice-symbol')
        if primary:
            symbol.get_style_context().add_class(
                'create-ai-activity-tools-choice-symbol-primary')
        symbol.set_size_request(style.zoom(38), style.zoom(38))
        symbol.set_valign(Gtk.Align.START)
        row.pack_start(symbol, False, False, 0)

        labels = Gtk.VBox(spacing=style.zoom(4))
        row.pack_start(labels, True, True, 0)
        heading = Gtk.Label(title)
        heading.get_style_context().add_class(
            'create-ai-activity-tools-choice-title')
        heading.set_xalign(0)
        labels.pack_start(heading, False, False, 0)
        description = Gtk.Label(detail)
        description.get_style_context().add_class(
            'create-ai-activity-tools-choice-detail')
        description.set_xalign(0)
        description.set_line_wrap(True)
        # Keep the row's natural width small enough for the 1024px layout;
        # Sugar labels wrap readily instead of forcing the canvas aside.
        description.set_max_width_chars(22)
        labels.pack_start(description, False, False, 0)
        action_label = Gtk.Label(action)
        action_label.get_style_context().add_class(
            'create-ai-activity-tools-choice-action')
        action_label.set_xalign(0)
        labels.pack_start(action_label, False, False, style.zoom(3))
        button.show_all()
        return button

    def _create_activity_tools_page_header(self, title, page_name):
        box = Gtk.VBox(spacing=style.zoom(5))
        back = Gtk.Button.new_with_label(_('‹ Activity Tools'))
        back.set_relief(Gtk.ReliefStyle.NONE)
        back.get_style_context().add_class(
            'create-ai-activity-tools-back')
        back.set_halign(Gtk.Align.START)
        back.get_accessible().set_name(_('Back to Activity Tools'))
        back.connect('clicked', self.__activity_tools_back_cb)
        self._activity_tools_back_buttons[page_name] = back
        box.pack_start(back, False, False, 0)
        label = Gtk.Label(title)
        label.get_style_context().add_class(
            'create-ai-activity-tools-page-title')
        label.set_xalign(0)
        box.pack_start(label, False, False, 0)
        box.show_all()
        return box

    def _create_activity_tools_action_button(self, label, callback=None,
                                             primary=False):
        """Create a text action using Sugar's grayscale control language."""
        button = Gtk.Button.new_with_label(label)
        button.get_style_context().add_class(
            'create-ai-activity-tools-action')
        if primary:
            button.get_style_context().add_class(
                'create-ai-activity-tools-action-primary')
        button.set_size_request(-1, style.zoom(45))
        if callback is not None:
            button.connect('clicked', callback)
        button.show()
        return button

    def _create_activity_tools_change_page(self):
        outer = Gtk.VBox(spacing=style.zoom(9))
        outer.pack_start(self._create_activity_tools_page_header(
            _('Change this activity'), 'change'), False, False, 0)

        scroll = Gtk.ScrolledWindow()
        self._activity_tools_change_scroll = scroll
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        page = Gtk.VBox(spacing=style.zoom(10))
        page.set_border_width(style.zoom(2))
        scroll.add_with_viewport(page)
        outer.pack_start(scroll, True, True, 0)

        target_title = Gtk.Label(_('What should change?'))
        target_title.get_style_context().add_class('create-ai-meta-label')
        target_title.set_xalign(0)
        page.pack_start(target_title, False, False, 0)

        whole = Gtk.RadioButton.new_with_label_from_widget(
            None, _('The whole activity'))
        selected = Gtk.RadioButton.new_with_label_from_widget(
            whole, _('The selected preview part'))
        self._activity_tools_whole_target = whole
        self._activity_tools_selected_target = selected
        whole.get_style_context().add_class(
            'create-ai-activity-tools-radio')
        selected.get_style_context().add_class(
            'create-ai-activity-tools-radio')
        page.pack_start(whole, False, False, 0)
        selected_box = Gtk.VBox(spacing=style.zoom(2))
        self._activity_tools_selected_target_box = selected_box
        selected_box.pack_start(selected, False, False, 0)
        selected_label = Gtk.Label('')
        self._activity_tools_selected_target_label = selected_label
        selected_label.get_style_context().add_class('create-ai-meta-note')
        selected_label.set_xalign(0)
        selected_label.set_line_wrap(True)
        selected_label.set_max_width_chars(36)
        selected_box.pack_start(selected_label, False, False, 0)
        page.pack_start(selected_box, False, False, 0)

        preset_title = Gtk.Label(_('Quick changes'))
        preset_title.get_style_context().add_class('create-ai-meta-label')
        preset_title.set_xalign(0)
        page.pack_start(preset_title, False, False, 0)

        presets = Gtk.Grid()
        self._activity_tools_presets_grid = presets
        presets.set_row_spacing(style.zoom(6))
        presets.set_column_spacing(style.zoom(6))
        page.pack_start(presets, False, False, 0)

        selected_preset = Gtk.Label('')
        self._activity_tools_selected_preset_label = selected_preset
        selected_preset.get_style_context().add_class(
            'create-ai-activity-tools-selection')
        selected_preset.set_xalign(0)
        selected_preset.set_line_wrap(True)
        page.pack_start(selected_preset, False, False, 0)

        entry = Gtk.Entry()
        self._activity_tools_change_entry = entry
        entry.get_style_context().add_class(
            'create-ai-activity-tools-entry')
        entry.set_placeholder_text(_('Describe another change…'))
        entry.connect('activate', self.__activity_tools_plan_change_cb)
        entry.connect('changed', self.__activity_tools_input_changed_cb)
        whole.connect('toggled', self.__activity_tools_input_changed_cb)
        selected.connect('toggled', self.__activity_tools_input_changed_cb)
        page.pack_start(entry, False, False, 0)

        confirm = Gtk.Revealer()
        self._activity_tools_change_confirm = confirm
        confirm.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        confirm.connect('notify::child-revealed',
                        self.__activity_tools_confirmation_revealed_cb)
        confirm_box = Gtk.VBox(spacing=style.zoom(7))
        confirm_box.get_style_context().add_class(
            'create-ai-activity-tools-confirm')
        confirm_box.set_border_width(style.zoom(10))
        confirm.add(confirm_box)
        confirm_title = Gtk.Label(_('CHANGE SUMMARY'))
        confirm_title.get_style_context().add_class('create-ai-meta-label')
        confirm_title.set_xalign(0)
        confirm_box.pack_start(confirm_title, False, False, 0)
        summary = Gtk.Label('')
        self._activity_tools_change_summary = summary
        summary.get_style_context().add_class(
            'create-ai-activity-tools-summary')
        summary.set_xalign(0)
        summary.set_line_wrap(True)
        summary.set_max_width_chars(36)
        confirm_box.pack_start(summary, False, False, 0)
        actions = Gtk.HBox(spacing=style.zoom(7))
        actions.pack_start(self._create_activity_tools_action_button(
            _('Cancel'), self.__activity_tools_cancel_change_cb),
            False, False, 0)
        apply_button = self._create_activity_tools_action_button(
            _('Apply this change'), self.__activity_tools_apply_change_cb,
            primary=True)
        self._activity_tools_apply_button = apply_button
        actions.pack_end(apply_button,
            False, False, 0)
        confirm_box.pack_start(actions, False, False, 0)
        page.pack_start(confirm, False, False, 0)

        status = Gtk.Label('')
        self._activity_tools_change_status = status
        status.get_style_context().add_class('create-ai-meta-note')
        status.set_xalign(0)
        status.set_line_wrap(True)
        status.set_max_width_chars(38)
        outer.pack_start(status, False, False, 0)
        plan_button = self._create_activity_tools_action_button(
            _('Review change'), self.__activity_tools_plan_change_cb,
            primary=True)
        outer.pack_end(plan_button, False, False, 0)
        outer.show_all()
        confirm.set_reveal_child(False)
        return outer

    def _create_activity_tools_understand_page(self):
        page = Gtk.VBox(spacing=style.zoom(10))
        page.pack_start(self._create_activity_tools_page_header(
            _('Understand & reflect'), 'understand'), False, False, 0)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        page.pack_start(scroll, True, True, 0)
        content = Gtk.VBox(spacing=style.zoom(9))
        content.set_border_width(style.zoom(2))
        scroll.add_with_viewport(content)

        overview = Gtk.VBox(spacing=style.zoom(8))
        sections = Gtk.VBox(spacing=style.zoom(7))
        self._activity_tools_understand_overview = overview
        self._activity_tools_understand_sections = sections
        content.pack_start(overview, False, False, 0)

        quest = Gtk.EventBox()
        quest.get_style_context().add_class(
            'create-ai-activity-tools-quest')
        quest_box = Gtk.VBox(spacing=style.zoom(8))
        quest_box.set_border_width(style.zoom(11))
        quest.add(quest_box)
        quest_top = Gtk.HBox(spacing=style.zoom(8))
        quest_label = Gtk.Label(_('REFLECTION QUEST'))
        quest_label.get_style_context().add_class('create-ai-meta-label')
        quest_label.set_xalign(0)
        quest_top.pack_start(quest_label, True, True, 0)
        quest_progress = Gtk.Label('')
        self._activity_tools_reflection_step_progress = quest_progress
        quest_progress.get_style_context().add_class(
            'create-ai-activity-tools-quest-progress')
        quest_top.pack_end(quest_progress, False, False, 0)
        quest_box.pack_start(quest_top, False, False, 0)
        quest_title = Gtk.Label('')
        self._activity_tools_reflection_step_title = quest_title
        quest_title.get_style_context().add_class(
            'create-ai-activity-tools-quest-title')
        quest_title.set_xalign(0)
        quest_box.pack_start(quest_title, False, False, 0)
        quest_body = Gtk.Label('')
        self._activity_tools_reflection_step_body = quest_body
        quest_body.get_style_context().add_class(
            'create-ai-activity-tools-quest-body')
        quest_body.set_xalign(0)
        quest_body.set_line_wrap(True)
        quest_body.set_max_width_chars(35)
        quest_box.pack_start(quest_body, False, False, 0)
        quest_actions = Gtk.HBox(spacing=style.zoom(6))
        quest_back = self._create_activity_tools_action_button(
            _('Back'), self.__activity_tools_reflection_back_cb)
        self._activity_tools_reflection_step_back = quest_back
        quest_actions.pack_start(quest_back, False, False, 0)
        quest_next = self._create_activity_tools_action_button(
            _('Next'), self.__activity_tools_reflection_next_cb,
            primary=True)
        self._activity_tools_reflection_step_next = quest_next
        quest_actions.pack_end(quest_next, False, False, 0)
        quest_box.pack_start(quest_actions, False, False, 0)
        content.pack_start(quest, False, False, style.zoom(2))

        reflection = Gtk.EventBox()
        reflection.get_style_context().add_class(
            'create-ai-activity-tools-reflection')
        reflection_box = Gtk.VBox(spacing=style.zoom(8))
        reflection_box.set_border_width(style.zoom(10))
        reflection.add(reflection_box)
        reflection_title = Gtk.Label(_('What did you discover?'))
        reflection_title.get_style_context().add_class(
            'create-ai-activity-tools-card-title')
        reflection_title.set_xalign(0)
        reflection_box.pack_start(reflection_title, False, False, 0)
        reflection_prompt = Gtk.Label(
            _('Explain what happened in your own words. There is no single '
              'right answer.'))
        self._activity_tools_reflection_prompt_label = reflection_prompt
        reflection_prompt.get_style_context().add_class(
            'create-ai-activity-tools-reflection-prompt')
        reflection_prompt.set_xalign(0)
        reflection_prompt.set_line_wrap(True)
        reflection_prompt.set_max_width_chars(35)
        reflection_box.pack_start(reflection_prompt, False, False, 0)
        starters = Gtk.Grid()
        starters.set_row_spacing(style.zoom(5))
        starters.set_column_spacing(style.zoom(5))
        for index, label in enumerate((
                _('I noticed…'), _('I think this happened because…'),
                _('Next time I would…'))):
            button = Gtk.Button.new_with_label(label)
            button.set_relief(Gtk.ReliefStyle.NONE)
            button.get_style_context().add_class(
                'create-ai-activity-tools-starter')
            button.connect('clicked', self.__activity_tools_starter_cb,
                           label[:-1].strip())
            button.set_hexpand(True)
            starters.attach(button, 0, index, 1, 1)
        reflection_box.pack_start(starters, False, False, 0)
        note_scroll = Gtk.ScrolledWindow()
        note_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        note_scroll.set_size_request(-1, style.zoom(88))
        note = Gtk.TextView()
        self._activity_tools_reflection_text = note
        note.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        note.get_style_context().add_class('create-ai-activity-tools-note')
        note_scroll.add(note)
        reflection_box.pack_start(note_scroll, False, False, 0)
        note_actions = Gtk.VBox(spacing=style.zoom(6))
        note_actions.pack_start(self._create_activity_tools_action_button(
            _('Save reflection'), self.__activity_tools_save_note_cb),
            False, False, 0)
        note_actions.pack_start(self._create_activity_tools_action_button(
            _('Turn into a change'), self.__activity_tools_note_to_change_cb,
            primary=True), False, False, 0)
        reflection_box.pack_start(note_actions, False, False, 0)
        note_status = Gtk.Label('')
        self._activity_tools_reflection_status = note_status
        note_status.get_style_context().add_class('create-ai-meta-note')
        note_status.set_xalign(0)
        note_status.set_line_wrap(True)
        reflection_box.pack_start(note_status, False, False, 0)
        notes_box = Gtk.VBox(spacing=style.zoom(4))
        self._activity_tools_notes_box = notes_box
        reflection_box.pack_start(notes_box, False, False, 0)
        content.pack_start(reflection, False, False, style.zoom(3))

        health_toggle = Gtk.Button.new_with_label(_('Activity checks  ›'))
        self._activity_tools_health_toggle = health_toggle
        health_toggle.set_relief(Gtk.ReliefStyle.NONE)
        health_toggle.get_style_context().add_class(
            'create-ai-activity-tools-disclosure')
        health_toggle.connect('clicked', self.__activity_tools_toggle_cb,
                              'health')
        content.pack_start(health_toggle, False, False, 0)
        health_revealer = Gtk.Revealer()
        self._activity_tools_health_revealer = health_revealer
        health_box = Gtk.VBox(spacing=style.zoom(5))
        self._activity_tools_health_box = health_box
        health_revealer.add(health_box)
        content.pack_start(health_revealer, False, False, 0)

        code_toggle = Gtk.Button.new_with_label(_('Important code  ›'))
        self._activity_tools_code_toggle = code_toggle
        code_toggle.set_relief(Gtk.ReliefStyle.NONE)
        code_toggle.get_style_context().add_class(
            'create-ai-activity-tools-disclosure')
        code_toggle.connect('clicked', self.__activity_tools_toggle_cb,
                            'code')
        content.pack_start(code_toggle, False, False, 0)
        code_revealer = Gtk.Revealer()
        self._activity_tools_code_revealer = code_revealer
        code_revealer.add(sections)
        content.pack_start(code_revealer, False, False, 0)
        page.show_all()
        health_revealer.set_reveal_child(False)
        code_revealer.set_reveal_child(False)
        return page

    def __activity_tools_choice_cb(self, button, page):
        self._show_activity_tools_page(page)
        GObject.idle_add(self._focus_activity_tools_page, page)

    def __activity_tools_back_cb(self, button):
        self._show_activity_tools_page('home')
        GObject.idle_add(self._focus_activity_tools_page, 'home')

    def __activity_tools_close_cb(self, button):
        self._set_activity_tools_open(False)

    def __activity_tools_key_press_cb(self, widget, event):
        if self._sidebar_visible and event.keyval == Gdk.KEY_Escape:
            self._set_activity_tools_open(False)
            return True
        return False

    def _show_activity_tools_page(self, page):
        if self._activity_tools_stack is None:
            return
        if page not in ('home', 'change', 'understand'):
            page = 'home'
        self._refresh_activity_tools()
        self._activity_tools_stack.set_visible_child_name(page)

    def _focus_activity_tools_page(self, page):
        if not self._sidebar_visible:
            return False
        target = (self._activity_tools_home_first_button if page == 'home'
                  else self._activity_tools_back_buttons.get(page))
        if target is not None:
            target.grab_focus()
        return False

    def __activity_tools_preset_cb(self, button, label, prompt):
        if self._activity_tools_change_entry is not None:
            self._activity_tools_change_entry.set_text('')
        self._activity_tools_selected_preset = (label, prompt)
        for candidate in self._activity_tools_preset_buttons:
            candidate.get_style_context().remove_class(
                'create-ai-activity-tools-action-selected')
        button.get_style_context().add_class(
            'create-ai-activity-tools-action-selected')
        if self._activity_tools_selected_preset_label is not None:
            self._activity_tools_selected_preset_label.set_text(
                _('Selected: %s') % label)
        self.__activity_tools_input_changed_cb(button)

    def __activity_tools_input_changed_cb(self, widget):
        if widget is self._activity_tools_change_entry and \
                self._activity_tools_change_entry.get_text().strip():
            self._activity_tools_selected_preset = None
            if self._activity_tools_selected_preset_label is not None:
                self._activity_tools_selected_preset_label.set_text('')
            for candidate in self._activity_tools_preset_buttons:
                candidate.get_style_context().remove_class(
                    'create-ai-activity-tools-action-selected')
        if self._activity_tools_reviewed_change is not None:
            self._invalidate_activity_tools_review(
                _('The request or target changed. Review it again before '
                  'applying.'))

    def _current_activity_tools_change(self):
        entry = self._activity_tools_change_entry
        custom_request = entry.get_text().strip() if entry is not None else ''
        preset = self._activity_tools_selected_preset
        request = custom_request or (preset[1] if preset else '')
        request_label = custom_request or (preset[0] if preset else '')
        selected = self._activity_tools_selected_target is not None and \
            self._activity_tools_selected_target.get_active() and \
            self._has_specific_live_edit_target()
        target = self._live_edit_target if selected else _('the whole activity')
        plan = getattr(self._generation_result, 'plan', None)
        source_hash = plan.get('source_hash', '') \
            if isinstance(plan, dict) else ''
        return {
            'request': request,
            'request_label': request_label,
            'source': 'preview' if selected else 'activity-tools',
            'target': target,
            'result_token': (id(self._generation_result), source_hash),
        }

    def _invalidate_activity_tools_review(self, status=''):
        self._activity_tools_reviewed_change = None
        self._activity_tools_confirmation_serial += 1
        if self._activity_tools_change_confirm is not None:
            self._activity_tools_change_confirm.set_reveal_child(False)
        if status:
            self._set_activity_tools_change_status(status)

    def _invalidate_activity_tools_review_if_stale(self):
        reviewed = self._activity_tools_reviewed_change
        if reviewed is None:
            return
        if reviewed != self._current_activity_tools_change():
            self._invalidate_activity_tools_review(
                _('The activity, request, or target changed. Review the '
                  'change again.'))

    def __activity_tools_plan_change_cb(self, button):
        entry = self._activity_tools_change_entry
        change = self._current_activity_tools_change()
        request = change['request']
        if self._generation_result is None:
            self._set_activity_tools_change_status(
                _('Generate an activity before changing it.'))
            return
        if self._has_active_generation_job():
            self._set_activity_tools_change_status(
                _('Wait for the current generation to finish.'))
            return
        if not request:
            self._set_activity_tools_change_status(
                _('Choose a quick change or describe one first.'))
            if entry is not None:
                entry.grab_focus()
            return
        target = change['target']
        self._activity_tools_change_summary.set_text(
            _('Change %(target)s:\n%(request)s\n\nThe current working '
              'version stays safe unless the new version passes its checks.')
            % {'target': target, 'request': change['request_label']})
        self._activity_tools_reviewed_change = change
        self._activity_tools_confirmation_serial += 1
        serial = self._activity_tools_confirmation_serial
        self._activity_tools_change_confirm.set_reveal_child(True)
        self._set_activity_tools_change_status(
            _('Review the change before applying it.'))
        GObject.idle_add(
            self._focus_activity_tools_confirmation, serial)

    def __activity_tools_confirmation_revealed_cb(self, revealer, pspec):
        if revealer.get_child_revealed():
            self._scroll_activity_tools_confirmation(
                self._activity_tools_confirmation_serial)

    def _activity_tools_confirmation_is_current(self, serial):
        return serial == self._activity_tools_confirmation_serial and \
            self._activity_tools_reviewed_change is not None and \
            self._activity_tools_change_confirm is not None and \
            self._activity_tools_change_confirm.get_reveal_child()

    def _scroll_activity_tools_confirmation(self, serial):
        if not self._activity_tools_confirmation_is_current(serial):
            return False
        scroll = self._activity_tools_change_scroll
        if scroll is not None:
            adjustment = scroll.get_vadjustment()
            adjustment.set_value(max(
                adjustment.get_lower(),
                adjustment.get_upper() - adjustment.get_page_size()))
        return False

    def _focus_activity_tools_confirmation(self, serial):
        if not self._activity_tools_confirmation_is_current(serial):
            return False
        self._scroll_activity_tools_confirmation(serial)
        if self._activity_tools_apply_button is not None:
            self._activity_tools_apply_button.grab_focus()
        return False

    def __activity_tools_cancel_change_cb(self, button):
        self._invalidate_activity_tools_review()
        self._set_activity_tools_change_status(_('Change cancelled.'))

    def __activity_tools_apply_change_cb(self, button):
        current = self._current_activity_tools_change()
        reviewed = self._activity_tools_reviewed_change
        if not current['request'] or self._generation_result is None or \
                self._has_active_generation_job():
            self.__activity_tools_plan_change_cb(button)
            return
        if reviewed is None or reviewed != current:
            self._invalidate_activity_tools_review(
                _('Review the current request and target before applying.'))
            self.__activity_tools_plan_change_cb(button)
            return
        self._invalidate_activity_tools_review()
        self._set_activity_tools_change_status(_('Applying the change…'))
        self._submit_refinement_from_prompt(
            reviewed['request'], source=reviewed['source'])
        self._set_activity_tools_open(False)

    def _set_activity_tools_change_status(self, text):
        if self._activity_tools_change_status is not None:
            self._activity_tools_change_status.set_text(text)

    def _has_specific_live_edit_target(self):
        target = (self._live_edit_target or '').strip()
        return bool(target and target != _('activity canvas'))

    def _refresh_activity_tools(self):
        """Refresh availability and local explanations from accepted state."""
        has_result = self._generation_result is not None
        if self._sidebar_toggle_button is not None:
            self._sidebar_toggle_button.set_sensitive(
                has_result and not self._has_active_generation_job())
        specific_target = self._has_specific_live_edit_target()
        if self._activity_tools_selected_target_box is not None:
            self._activity_tools_selected_target_box.set_no_show_all(
                not (has_result and specific_target))
            self._activity_tools_selected_target_box.set_visible(
                has_result and specific_target)
        if self._activity_tools_selected_target is not None:
            self._activity_tools_selected_target.set_sensitive(
                has_result and specific_target)
            if not specific_target and \
                    self._activity_tools_selected_target.get_active() and \
                    self._activity_tools_whole_target is not None:
                self._activity_tools_whole_target.set_active(True)
        if self._activity_tools_selected_target_label is not None:
            self._activity_tools_selected_target_label.set_text(
                (_('Selected: %s') % self._live_edit_target)
                if specific_target else
                _('Select a preview part in Edit mode to target it here.'))
        self._refresh_activity_tools_presets()
        self._invalidate_activity_tools_review_if_stale()
        self._refresh_activity_tools_understand()

    def _refresh_activity_tools_presets(self):
        grid = self._activity_tools_presets_grid
        if grid is None:
            return
        result = self._generation_result
        plan = result.plan if result is not None and \
            isinstance(result.plan, dict) else {}
        files = getattr(result, 'files', {}) if result is not None else {}
        source = files.get('activity.py', '') if isinstance(files, dict) else ''
        presets = _activity_tools_presets(plan, source)
        labels = [label for label, prompt in presets]
        current_labels = [button.get_label()
                          for button in self._activity_tools_preset_buttons]
        if labels == current_labels:
            return
        self._clear_box(grid)
        self._activity_tools_preset_buttons = []
        self._activity_tools_selected_preset = None
        if self._activity_tools_selected_preset_label is not None:
            self._activity_tools_selected_preset_label.set_text('')
        for index, (label, prompt) in enumerate(presets):
            button = self._create_activity_tools_action_button(label)
            button.connect('clicked', self.__activity_tools_preset_cb,
                           label, prompt)
            button.set_hexpand(True)
            grid.attach(button, 0, index, 1, 1)
            self._activity_tools_preset_buttons.append(button)
        grid.show_all()

    def _clear_box(self, box):
        if box is None:
            return
        for child in box.get_children():
            child.destroy()

    def _activity_tools_info_card(self, title, text):
        card = Gtk.EventBox()
        card.get_style_context().add_class('create-ai-learning-card')
        box = Gtk.VBox(spacing=style.zoom(4))
        box.set_border_width(style.zoom(9))
        card.add(box)
        heading = Gtk.Label(title)
        heading.get_style_context().add_class('create-ai-meta-label')
        heading.set_xalign(0)
        box.pack_start(heading, False, False, 0)
        body = Gtk.Label(text)
        body.get_style_context().add_class('create-ai-meta-note')
        body.set_xalign(0)
        body.set_line_wrap(True)
        body.set_max_width_chars(36)
        box.pack_start(body, False, False, 0)
        card.show_all()
        return card

    def _refresh_activity_tools_understand(self):
        overview = self._activity_tools_understand_overview
        sections_box = self._activity_tools_understand_sections
        if overview is None or sections_box is None:
            return
        self._clear_box(overview)
        self._clear_box(sections_box)
        self._clear_box(self._activity_tools_health_box)
        self._clear_box(self._activity_tools_notes_box)
        result = self._generation_result
        if result is None:
            overview.pack_start(self._activity_tools_info_card(
                _('Generate an activity first'),
                _('Its learning purpose, visible behavior, and important '
                  'code will appear here.')), False, False, 0)
            overview.show_all()
            return

        plan = result.plan if isinstance(result.plan, dict) else {}
        goal = plan.get('learner_goal') or plan.get('summary') or \
            getattr(result.spec, 'prompt', '')
        overview.pack_start(self._activity_tools_info_card(
            _('Learning purpose'), str(goal)), False, False, 0)
        overview.pack_start(self._activity_tools_info_card(
            _('How this activity works'),
            _activity_student_explanation(plan)), False, False, 0)
        reflection_prompts = _activity_reflection_prompts(plan)
        self._set_activity_tools_reflection_step(reflection_prompts)
        if self._activity_tools_reflection_prompt_label is not None:
            self._activity_tools_reflection_prompt_label.set_text(
                _('%s\n\nUse a starter below, or write your own thought.')
                % reflection_prompts[2])

        source = ''
        files = getattr(result, 'files', None)
        if isinstance(files, dict):
            source = files.get('activity.py', '') or ''
        try:
            from generation.reflect import analyze_source
            analysis = analyze_source(source, plan)
        except Exception:
            logging.exception('Activity Tools source analysis failed')
            analysis = {'sections': []}
        sections = analysis.get('sections') or []
        if not sections:
            placeholder = Gtk.Label(
                _('Important code could not be mapped, but the learning '
                  'overview above is still available.'))
            placeholder.get_style_context().add_class('create-ai-meta-note')
            placeholder.set_xalign(0)
            placeholder.set_line_wrap(True)
            placeholder.set_max_width_chars(36)
            sections_box.pack_start(placeholder, False, False, 0)
        for section in sections:
            title = section.get('title', _('Code section'))
            start = section.get('line_start', 0)
            end = section.get('line_end', start)
            line_text = (_('lines %(start)d–%(end)d') % {
                'start': start, 'end': end}) if end != start else \
                (_('line %d') % start)
            button = Gtk.Button()
            button.set_relief(Gtk.ReliefStyle.NONE)
            button.get_style_context().add_class(
                'create-ai-activity-tools-code')
            button.set_tooltip_text(
                _('Open this section in Review: %s') % line_text)
            button.get_accessible().set_name(
                _('%(title)s, %(lines)s') % {
                    'title': title, 'lines': line_text})
            content = Gtk.VBox(spacing=style.zoom(3))
            content.set_border_width(style.zoom(8))
            button.add(content)
            label = Gtk.Label('%s · %s' % (title, line_text))
            label.get_style_context().add_class('create-ai-meta-label')
            label.set_xalign(0)
            content.pack_start(label, False, False, 0)
            explanation = Gtk.Label(section.get('explanation', ''))
            explanation.get_style_context().add_class('create-ai-meta-note')
            explanation.set_xalign(0)
            explanation.set_line_wrap(True)
            explanation.set_max_width_chars(35)
            content.pack_start(explanation, False, False, 0)
            button.connect(
                'clicked', self.__activity_tools_code_section_cb, section)
            sections_box.pack_start(button, False, False, 0)
        for label, status in _activity_health_rows(plan):
            row = Gtk.HBox(spacing=style.zoom(6))
            row.get_style_context().add_class(
                'create-ai-activity-tools-health-row')
            name = Gtk.Label(label)
            name.set_xalign(0)
            row.pack_start(name, True, True, style.zoom(6))
            value = Gtk.Label(status)
            value.get_style_context().add_class(
                'create-ai-activity-tools-health-status')
            row.pack_end(value, False, False, style.zoom(6))
            self._activity_tools_health_box.pack_start(
                row, False, False, 0)
        for note in self._get_activity_tools_reflections():
            text = str(note.get('content', '')).strip()
            if text:
                self._activity_tools_notes_box.pack_start(
                    self._activity_tools_info_card(
                        _('Your saved reflection'),
                                                   text), False, False, 0)
        overview.show_all()
        sections_box.show_all()
        if self._activity_tools_health_box is not None:
            self._activity_tools_health_box.show_all()
        if self._activity_tools_notes_box is not None:
            self._activity_tools_notes_box.show_all()

    def _set_activity_tools_reflection_step(self, prompts=None):
        result = self._generation_result
        plan = result.plan if result is not None and \
            isinstance(result.plan, dict) else {}
        prompts = prompts or _activity_reflection_prompts(plan)
        titles = (_('Try it'), _('Notice'), _('Explain'), _('Imagine'))
        count = min(len(titles), len(prompts))
        if not count:
            return
        index = max(0, min(
            self._activity_tools_reflection_step_index, count - 1))
        self._activity_tools_reflection_step_index = index
        if self._activity_tools_reflection_step_progress is not None:
            self._activity_tools_reflection_step_progress.set_text(
                _('%(step)d of %(count)d') % {
                    'step': index + 1, 'count': count})
        if self._activity_tools_reflection_step_title is not None:
            self._activity_tools_reflection_step_title.set_text(
                '%d · %s' % (index + 1, titles[index]))
        if self._activity_tools_reflection_step_body is not None:
            self._activity_tools_reflection_step_body.set_text(
                prompts[index])
        if self._activity_tools_reflection_step_back is not None:
            self._activity_tools_reflection_step_back.set_sensitive(index > 0)
        if self._activity_tools_reflection_step_next is not None:
            self._activity_tools_reflection_step_next.set_label(
                _('Write what you discovered ↓')
                if index == count - 1 else _('Next →'))

    def __activity_tools_reflection_back_cb(self, button):
        if self._activity_tools_reflection_step_index > 0:
            self._activity_tools_reflection_step_index -= 1
        self._set_activity_tools_reflection_step()

    def __activity_tools_reflection_next_cb(self, button):
        if self._activity_tools_reflection_step_index < 3:
            self._activity_tools_reflection_step_index += 1
            self._set_activity_tools_reflection_step()
            return
        if self._activity_tools_reflection_text is not None:
            self._activity_tools_reflection_text.grab_focus()

    def __activity_tools_toggle_cb(self, button, section):
        revealer = (self._activity_tools_health_revealer
                    if section == 'health' else
                    self._activity_tools_code_revealer)
        if revealer is None:
            return
        reveal = not revealer.get_reveal_child()
        revealer.set_reveal_child(reveal)
        title = _('Activity checks') if section == 'health' else \
            _('Important code')
        button.set_label('%s  %s' % (title, '⌄' if reveal else '›'))

    def _activity_tools_reflection_value(self):
        view = self._activity_tools_reflection_text
        if view is None:
            return ''
        buffer_ = view.get_buffer()
        return buffer_.get_text(
            buffer_.get_start_iter(), buffer_.get_end_iter(), True).strip()

    def __activity_tools_starter_cb(self, button, starter):
        view = self._activity_tools_reflection_text
        if view is None:
            return
        buffer_ = view.get_buffer()
        text = self._activity_tools_reflection_value()
        buffer_.set_text((text + '\n' if text else '') + starter + ' ')
        view.grab_focus()
        buffer_.place_cursor(buffer_.get_end_iter())

    def _activity_tools_revision_key(self):
        if self._aod_active_revision_id:
            return self._aod_active_revision_id
        plan = getattr(self._generation_result, 'plan', {})
        return str(plan.get('source_hash', 'current')) \
            if isinstance(plan, dict) else 'current'

    def _get_activity_tools_reflections(self):
        key = self._activity_tools_revision_key()
        if self._aod_session_id and self._aod_active_revision_id:
            try:
                from service.service import get_service
                return get_service().get_reflections(
                    self._aod_session_id, self._aod_active_revision_id)
            except Exception:
                logging.exception('Could not load Activity Tools notes')
        return [dict(item) for item in
                self._activity_tools_reflection_notes.get(key, [])]

    def __activity_tools_save_note_cb(self, button):
        text = self._activity_tools_reflection_value()
        if not text:
            self._activity_tools_reflection_status.set_text(
                _('Write an observation first.'))
            return
        saved = None
        if self._aod_session_id and self._aod_active_revision_id:
            try:
                from service.service import get_service
                saved = get_service().save_reflection(
                    self._aod_session_id, self._aod_active_revision_id, text)
            except Exception:
                logging.exception('Could not save Activity Tools note')
        if saved is None:
            key = self._activity_tools_revision_key()
            saved = {'content': text, 'created_at': time.time()}
            self._activity_tools_reflection_notes.setdefault(key, []).append(
                saved)
        self._activity_tools_reflection_status.set_text(
            _('Saved with this activity version.'))
        self._activity_tools_reflection_text.get_buffer().set_text('')
        self._refresh_activity_tools_understand()

    def __activity_tools_note_to_change_cb(self, button):
        text = self._activity_tools_reflection_value()
        if not text:
            self._activity_tools_reflection_status.set_text(
                _('Write an observation first.'))
            return
        prompt = (_('Improve the existing activity based on this learner '
                    'observation: “%(note)s”. Diagnose the underlying cause, '
                    'make the smallest complete fix, and keep the rest of '
                    'the activity working.') % {'note': text})
        if self._activity_tools_change_entry is not None:
            self._activity_tools_change_entry.set_text('')
        self._activity_tools_selected_preset = (
            _('From your observation'), prompt)
        if self._activity_tools_selected_preset_label is not None:
            self._activity_tools_selected_preset_label.set_text(
                _('Selected: From your observation'))
        self._show_activity_tools_page('change')

    def __activity_tools_code_section_cb(self, button, section):
        self._set_activity_tools_open(False)
        self._set_review_file('activity_py')
        self._select_studio_tab('review')
        GObject.idle_add(
            self._scroll_review_to_line, section.get('line_start', 1))

    def _scroll_review_to_line(self, line_number):
        if self._review_source_scroll is None or \
                self._generation_result is None:
            return False
        files = getattr(self._generation_result, 'files', {})
        source = files.get('activity.py', '') if isinstance(files, dict) else ''
        line_count = max(1, source.count('\n') + 1)
        fraction = max(0.0, min(1.0,
                                (max(1, line_number) - 1) / line_count))
        adjustment = self._review_source_scroll.get_vadjustment()
        upper = max(0.0, adjustment.get_upper() - adjustment.get_page_size())
        adjustment.set_value(upper * fraction)
        return False

    def _update_sidebar_learning(self, result, plan, previous_source=''):
        """Compatibility hook: refresh the approved Activity Tools content."""
        self._refresh_activity_tools()

    def _create_studio_tab(self, label, active):
        button = Gtk.Button.new_with_label(label)
        button.set_relief(Gtk.ReliefStyle.NONE)
        button.get_style_context().add_class('create-ai-studio-tab')
        if active:
            button.get_style_context().add_class('create-ai-studio-tab-active')
        button.show()
        return button

    def _create_action_pill(self, label, tab_name):
        """A soft pill that navigates to a studio tab when clicked."""
        pill = Gtk.Button.new_with_label(label)
        pill.set_relief(Gtk.ReliefStyle.NONE)
        pill.get_style_context().add_class('create-ai-soft-pill')
        pill.connect(
            'clicked', lambda *_a: self._select_studio_tab(tab_name))
        pill.show()
        return pill

    def _create_live_toggle_button(self, label, enabled):
        button = Gtk.Button.new_with_label(label)
        button.set_relief(Gtk.ReliefStyle.NONE)
        button.get_style_context().add_class('create-ai-live-toggle')
        if enabled == self._live_edit_enabled:
            button.get_style_context().add_class('create-ai-live-toggle-active')
        button.connect('clicked', self.__live_toggle_clicked_cb, enabled)
        button.show()
        return button

    def _create_plain_button(self, label, callback):
        button = Gtk.Button.new_with_label(label)
        button.get_style_context().add_class('create-ai-studio-button')
        if callback is not None:
            button.connect('clicked', callback)
        button.show()
        return button

    def _create_primary_button(self, label, callback=None):
        button = Gtk.Button.new_with_label(label)
        button.get_style_context().add_class('create-ai-studio-primary')
        if callback is not None:
            button.connect('clicked', callback)
        button.show()
        return button

    def _ensure_css(self):
        if CreateAIActivityPanel._css_loaded:
            return

        from ui.theme import get_css

        # The panel is also runnable from a desktop checkout where the host
        # icon theme may otherwise substitute coloured GNOME/Web-style icons.
        # Prefer Sugar's recolourable SVG action icons whenever they are
        # installed; inside Sugar this path is already part of the theme.
        sugar_icon_path = '/usr/share/icons/sugar'
        if os.path.isdir(sugar_icon_path):
            Gtk.IconTheme.get_default().prepend_search_path(sugar_icon_path)

        css_provider = Gtk.CssProvider()
        css_provider.load_from_data(get_css().encode('utf-8'))
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        CreateAIActivityPanel._css_loaded = True

    def _reset_prompt(self):
        if self._prompt_text is not None:
            self._set_prompt_placeholder()
        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text('')

    def _set_prompt_placeholder(self):
        if self._prompt_text is None:
            return

        self._prompt_is_placeholder = False
        self._prompt_text.get_buffer().set_text('')
        if self._prompt_char_label is not None:
            self._prompt_char_label.set_text('')

    def _clear_prompt_placeholder(self):
        self._prompt_is_placeholder = False

    def _get_prompt_text(self):
        if self._prompt_text is None:
            return ''

        text_buffer = self._prompt_text.get_buffer()
        start, end = text_buffer.get_bounds()
        return text_buffer.get_text(start, end, True).strip()

    def _set_prompt_text(self, text):
        if self._prompt_text is None:
            return

        self._prompt_is_placeholder = False
        text_buffer = self._prompt_text.get_buffer()
        text_buffer.set_text(text)
        end = text_buffer.get_end_iter()
        text_buffer.place_cursor(end)

    def append_prompt_text(self, text):
        if self._prompt_text is None or not text:
            return

        current = self._get_prompt_text()
        if current:
            text = current + text
        self._set_prompt_text(text)
        self.focus_prompt()
        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text('')

    def focus_prompt(self):
        GObject.idle_add(self.__focus_prompt_text)

    def _set_studio_prompt(self, prompt):
        full_prompt = prompt.strip()
        if not full_prompt:
            full_prompt = _('learning activity')

        prompt = full_prompt
        if len(prompt) > 36:
            prompt = prompt[:33] + '...'
        for label in self._studio_prompt_labels:
            label.set_text(prompt)

    def _set_live_edit_target(self, target, is_region=False, kind=None):
        target = target.strip() if isinstance(target, str) else ''
        if not target:
            target = _('activity canvas')
        if kind is None:
            kind = 'region' if is_region else 'widget'
        self._live_edit_target = target
        self._live_edit_target_is_region = (kind == 'region')
        self._live_edit_target_kind = kind
        if self._live_edit_target_label is not None:
            self._live_edit_target_label.set_text(
                _('Preview target: %s') % target)
        if self._ask_bar_target_label is not None:
            self._ask_bar_target_label.set_text(target)
        self._set_live_edit_status(_('Target selected: %s') % target)
        self._refresh_activity_tools()

    def _attach_live_edit_handlers_to_preview(self, canvas, toolbar):
        """Walk the live preview widget tree and attach click-to-select handlers."""
        self._detach_live_edit_handlers()
        if isinstance(toolbar, Gtk.Widget):
            self._walk_and_attach_live_edit(toolbar, in_toolbar=True)
        if isinstance(canvas, Gtk.Widget):
            self._walk_and_attach_live_edit(canvas, in_toolbar=False)

    def _detach_live_edit_handlers(self):
        if self._live_edit_highlighted is not None:
            try:
                self._live_edit_highlighted.get_style_context().remove_class(
                    'live-edit-selected')
            except Exception:
                pass
            self._live_edit_highlighted = None
        for widget, handler_id in self._live_edit_handler_ids:
            try:
                widget.disconnect(handler_id)
            except Exception:
                pass
        self._live_edit_handler_ids = []
        self._live_edit_targets = []

    def _walk_and_attach_live_edit(self, widget, in_toolbar=False, depth=0):
        if depth > 12:
            return
        desc = self._describe_widget_for_live_edit(widget, in_toolbar)
        if desc:
            # Leaf/interactive widget — attach handler and stop recursing
            self._live_edit_targets.append((widget, desc))
            try:
                widget.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
                hid = widget.connect(
                    'button-press-event',
                    self.__live_edit_widget_press_cb,
                    desc,
                )
                self._live_edit_handler_ids.append((widget, hid))
            except Exception:
                pass
            return  # Don't recurse into interactive widget's internal children
        # Container widget — recurse into children
        if isinstance(widget, Gtk.Toolbar):
            for i in range(widget.get_n_items()):
                item = widget.get_nth_item(i)
                if item is not None:
                    self._walk_and_attach_live_edit(item, True, depth + 1)
        elif isinstance(widget, Gtk.ToolItem):
            child = widget.get_child()
            if child is not None:
                self._walk_and_attach_live_edit(child, True, depth + 1)
        elif isinstance(widget, Gtk.Notebook):
            for i in range(widget.get_n_pages()):
                page = widget.get_nth_page(i)
                if page is not None:
                    self._walk_and_attach_live_edit(page, False, depth + 1)
        elif isinstance(widget, Gtk.Stack):
            visible = widget.get_visible_child()
            if visible is not None:
                self._walk_and_attach_live_edit(visible, False, depth + 1)
        elif hasattr(widget, 'get_children'):
            try:
                children = widget.get_children()
            except Exception:
                return
            for child in children:
                self._walk_and_attach_live_edit(child, in_toolbar, depth + 1)

    def _describe_widget_for_live_edit(self, widget, in_toolbar):
        """Return a human-readable target name for a widget, or None to skip."""
        if isinstance(widget, Gtk.DrawingArea):
            return _('drawing canvas')
        if isinstance(widget, Gtk.ToolButton):
            tip = (widget.get_tooltip_text() or '').strip()
            lbl = (widget.get_label() or '').strip()
            name = tip or lbl
            return (_('toolbar: %s') % name) if name else _('toolbar button')
        if isinstance(widget, Gtk.SpinButton):
            return _('number input')
        if isinstance(widget, Gtk.Button):
            lbl = (widget.get_label() or '').strip()
            tip = (widget.get_tooltip_text() or '').strip()
            name = lbl or tip
            if name:
                return ((_('toolbar button: %s') % name)
                        if in_toolbar
                        else (_('button: %s') % name[:40]))
            return _('toolbar button') if in_toolbar else _('button')
        if isinstance(widget, Gtk.Entry):
            ph = (widget.get_placeholder_text() or '').strip()
            return (_('input: %s') % ph[:40]) if ph else _('text input')
        if isinstance(widget, Gtk.TextView):
            return _('text area')
        if isinstance(widget, Gtk.Scale):
            return _('slider')
        if isinstance(widget, Gtk.Label):
            text = (widget.get_text() or '').strip()
            if text and not text.startswith('<') and len(text) > 2:
                return _('label: %s') % text[:30]
            return None
        from sugar3.graphics.toolbarbox import ToolbarBox
        if isinstance(widget, (Gtk.Toolbar, ToolbarBox)):
            return _('activity toolbar')
        if isinstance(widget, Gtk.Grid):
            return _('grid')
        return None

    def __live_edit_widget_press_cb(self, widget, event, description):
        if not self._live_edit_enabled:
            return False
        # Mark this press as handled so the outer shell's generic
        # 'activity canvas' handler does not overwrite the target, but
        # still return False so the activity itself reacts to the click.
        self._live_edit_press_handled = True
        GObject.idle_add(self.__clear_live_edit_press_flag)
        self._set_live_edit_target(description)
        self._highlight_live_edit_widget(widget)
        return False

    def _highlight_live_edit_widget(self, widget):
        if self._live_edit_highlighted is not None:
            try:
                self._live_edit_highlighted.get_style_context().remove_class(
                    'live-edit-selected')
            except Exception:
                pass
        self._live_edit_highlighted = widget
        if widget is None:
            return
        try:
            widget.get_style_context().add_class('live-edit-selected')
        except Exception:
            pass

    def _focus_live_edit_entry(self):
        # Describing the change happens in the chat / ask bar now, so
        # send focus there once a target is picked on the preview.
        if self._ask_bar_entry is not None:
            self._ask_bar_entry.grab_focus()
        elif self._live_edit_entry is not None:
            self._live_edit_entry.grab_focus()

    def _focus_live_preview_canvas(self):
        """Focus the previewed canvas so keyboard controls reach it."""
        canvas = self._live_preview_canvas
        if canvas is not None and not self._live_edit_enabled:
            try:
                canvas.grab_focus()
            except Exception:
                logging.exception('Could not focus preview canvas')
        return False

    def __preview_canvas_focus_cb(self, widget, event):
        # A click means the learner wants to play: take focus so key events
        # start flowing. Return False so the activity's own click handler
        # still runs.
        try:
            widget.grab_focus()
        except Exception:
            logging.exception('Could not focus preview canvas on click')
        return False

    def __preview_key_event_cb(self, widget, event):
        # The focused canvas already gets key events directly. Forward the
        # ones it did not consume to the previewed activity instance so
        # handlers connected on the activity window (self) also fire — that
        # window is never shown in the preview, so it never sees keys itself.
        activity = self._live_preview_activity
        if activity is None:
            return False
        signal = ('key-press-event'
                  if event.type == Gdk.EventType.KEY_PRESS
                  else 'key-release-event')
        try:
            # PyGObject gives this callback a specialized EventKey override,
            # while g_signal_emit expects the boxed base GdkEvent. Passing the
            # override directly raises a conversion TypeError on real key
            # presses. Copy the useful fields into a base event before
            # forwarding it to handlers connected on the hidden activity.
            forwarded = Gdk.Event.new(event.type)
            for field in (
                    'keyval', 'state', 'hardware_keycode', 'group', 'time',
                    'is_modifier', 'string', 'length', 'window',
                    'send_event'):
                try:
                    setattr(forwarded, field, getattr(event, field))
                except (AttributeError, TypeError, ValueError):
                    pass
            activity.emit(signal, forwarded)
        except Exception:
            logging.exception('Could not forward key to preview activity')
        return False

    def __preview_shell_press_cb(self, shell, event):
        if not self._live_edit_enabled or event.button != 1:
            return False
        self._select_start = (event.x, event.y)
        self._select_rect = None
        self._select_point = None
        shell.queue_draw()
        return True

    def __preview_shell_motion_cb(self, shell, event):
        if self._select_start is None:
            return False
        x0, y0 = self._select_start
        self._select_rect = (min(x0, event.x), min(y0, event.y),
                             abs(event.x - x0), abs(event.y - y0))
        shell.queue_draw()
        return True

    def __preview_shell_release_cb(self, shell, event):
        if self._select_start is None:
            return False
        self._select_start = None
        rect = self._select_rect
        if rect is None or (rect[2] < 8 and rect[3] < 8):
            # A plain click: target the widget under the pointer.
            self._select_rect = None
            desc, widget, origin, size = self._pick_live_edit_target_at(
                shell, event.x, event.y)
            if widget is None or self._is_canvas_target(widget):
                # A drawing surface (or empty canvas background): pin the exact
                # spot so a refinement can act on whatever is drawn there
                # instead of the whole canvas.
                if widget is None:
                    alloc = shell.get_allocation()
                    origin = (0, 0)
                    size = (alloc.width, alloc.height)
                    desc = desc or _('activity canvas')
                self._select_point = (event.x, event.y)
                self._highlight_live_edit_widget(None)
                self._set_live_edit_target(
                    self._describe_canvas_point(
                        desc, event.x, event.y, origin, size),
                    kind='point')
            else:
                self._select_point = None
                self._highlight_live_edit_widget(widget)
                self._set_live_edit_target(desc or _('activity canvas'))
        else:
            # A drag: target the marked region, described in percentages
            # of the preview so refinements know where to look.
            self._highlight_live_edit_widget(None)
            alloc = shell.get_allocation()
            width = max(alloc.width, 1)
            height = max(alloc.height, 1)
            x, y, w, h = rect
            self._set_live_edit_target(
                _('area %(x)d%%, %(y)d%% • %(w)d%% × %(h)d%%') % {
                    'x': int(round(x * 100.0 / width)),
                    'y': int(round(y * 100.0 / height)),
                    'w': int(round(w * 100.0 / width)),
                    'h': int(round(h * 100.0 / height)),
                }, is_region=True)
        shell.queue_draw()
        self._focus_live_edit_entry()
        return True

    def __preview_shell_draw_after_cb(self, shell, cr):
        if not self._live_edit_enabled:
            return False
        rect = self._select_rect
        if rect is not None:
            x, y, w, h = rect
            cr.set_source_rgba(1.0, 0.78, 0.0, 0.14)
            cr.rectangle(x, y, w, h)
            cr.fill()
            cr.set_source_rgba(1.0, 0.78, 0.0, 0.9)
            cr.set_line_width(2)
            cr.rectangle(x, y, w, h)
            cr.stroke()
            return False
        point = self._select_point
        if point is not None:
            px, py = point
            radius = style.zoom(9)
            reach = radius + style.zoom(5)
            # Soft halo so the marker reads over any activity background.
            cr.set_source_rgba(1.0, 0.78, 0.0, 0.22)
            cr.arc(px, py, reach, 0, 2 * math.pi)
            cr.fill()
            cr.set_source_rgba(0.95, 0.55, 0.0, 0.95)
            cr.set_line_width(2.0)
            cr.arc(px, py, radius, 0, 2 * math.pi)
            cr.stroke()
            # Crosshair through the centre.
            cr.move_to(px - reach, py)
            cr.line_to(px + reach, py)
            cr.move_to(px, py - reach)
            cr.line_to(px, py + reach)
            cr.stroke()
        return False

    def _pick_live_edit_target_at(self, shell, x, y):
        """Return ``(desc, widget, origin, size)`` for the smallest mapped
        target under ``(x, y)``.

        ``origin`` is the widget's top-left in shell coordinates and ``size``
        is its ``(width, height)``, so the caller can work out where inside
        the widget the click landed.  Everything is ``None`` when no
        registered target sits under the pointer.  Highlighting is left to the
        caller so a canvas click can show a point marker instead.
        """
        best_desc = None
        best_widget = None
        best_area = None
        best_origin = None
        best_size = None
        for widget, desc in self._live_edit_targets:
            try:
                if not widget.get_mapped():
                    continue
                pos = widget.translate_coordinates(shell, 0, 0)
                if not pos:
                    continue
                wx, wy = pos
                alloc = widget.get_allocation()
            except Exception:
                continue
            if not (wx <= x <= wx + alloc.width and
                    wy <= y <= wy + alloc.height):
                continue
            area = alloc.width * alloc.height
            if best_area is None or area < best_area:
                best_desc = desc
                best_widget = widget
                best_area = area
                best_origin = (wx, wy)
                best_size = (alloc.width, alloc.height)
        return best_desc, best_widget, best_origin, best_size

    def _is_canvas_target(self, widget):
        """A large free-form drawing surface a single click can't sub-target."""
        return isinstance(widget, (Gtk.DrawingArea, Gtk.Layout))

    def _live_edit_zone(self, rx, ry, width, height):
        """Map a point inside a surface to a named zone plus percentages.

        Splits the surface into a 3x3 grid (top-left ... bottom-right) so the
        target names roughly where the learner clicked, and returns the exact
        position as percentages from the top-left corner.
        """
        width = max(width, 1)
        height = max(height, 1)
        px = min(100, max(0, int(round(rx * 100.0 / width))))
        py = min(100, max(0, int(round(ry * 100.0 / height))))
        col = 0 if px < 34 else (1 if px < 67 else 2)
        row = 0 if py < 34 else (1 if py < 67 else 2)
        names = {
            (0, 0): _('top-left'), (1, 0): _('top'), (2, 0): _('top-right'),
            (0, 1): _('left'), (1, 1): _('centre'), (2, 1): _('right'),
            (0, 2): _('bottom-left'), (1, 2): _('bottom'),
            (2, 2): _('bottom-right'),
        }
        return names[(col, row)], px, py

    def _describe_canvas_point(self, base, x, y, origin, size):
        """Describe a click inside a canvas as 'base - zone (x%, y%)'."""
        ox, oy = origin if origin else (0, 0)
        width, height = size if size else (1, 1)
        zone, px, py = self._live_edit_zone(x - ox, y - oy, width, height)
        base = (base or _('activity canvas')).strip()
        return _('%(base)s — %(zone)s (%(px)d%%, %(py)d%%)') % {
            'base': base, 'zone': zone, 'px': px, 'py': py,
        }

    def _preview_target_note(self):
        """The instruction the backend gets for the current preview target."""
        kind = self._live_edit_target_kind
        if kind == 'region':
            return (
                'The learner dragged a selection over the live preview. The '
                'target below is that rectangle, in percent of the activity '
                'canvas measured from its top-left corner '
                '(x, y • width × height). Work out which widgets or drawing '
                'fall inside that region and apply the change to them.'
            )
        if kind == 'point':
            return (
                'The learner clicked one precise spot inside the activity '
                'canvas. The target below names the rough region and gives '
                'the exact click position as percentages from the canvas '
                'top-left corner (x%, y%). Find whatever is drawn, '
                'positioned, or hit-tested at that spot and apply the change '
                'there, leaving the rest of the canvas unchanged.'
            )
        return (
            'The learner clicked this specific part of the live preview. '
            'Apply the change to it.'
        )

    def __clear_live_edit_press_flag(self):
        self._live_edit_press_handled = False
        return False

    def __preview_target_button_press_event_cb(self, widget, event, target):
        if self._live_edit_press_handled:
            return False
        if self._live_edit_enabled:
            self._set_live_edit_target(target)
        return False

    def _update_planner_hint(self):
        if self._planner_hint is None:
            return

        provider = self._get_provider_label(
            self._selected_options['provider'])
        self._planner_hint.set_text(
            _('Provider: %s. Generated code is still checked before it '
              'becomes an activity.') % provider)

    def _update_provider_controls(self):
        if self._provider_key_entry is None:
            return

        provider_name = self._selected_options['provider']
        local_provider = provider_name in LOCAL_PROVIDER_NAMES
        uses_key = provider_name not in (
            'default', 'local-template', 'ollama')

        self._provider_endpoint_entry.get_parent().set_visible(local_provider)
        self._provider_model_entry.get_parent().set_visible(local_provider)
        self._provider_key_row.set_visible(provider_name != 'ollama')
        self._provider_remove_button.set_visible(provider_name != 'ollama')
        self._provider_key_entry.set_placeholder_text(
            _('API key, only if your server needs one') if local_provider
            else _('Paste your API key here'))
        # GTK rebuilds the label widget on every call; doing that from the
        # button's own click handler leaves its text unreadable.
        apply_label = _('Save and test') if local_provider else _('Save key')
        if self._provider_apply_button.get_label() != apply_label:
            self._provider_apply_button.set_label(apply_label)
        self._provider_key_entry.set_sensitive(uses_key)
        self._provider_paste_button.set_sensitive(uses_key)
        self._provider_remove_button.set_sensitive(False)

        if self._provider_model_switch_row is not None:
            if provider_name == 'opencode-go':
                self._provider_model_switch_row.show()
            else:
                self._provider_model_switch_row.hide()

        if not uses_key:
            self._provider_key_entry.set_visibility(False)

        if provider_name == 'default':
            self._provider_status_label.set_text(
                _('Automatic uses the last saved provider for RAG generation. '
                  'Save an API key before generating.'))
            return
        if provider_name == 'local-template':
            self._provider_status_label.set_text(
                _('Local templates work offline and do not require an API '
                  'key.'))
            return

        from service.service import get_service

        try:
            status = get_service().provider_credential_status(provider_name)
        except Exception as error:
            logging.exception('Could not read saved provider settings')
            self._provider_status_label.set_text(str(error))
            return
        self._provider_model_entry.set_text(status['model'])
        self._provider_endpoint_entry.set_text(status['endpoint'])
        self._provider_remove_button.set_sensitive(
            uses_key and status['has_api_key'])

        if local_provider:
            defaults = {
                'ollama': ('http://localhost:11434', 'llama3.1'),
                'local-server': (
                    'http://localhost:1234', _('Name shown by your server')),
            }
            address, model = defaults[provider_name]
            self._provider_endpoint_entry.set_placeholder_text(address)
            self._provider_model_entry.set_placeholder_text(model)
            self._provider_status_label.set_text(
                _('Uses a model on your own computer or network. No account '
                  'is needed.') if provider_name == 'ollama' else
                _('Works with LM Studio, llama.cpp, LocalAI and other '
                  'OpenAI-compatible servers on your own computer or '
                  'network.'))
        elif provider_name == 'sugar-ai' and not status['has_api_key']:
            self._provider_status_label.set_text(
                _('Sugar Labs\' own AI service. Sign in at ai.sugarlabs.org '
                  'to get a key, then paste it here.'))
        elif status['storage'] == 'keyring':
            self._provider_status_label.set_text(
                _('API key saved in the system keyring. Enter a new key only '
                  'to replace it.'))
        elif status['storage'] == 'profile-file':
            self._provider_status_label.set_text(
                _('API key saved in the private Sugar profile file with '
                  'owner-only permissions.'))
        else:
            self._provider_status_label.set_text(
                _('Enter an API key. It stays masked and is never added to '
                  'the generated activity.'))

    def _configure_selected_provider(self, persist=True):
        provider_name = self._selected_options['provider']
        if provider_name == 'default':
            self._provider_status_label.set_text(
                _('Automatic provider selection is ready.'))
            return True
        if provider_name == 'local-template':
            self._provider_status_label.set_text(
                _('Local template generation is ready.'))
            return True

        from llm.credentials import CredentialStoreError
        from llm.providers import ProviderError
        from service.service import get_service

        api_key = self._provider_key_entry.get_text().strip()
        model = self._provider_model_entry.get_text().strip()
        endpoint = self._provider_endpoint_entry.get_text().strip()
        try:
            provider = get_service().configure_provider(
                provider_name,
                api_key=api_key or None,
                model=model or None,
                endpoint=endpoint or None,
                persist=persist,
            )
        except (CredentialStoreError, ProviderError,
                TypeError, ValueError) as error:
            self._provider_status_label.set_text(str(error))
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Provider setup needed'))
            return False

        self._provider_key_entry.set_text('')
        self._update_provider_controls()
        if provider_name in LOCAL_PROVIDER_NAMES:
            ready = _('%s is ready with model %s.')
        else:
            ready = _('%s is ready with model %s. The API key is not shown.')
        self._provider_status_label.set_text(
            ready % (provider.label, provider.model))
        return provider

    def _start_provider_test(self, provider):
        if self._provider_test_running:
            self._provider_status_label.set_text(
                _('Model test already running.'))
            return

        self._provider_test_running = True
        self._provider_status_label.set_text(
            _('Testing %s / %s...') % (provider.label, provider.model))
        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text(_('Testing model'))

        worker = threading.Thread(
            target=self._provider_test_worker,
            args=(provider,),
        )
        worker.daemon = True
        worker.start()

    def _provider_test_worker(self, provider):
        try:
            response = provider.generate_plan(
                'Return exactly one JSON object and no Markdown. '
                'Use this schema: {"ok": true, "message": "ready"}.',
                'Reply with {"ok": true, "message": "ready"} if this model '
                'can answer Sugar Activity on Demand requests.',
                timeout=60,
            )
            if not isinstance(response, dict):
                raise ValueError('Model test did not return JSON.')
            if not response.get('ok', True):
                raise ValueError(
                    response.get('message') or
                    'Model test returned ok=false.'
                )
            message = response.get('message') or 'ready'
            GObject.idle_add(
                self._provider_test_finished_cb,
                True,
                provider.label,
                provider.model,
                message,
            )
        except Exception as error:
            GObject.idle_add(
                self._provider_test_finished_cb,
                False,
                provider.label,
                provider.model,
                self._format_user_friendly_provider_error(error, provider),
            )

    def _provider_test_finished_cb(self, passed, label, model, message):
        self._provider_test_running = False
        if self._generation_job_id is not None:
            return False
        if passed:
            self._provider_status_label.set_text(
                _('Model test passed: %s / %s answered.') %
                (label, model))
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Model ready'))
        else:
            self._provider_status_label.set_text(
                _('Model test failed: %s') % message)
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Model failed'))
        return False

    def _format_user_friendly_provider_error(self, error, provider):
        raw_text = self._redact_provider_error_text(error, provider)
        text_lower = raw_text.lower()

        if provider.name in LOCAL_PROVIDER_NAMES:
            # The advice below is about API keys and cloud accounts.
            if 'http ' not in text_lower and any(
                    term in text_lower for term in (
                        'urlopen error', 'timed out', 'refused')):
                return _('Could not reach %s. Check that the server is '
                         'running and the address is right.') % provider.label
            return raw_text

        if any(term in text_lower for term in (
                '401', 'unauthorized', 'invalid api key', 'api_key_invalid',
                'invalid_api_key', 'authentication failed', 'incorrect api key')):
            return _('Invalid API key. Please check your key and try again.')
        if any(term in text_lower for term in (
                '429', '402', 'quota', 'rate limit', 'rate_limit',
                'resource_exhausted', 'insufficient_quota')):
            return _('API quota or rate limit exceeded. Please check your provider account.')
        if any(term in text_lower for term in (
                '403', 'forbidden', 'access denied', 'permission denied')):
            return _('Access denied. Please check your key permissions.')
        if any(term in text_lower for term in (
                '404', 'not found', 'model_not_found')):
            return _('Model not found or not supported by your API key.')
        if any(term in text_lower for term in (
                'connection', 'connect', 'timeout', 'network', 'unreachable',
                'name or service not known', 'temporary failure')):
            return _('Network error. Could not connect to provider.')

        return raw_text

    def _redact_provider_error_text(self, error, provider):
        text = str(error)
        api_key = getattr(provider, '_api_key', '')
        if api_key:
            text = text.replace(api_key, '[redacted]')
        return text

    def __provider_model_switch_clicked_cb(self, button, model):
        if self._provider_model_entry is None:
            return

        self._provider_model_entry.set_text(model)
        if self._provider_status_label is not None:
            self._provider_status_label.set_text(
                _('Model set to %s. Press Save & use to keep it.') % model)

    def _paste_provider_key_from_clipboard(self):
        if self._provider_key_entry is None:
            return False
        if not self._provider_key_entry.get_sensitive():
            if self._provider_status_label is not None:
                self._provider_status_label.set_text(
                    _('Choose a cloud provider before pasting a key.'))
            return True

        self._provider_key_entry.grab_focus()
        if self._provider_status_label is not None:
            self._provider_status_label.set_text(
                _('Reading clipboard...'))
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).request_text(
            self.__provider_clipboard_text_received_cb,
            False,
        )
        return True

    def __provider_clipboard_text_received_cb(self, clipboard, text,
                                              tried_primary):
        if not text:
            if not tried_primary:
                Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY).request_text(
                    self.__provider_clipboard_text_received_cb,
                    True,
                )
                return
            previous_text = ''
            if self._provider_key_entry is not None:
                previous_text = self._provider_key_entry.get_text()
                self._provider_key_entry.paste_clipboard()
            GObject.timeout_add(
                180,
                self.__provider_key_default_paste_checked_cb,
                previous_text,
            )
            if self._provider_status_label is not None:
                self._provider_status_label.set_text(
                    _('Trying the system paste shortcut...'))
            return

        text = self._clean_pasted_api_key(text)
        if not text:
            if self._provider_status_label is not None:
                self._provider_status_label.set_text(
                    _('Clipboard does not contain an API key.'))
            return

        self._set_provider_key_text(text)
        if self._provider_status_label is not None:
            self._provider_status_label.set_text(
                _('API key pasted. Send your prompt to start generation.'))

    def _clean_pasted_api_key(self, text):
        text = text.strip()
        if not text:
            return ''

        lines = [
            line.strip() for line in text.splitlines()
            if line.strip()
        ]
        if len(lines) == 1:
            text = lines[0]

        if '=' in text and not any(char.isspace() for char in text):
            text = text.split('=', 1)[1]

        return text.strip().strip('\'"')

    def _set_provider_key_text(self, text):
        entry = self._provider_key_entry
        if entry is None:
            return
        entry.set_text(text)
        entry.set_position(len(text))

    def __provider_key_entry_paste_clipboard_cb(self, entry):
        if self._provider_status_label is not None:
            self._provider_status_label.set_text(_('Pasting API key...'))
        GObject.idle_add(self.__provider_key_entry_paste_finished_cb)

    def __provider_key_entry_paste_finished_cb(self):
        if self._provider_key_entry is None:
            return False

        text = self._provider_key_entry.get_text()
        cleaned = self._clean_pasted_api_key(text)
        if cleaned and cleaned != text:
            self._set_provider_key_text(cleaned)

        if cleaned and self._provider_status_label is not None:
            self._provider_status_label.set_text(
                _('API key pasted. Press Save & use or send your prompt.'))
        return False

    def __provider_key_default_paste_checked_cb(self, previous_text):
        if self._provider_key_entry is None:
            return False

        text = self._provider_key_entry.get_text()
        if text and text != previous_text:
            if self._provider_status_label is not None:
                self._provider_status_label.set_text(
                    _('API key pasted. Send your prompt to start generation.'))
            return False

        external_text = self._read_external_clipboard_text()
        if external_text:
            self._set_provider_key_text(external_text)
            if self._provider_status_label is not None:
                self._provider_status_label.set_text(
                    _('API key pasted from the desktop clipboard. Send your '
                      'prompt to start generation.'))
            return False

        if self._provider_status_label is not None:
            self._provider_status_label.set_text(
                _('Paste did not add text. Copy the key again, then press '
                  'Ctrl+V or the Paste button.'))
        return False

    def _read_external_clipboard_text(self):
        display_names = []
        requested = os.environ.get('SUGAR_AOD_CLIPBOARD_DISPLAY', '')
        if requested:
            display_names.append(requested)
        for display_name in (':1', ':0'):
            if display_name not in display_names and \
                    display_name != os.environ.get('DISPLAY'):
                display_names.append(display_name)

        for display_name in display_names:
            for xauthority in self._get_external_xauthority_paths():
                text = self._read_external_clipboard_with_helper(
                    display_name, xauthority)
                if text:
                    return text
        return ''

    def _read_external_prompt_clipboard_text(self):
        display_names = []
        requested = os.environ.get('SUGAR_AOD_CLIPBOARD_DISPLAY', '')
        if requested:
            display_names.append(requested)
        for display_name in (':1', ':0'):
            if display_name not in display_names and \
                    display_name != os.environ.get('DISPLAY'):
                display_names.append(display_name)

        for display_name in display_names:
            for xauthority in self._get_external_xauthority_paths():
                text = self._read_external_clipboard_with_helper(
                    display_name, xauthority, clean=False)
                if text:
                    return text
        return ''

    def _read_external_clipboard_with_helper(self, display_name, xauthority,
                                             clean=True):
        script = '''
import sys

import gi
gi.require_version('Gdk', '3.0')
gi.require_version('Gtk', '3.0')
from gi.repository import Gdk, Gtk

clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
if clipboard.wait_is_text_available():
    sys.stdout.write(clipboard.wait_for_text() or '')
'''
        env = {
            'DISPLAY': display_name,
            'GDK_BACKEND': 'x11',
            'HOME': os.path.expanduser('~'),
            'NO_AT_BRIDGE': '1',
            'PATH': '/usr/bin:/bin',
        }
        runtime_dir = os.environ.get('XDG_RUNTIME_DIR')
        if runtime_dir:
            env['XDG_RUNTIME_DIR'] = runtime_dir
        if xauthority:
            env['XAUTHORITY'] = xauthority

        try:
            output = subprocess.check_output(
                ['/usr/bin/python3', '-c', script],
                env=env,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        except (OSError, subprocess.SubprocessError):
            logging.debug(
                'Could not read external clipboard with helper from %s',
                display_name,
                exc_info=True,
            )
            return ''

        text = output.decode('utf-8', 'replace')
        if clean:
            return self._clean_pasted_api_key(text)
        return text

    def _get_external_xauthority_paths(self):
        paths = []
        requested = os.environ.get('SUGAR_AOD_CLIPBOARD_XAUTHORITY', '')
        if requested:
            paths.append(requested)
        current = os.environ.get('XAUTHORITY', '')
        if current:
            paths.append(current)

        runtime_dir = os.environ.get('XDG_RUNTIME_DIR',
                                     '/run/user/%d' % os.getuid())
        mutter_paths = glob.glob(os.path.join(runtime_dir,
                                              '.mutter-Xwaylandauth.*'))
        mutter_paths.sort(
            key=lambda path: os.path.getmtime(path)
            if os.path.exists(path) else 0,
            reverse=True)
        paths.extend(mutter_paths)
        paths.append(os.path.expanduser('~/.Xauthority'))
        paths.append('')

        seen = set()
        existing_paths = []
        for path in paths:
            if path in seen:
                continue
            seen.add(path)
            if not path or os.path.exists(path):
                existing_paths.append(path)
        return existing_paths

    def _resolve_generation_provider_name(self, service):
        planner = self._selected_options['planner']
        policy = self._selected_options['policy']
        selected = self._selected_options['provider']

        if planner == 'validate' or policy == 'strict':
            return 'local-template'
        if policy == 'local':
            if selected in LOCAL_PROVIDER_NAMES:
                return selected
            return service.preferred_local_provider_name()
        if selected == 'default':
            preferred = service.preferred_provider_name()
            if preferred == 'local-template':
                return 'default'
            return preferred
        return selected

    def _update_template_hint(self):
        if self._template_hint is None:
            return

        notes = {
            'logic_math': _('Puzzles, patterns, and reasoning — number games, '
                            'sequence finders, logic grids.'),
            'science': _('Experiments and measurement — simulations, data '
                         'collectors, interactive models.'),
            'language': _('Stories and words — writing prompts, word games, '
                          'vocabulary builders, storytelling.'),
            'tools_utils': _('Tools and utilities — calculators, converters, '
                             'organizers, exploration helpers.'),
            'games': _('Play loops and scoring — turn-based games, reflex '
                       'challenges, board games, simulations.'),
            'creation': _('Making and expression — drawing canvases, music '
                          'makers, collage builders, animations.'),
        }
        selected = self._selected_learning_areas()
        labels = dict(
            (value, title) for value, title, unused_detail, unused_icon
            in self._get_learning_area_options())
        descriptions = [notes.get(value, value) for value in selected]
        self._template_hint.set_text(
            _('Learning areas: %(areas)s — %(descriptions)s') % {
                'areas': ' + '.join(labels.get(value, value)
                                    for value in selected),
                'descriptions': ' '.join(descriptions),
            })

    def _update_license_hint(self):
        if self._license_hint is None:
            return

        license_info = self._get_selected_license()
        self._license_hint.set_text(
            _('%s. Adds LICENSE, SPDX headers, and bundle metadata. SPDX: %s')
            % (license_info['description'], license_info['spdx']))

    def _refresh_generated_context(self):
        self._update_preview_license_summary()
        if self._generation_result is not None and self._preview_empty_title is not None:
            self._preview_empty_title.set_text(self._generation_result.spec.name)
        if self._review_title_label is not None:
            self._set_review_file(self._current_review_file)

    def _update_preview_license_summary(self):
        if self._preview_empty_note is None:
            return

        license_info = self._get_selected_license()
        self._preview_empty_note.set_text(
            _('Generation uses %s, RAG examples, and the configured model.')
            % license_info['label'])

    def _start_generation_animation(self, message=None):
        if self._generation_animation_hide_id:
            GLib.source_remove(self._generation_animation_hide_id)
            self._generation_animation_hide_id = 0
        self._generation_tick_count = 0
        self._generation_has_fraction = False
        self._show_generation_activity_preview()
        if self._preview_generation_progress is not None:
            self._preview_generation_progress.set_fraction(0.0)
            self._preview_generation_progress.show()
        if self._preview_generation_stage is not None:
            self._preview_generation_stage.set_text(
                message or _('Starting activity generation...'))
            self._preview_generation_stage.show()
        self._set_generation_step_active(0)
        if not self._generation_animation_id:
            self._generation_animation_id = GLib.timeout_add(
                400, self._pulse_generation_progress)

    def _stop_generation_animation(self):
        if self._generation_animation_id:
            GLib.source_remove(self._generation_animation_id)
            self._generation_animation_id = 0
        if self._generation_animation_hide_id:
            GLib.source_remove(self._generation_animation_hide_id)
            self._generation_animation_hide_id = 0
        if self._preview_generation_progress is not None:
            self._preview_generation_progress.hide()
        if self._preview_generation_stage is not None:
            self._preview_generation_stage.hide()
        was_done = self._generation_anim_done
        # Settle the orbit canvas into its calm full ring, then freeze
        # it; the tick callback removes itself once the reference drops.
        canvas = self._preview_generation_canvas
        self._preview_generation_canvas = None
        if canvas is not None and not was_done:
            self._generation_anim_done = True
            canvas.queue_draw()
        self._generation_fun_next = None
        # The staggered entrance may not have finished (or even started,
        # if generation failed within milliseconds) — restore every
        # faded element so nothing is left invisible.
        for child, _unused in self._generation_fade_widgets:
            child.set_opacity(1.0)
        self._generation_fade_widgets = []
        if self._preview_generation_fun is not None:
            self._generation_fun_alpha = 1.0
            self._preview_generation_fun.set_opacity(1.0)
            if not was_done:
                # A playful "building..." quip reads wrong next to a
                # failure or cancel notice.
                self._preview_generation_fun.hide()

    def _generation_fun_messages(self):
        return [
            _('Great ideas take a moment to build...'),
            _('Turning "make X" into a plan learners can touch...'),
            _('Real Sugar activities are lending a hand as examples.'),
            _('Mixing colors, code, and curiosity...'),
            _('Teaching your activity how to play fair...'),
            _('Almost like magic — but it\'s Python!'),
            _('Wiring up buttons for curious fingers...'),
            _('Your idea is becoming something learners can touch.'),
        ]

    def _hex_to_rgb(self, hex_color):
        hex_color = hex_color.lstrip('#')
        try:
            return tuple(int(hex_color[i:i + 2], 16) / 255.0
                         for i in (0, 2, 4))
        except (ValueError, IndexError):
            return (0.16, 0.16, 0.16)

    def _generation_color_wheel(self):
        if self._generation_wheel_cache is not None:
            return self._generation_wheel_cache
        try:
            from sugar3.graphics.xocolor import colors as xo_colors
        except Exception:
            xo_colors = [['#282828', '#B8B8B8']]
        wheel = []
        for stroke, fill in xo_colors:
            red, green, blue = self._hex_to_rgb(fill)
            # Near-white fills make the XO body vanish on the light
            # preview panel, so leave them out of the drift.
            if 0.299 * red + 0.587 * green + 0.114 * blue > 0.86:
                continue
            wheel.append((stroke, fill))
        if not wheel:
            wheel = [('#282828', '#B8B8B8')]
        self._generation_wheel_cache = wheel
        return wheel

    def _xo_pulse_color(self, index):
        wheel = self._generation_color_wheel()
        stroke, fill = wheel[index % len(wheel)]
        return stroke, fill

    def _generation_wheel_rgb(self, phase):
        """Smoothly interpolated (stroke, fill) rgb along the XO wheel."""
        wheel = self._generation_color_wheel()
        index = int(phase)
        frac = phase - index
        stroke_a, fill_a = wheel[index % len(wheel)]
        stroke_b, fill_b = wheel[(index + 1) % len(wheel)]

        def _lerp(hex_a, hex_b):
            rgb_a = self._hex_to_rgb(hex_a)
            rgb_b = self._hex_to_rgb(hex_b)
            return tuple(a + (b - a) * frac for a, b in zip(rgb_a, rgb_b))

        return _lerp(stroke_a, stroke_b), _lerp(fill_a, fill_b)

    def _generation_canvas_tick(self, widget, frame_clock):
        if widget is not self._preview_generation_canvas:
            return GLib.SOURCE_REMOVE
        now = frame_clock.get_frame_time()
        if self._generation_anim_start_us is None:
            self._generation_anim_start_us = now
        previous = self._generation_anim_t
        self._generation_anim_t = \
            (now - self._generation_anim_start_us) / 1000000.0
        dt = max(0.0, self._generation_anim_t - previous)

        # Glide the displayed progress toward the backend's fraction so
        # the ring never jumps.
        if self._generation_target_fraction is not None:
            self._generation_fraction_mix = min(
                1.0, self._generation_fraction_mix + dt * 2.0)
            gap = self._generation_target_fraction - \
                self._generation_shown_fraction
            self._generation_shown_fraction += gap * min(1.0, dt * 2.5)

        fun = self._preview_generation_fun
        if fun is not None:
            # Crossfade the playful messages instead of snapping them.
            if self._generation_fun_next is not None:
                self._generation_fun_alpha = max(
                    0.0, self._generation_fun_alpha - dt * 4.0)
                if self._generation_fun_alpha == 0.0:
                    fun.set_text(self._generation_fun_next)
                    self._generation_fun_next = None
            elif self._generation_fun_alpha < 1.0:
                self._generation_fun_alpha = min(
                    1.0, self._generation_fun_alpha + dt * 4.0)

        # The status line: crossfade the step message on change, and let
        # the percent count smoothly up alongside the closing ring.
        stage_lbl = self._preview_generation_stage
        if stage_lbl is not None and not self._generation_anim_done:
            if self._generation_stage_next is not None:
                self._generation_stage_alpha = max(
                    0.0, self._generation_stage_alpha - dt * 4.0)
                if self._generation_stage_alpha == 0.0:
                    self._generation_stage_message = \
                        self._generation_stage_next
                    self._generation_stage_next = None
            elif self._generation_stage_alpha < 1.0:
                self._generation_stage_alpha = min(
                    1.0, self._generation_stage_alpha + dt * 4.0)

            base = self._generation_stage_message
            if base:
                # Three dots ripple in sequence — a gentle "at work"
                # pulse. Alpha (not count) animates, so width never
                # shifts and the centered line stays perfectly still.
                dots = ''
                for i in range(3):
                    ph = (self._generation_anim_t * 1.5 - i * 0.28) % 1.0
                    glow = 0.28 + 0.72 * (0.5 + 0.5 * math.cos(
                        ph * 2.0 * math.pi))
                    dots += '<span alpha="%d%%">.</span>' % int(glow * 100)
                stage_lbl.set_markup(
                    '%s<span size="larger">%s</span>' % (
                        GLib.markup_escape_text(base), dots))
            stage_lbl.set_opacity(self._generation_stage_alpha)

        # The hero percentage counts smoothly up; the '%' sits smaller
        # and dimmer beside the number for a refined, typographic feel.
        percent_lbl = self._preview_generation_percent
        if percent_lbl is not None and not self._generation_anim_done:
            pct = int(round(self._generation_shown_fraction * 100))
            percent_lbl.set_markup(
                '{n}<span size="46%" alpha="50%"> %</span>'.format(n=pct))
        if self._preview_generation_bar is not None and \
                not self._generation_anim_done:
            self._preview_generation_bar.queue_draw()

        # Staggered entrance fades; afterwards opacities hold steady
        # (GTK ignores set_opacity calls with an unchanged value).
        for child, delay in self._generation_fade_widgets:
            progress = (self._generation_anim_t - delay) / 0.5
            progress = max(0.0, min(1.0, progress))
            eased = progress * progress * (3.0 - 2.0 * progress)
            if child is fun:
                eased *= self._generation_fun_alpha
            child.set_opacity(eased)

        widget.queue_draw()
        return GLib.SOURCE_CONTINUE

    @staticmethod
    def _orbit_point(center_x, center_y, rx, ry, angle):
        return (center_x + rx * math.cos(angle),
                center_y + ry * math.sin(angle))

    @staticmethod
    def _rounded_rect(cr, x, y, w, h, r):
        r = max(0.0, min(r, w / 2.0, h / 2.0))
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()

    def _draw_generation_bar(self, widget, cr):
        alloc = widget.get_allocation()
        w = float(alloc.width)
        h = float(alloc.height)
        r = h / 2.0
        frac = max(0.0, min(1.0, self._generation_shown_fraction))

        # Track: a faint rounded groove.
        self._rounded_rect(cr, 0, 0, w, h, r)
        cr.set_source_rgba(0, 0, 0, 0.06)
        cr.fill()

        if frac <= 0.002:
            return False

        if self._generation_anim_done and \
                self._generation_final_rgb is not None:
            stroke_rgb, fill_rgb = self._generation_final_rgb
        else:
            stroke_rgb, fill_rgb = self._generation_wheel_rgb(
                self._generation_anim_t / 6.0)

        t = self._generation_anim_t
        fill_w = max(h, frac * w)
        self._rounded_rect(cr, 0, 0, fill_w, h, r)
        grad = cairo.LinearGradient(0, 0, max(1.0, fill_w), 0)
        grad.add_color_stop_rgba(0.0, *fill_rgb, 0.85)
        grad.add_color_stop_rgba(1.0, *stroke_rgb, 0.95)
        cr.set_source(grad)
        cr.fill()

        # A soft light glints along the filled bar and rests, echoing the
        # sheen on the logo so the two read as one design.
        if not self._generation_anim_done:
            cr.save()
            self._rounded_rect(cr, 0, 0, fill_w, h, r)
            cr.clip()
            period = 2.6
            phase = (t % period) / period
            if phase < 0.66:
                p = phase / 0.66
                p = p * p * (3.0 - 2.0 * p)
                band = fill_w * 0.28 + h
                gx = p * (fill_w + 2.0 * band) - band
                sheen = cairo.LinearGradient(gx - band, 0, gx + band, 0)
                sheen.add_color_stop_rgba(0.0, 1, 1, 1, 0.0)
                sheen.add_color_stop_rgba(0.5, 1, 1, 1, 0.30)
                sheen.add_color_stop_rgba(1.0, 1, 1, 1, 0.0)
                cr.set_source(sheen)
                cr.paint()
            cr.restore()

        # A soft glow at the leading edge, gently breathing like the ring.
        if not self._generation_anim_done:
            breath = 0.5 + 0.5 * math.sin(t * 2.0 * math.pi / 1.9)
            hx = min(w, fill_w)
            radius = h * (1.35 + 0.55 * breath)
            glow = cairo.RadialGradient(hx, h / 2.0, 0,
                                        hx, h / 2.0, radius)
            glow.add_color_stop_rgba(0.0, *stroke_rgb,
                                     0.45 + 0.30 * breath)
            glow.add_color_stop_rgba(1.0, *stroke_rgb, 0.0)
            cr.set_source(glow)
            cr.arc(hx, h / 2.0, radius, 0, 2.0 * math.pi)
            cr.fill()
        return False

    def _stroke_orbit_ellipse(self, cr, center_x, center_y, rx, ry,
                              stroke_rgb, alpha, width=None):
        if alpha <= 0.005:
            return
        segments = 64
        cr.set_line_width(width or max(1, style.zoom(1)))
        cr.set_source_rgba(*stroke_rgb, alpha)
        for i in range(segments + 1):
            angle = i * 2.0 * math.pi / segments
            x, y = self._orbit_point(center_x, center_y, rx, ry, angle)
            if i == 0:
                cr.move_to(x, y)
            else:
                cr.line_to(x, y)
        cr.stroke()

    @staticmethod
    def _rgb_to_hex(rgb):
        r, g, b = (max(0, min(255, int(round(c * 255)))) for c in rgb[:3])
        return '#%02x%02x%02x' % (r, g, b)

    def _get_xo_surface(self, size, stroke_hex, fill_hex):
        # Rasterise the recoloured XO once per (size, colour) and cache
        # it — the SVG is only re-rendered when the colour actually steps.
        key = (size, stroke_hex, fill_hex)
        if key == self._xo_surface_key and self._xo_surface is not None:
            return self._xo_surface
        surface = None
        try:
            buf = _IconBuffer()
            buf.icon_name = 'computer-xo'
            buf.width = size
            buf.height = size
            buf.stroke_color = stroke_hex
            buf.fill_color = fill_hex
            surface = buf.get_surface()
        except Exception:
            logging.exception('Could not render spinning XO surface')
            surface = None
        self._xo_surface = surface
        self._xo_surface_key = key
        return surface

    def _draw_spinning_xo(self, cr, cx, cy, t, stroke_hex, fill_hex,
                          entrance, spinning=True):
        size = style.zoom(120)
        surface = self._get_xo_surface(size, stroke_hex, fill_hex)
        if surface is None:
            return
        iw = surface.get_width()
        ih = surface.get_height()
        base_alpha = min(1.0, entrance)

        # A whisper of vertical float so the logo feels alive without any
        # motion that pulls the eye.
        float_y = 0.0
        if spinning:
            float_y = math.sin(t * 2.0 * math.pi / 4.6) * style.zoom(2)

        cr.save()
        # Work with the surface's top-left at the origin.
        cr.translate(cx - iw / 2.0, cy - ih / 2.0 + float_y)

        # The logo rests still; the animation is a soft, layered sheen.
        cr.set_source_surface(surface, 0, 0)
        cr.paint_with_alpha(base_alpha)

        if spinning:
            # A gentle light glides diagonally across the logo, then rests
            # before the next pass. Everything is masked by the XO itself,
            # so only the logo catches the light — warm, glossy, subtle.
            period = 3.2
            sweep_fraction = 0.62         # sheen crosses, then a calm pause
            phase = (t % period) / period
            if phase < sweep_fraction:
                p = phase / sweep_fraction
                p = p * p * (3.0 - 2.0 * p)   # ease in and out
                band = iw * 0.5
                x_center = p * (iw + 2.0 * band) - band
                tilt = ih * 0.30

                # Main sweep: a soft, warm-white band.
                warm = (1.0, 0.97, 0.90)
                grad = cairo.LinearGradient(
                    x_center - band, ih * 0.5 - tilt,
                    x_center + band, ih * 0.5 + tilt)
                peak = 0.46 * base_alpha
                grad.add_color_stop_rgba(0.0, *warm, 0.0)
                grad.add_color_stop_rgba(0.44, *warm, 0.0)
                grad.add_color_stop_rgba(0.5, *warm, peak)
                grad.add_color_stop_rgba(0.56, *warm, 0.0)
                grad.add_color_stop_rgba(1.0, *warm, 0.0)
                cr.set_source(grad)
                cr.mask_surface(surface, 0, 0)

                # A small specular hotspot rides with the sweep — a glossy
                # highlight point that glides across the surface.
                spec_x = x_center
                spec_y = ih * 0.42
                spec_r = iw * 0.24
                spec = cairo.RadialGradient(
                    spec_x, spec_y, 0.0, spec_x, spec_y, spec_r)
                spec.add_color_stop_rgba(0.0, 1, 1, 1, 0.32 * base_alpha)
                spec.add_color_stop_rgba(1.0, 1, 1, 1, 0.0)
                cr.set_source(spec)
                cr.mask_surface(surface, 0, 0)
        cr.restore()

    def _draw_generation_canvas(self, widget, cr):
        alloc = widget.get_allocation()
        center_x = alloc.width / 2.0
        center_y = alloc.height / 2.0
        t = self._generation_anim_t
        orbit_radius = style.zoom(80)

        # Everything eases in together, unhurried.
        entrance = max(0.0, min(1.0, t / 0.9))
        entrance = entrance * entrance * (3.0 - 2.0 * entrance)

        if self._generation_anim_done and \
                self._generation_final_rgb is not None:
            stroke_rgb, fill_rgb = self._generation_final_rgb
        else:
            # Drift slowly through the XO colors so the hue barely shifts.
            stroke_rgb, fill_rgb = self._generation_wheel_rgb(t / 6.0)

        # A soft halo breathing behind the XO, like a slow, calm breath.
        breath = 0.5 + 0.5 * math.sin(t * 2.0 * math.pi / 5.0)
        if self._generation_anim_done:
            breath = 0.6
        halo_radius = style.zoom(52) + style.zoom(8) * breath
        halo = cairo.RadialGradient(center_x, center_y, style.zoom(26),
                                    center_x, center_y, halo_radius)
        halo_alpha = (0.05 + 0.05 * breath) * entrance
        halo.add_color_stop_rgba(0.0, *fill_rgb, halo_alpha)
        halo.add_color_stop_rgba(1.0, *fill_rgb, 0.0)
        cr.set_source(halo)
        cr.arc(center_x, center_y, halo_radius, 0, 2.0 * math.pi)
        cr.fill()

        # The orbit plane tips slowly forward and back, so the ring
        # reads as spinning gently in 3D space around the XO. ry never
        # collapses fully, keeping it graceful rather than a flat line.
        tilt_phase = 0.5 + 0.5 * math.sin(t * 2.0 * math.pi / 9.0)
        if self._generation_anim_done:
            tilt_phase = 0.85
        ry = orbit_radius * (0.34 + 0.30 * tilt_phase)
        rx = orbit_radius

        if self._generation_anim_done:
            # Settled: a calm, complete ring in the learner's colors,
            # marked once by a soft outward ripple.
            self._stroke_orbit_ellipse(cr, center_x, center_y, rx, ry,
                                       stroke_rgb, 0.32,
                                       max(1, style.zoom(2)))
            if self._generation_done_at is not None:
                ripple = (t - self._generation_done_at) / 0.9
                if 0.0 <= ripple < 1.0:
                    fade = (1.0 - ripple) * (1.0 - ripple)
                    grow = 1.0 + 0.20 * ripple
                    self._stroke_orbit_ellipse(
                        cr, center_x, center_y, rx * grow, ry * grow,
                        stroke_rgb, 0.25 * fade, max(1, style.zoom(1)))
            # Settled: the XO comes to rest facing forward.
            self._draw_spinning_xo(
                cr, center_x, center_y, t,
                self._rgb_to_hex(stroke_rgb), self._rgb_to_hex(fill_rgb),
                1.0, spinning=False)
            return False

        # A whisper-thin guide ellipse the sweep travels on.
        self._stroke_orbit_ellipse(cr, center_x, center_y, rx, ry,
                                   stroke_rgb, 0.07 * entrance)

        mix = self._generation_fraction_mix
        free_alpha = (1.0 - mix) * entrance
        if free_alpha > 0.01:
            # While progress is unknown, a single slow sweep glides
            # around the tilted ring, trailing a soft fade behind it.
            head_angle = t * 2.0 * math.pi / 7.0 - math.pi / 2.0
            self._draw_generation_sweep(
                cr, center_x, center_y, rx, ry, head_angle,
                stroke_rgb, fill_rgb, free_alpha)

        if mix > 0.01 and self._generation_shown_fraction > 0.002:
            # Real progress: the ring quietly closes as work completes.
            arc_alpha = mix * entrance
            start = -math.pi / 2.0
            span = 2.0 * math.pi * self._generation_shown_fraction
            steps = max(2, int(span / (math.pi / 32)))
            cr.set_line_width(max(1, style.zoom(2)))
            cr.set_source_rgba(*stroke_rgb, 0.45 * arc_alpha)
            for i in range(steps + 1):
                angle = start + span * i / steps
                x, y = self._orbit_point(center_x, center_y, rx, ry, angle)
                if i == 0:
                    cr.move_to(x, y)
                else:
                    cr.line_to(x, y)
            cr.stroke()
            self._draw_generation_head(
                cr, center_x, center_y, rx, ry, start + span,
                stroke_rgb, fill_rgb, arc_alpha)

        # The logo spins a full turn in 3D on top of the orbit. Its
        # colour steps slowly through the XO wheel (discrete so the SVG
        # is only re-rasterised occasionally, not every frame).
        xo_stroke, xo_fill = self._xo_pulse_color(int(t / 1.2))
        self._draw_spinning_xo(
            cr, center_x, center_y, t, xo_stroke, xo_fill, entrance,
            spinning=True)
        return False

    def _draw_generation_sweep(self, cr, center_x, center_y, rx, ry,
                               head_angle, stroke_rgb, fill_rgb, alpha):
        # A short, softly fading trail — restrained, not a comet. It
        # dims on the far side of the orbit and brightens on the near
        # side, selling the sense of depth.
        tail_span = math.radians(70)
        segments = 20
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_width(max(1, style.zoom(2)))
        prev = None
        for i in range(segments + 1):
            frac = i / float(segments)
            angle = head_angle - tail_span * frac
            point = self._orbit_point(center_x, center_y, rx, ry, angle)
            if prev is not None:
                depth = 0.55 + 0.45 * (0.5 + 0.5 * math.sin(angle))
                cr.set_source_rgba(
                    *stroke_rgb,
                    0.30 * alpha * depth * (1.0 - frac) ** 2.0)
                cr.move_to(*prev)
                cr.line_to(*point)
                cr.stroke()
            prev = point
        self._draw_generation_head(
            cr, center_x, center_y, rx, ry, head_angle,
            stroke_rgb, fill_rgb, alpha)

    def _draw_generation_head(self, cr, center_x, center_y, rx, ry,
                              angle, stroke_rgb, fill_rgb, alpha):
        head_x, head_y = self._orbit_point(center_x, center_y, rx, ry, angle)
        depth = 0.55 + 0.45 * (0.5 + 0.5 * math.sin(angle))
        alpha = alpha * depth
        glow = cairo.RadialGradient(head_x, head_y, 0,
                                    head_x, head_y, style.zoom(7))
        glow.add_color_stop_rgba(0.0, *stroke_rgb, 0.5 * alpha)
        glow.add_color_stop_rgba(1.0, *stroke_rgb, 0.0)
        cr.set_source(glow)
        cr.arc(head_x, head_y, style.zoom(7), 0, 2.0 * math.pi)
        cr.fill()
        cr.set_source_rgba(*fill_rgb, 0.85 * alpha)
        cr.arc(head_x, head_y, max(2, style.zoom(2)), 0, 2.0 * math.pi)
        cr.fill()

    def _pulse_generation_progress(self):
        self._generation_tick_count += 1
        if self._preview_generation_progress is not None and \
                not self._generation_has_fraction:
            self._preview_generation_progress.pulse()

        xo_icon = self._preview_generation_xo
        if xo_icon is not None and not self._generation_anim_done and \
                self._generation_tick_count % 4 == 0:
            # Drift through the XO color wheel one neighbor at a time,
            # like Sugar's boot pulse — slow enough to feel calm.
            stroke, fill = self._xo_pulse_color(
                self._generation_tick_count // 4)
            try:
                xo_icon.props.stroke_color = stroke
                xo_icon.props.fill_color = fill
            except Exception:
                pass

        fun = self._preview_generation_fun
        if fun is not None and self._generation_tick_count % 9 == 0:
            messages = self._generation_fun_messages()
            text = messages[
                (self._generation_tick_count // 9) % len(messages)]
            if self._preview_generation_canvas is not None:
                self._generation_fun_next = text
            else:
                fun.set_text(text)
        return True

    def _update_generation_animation(self, stage, fraction, message):
        if fraction > 0:
            self._generation_has_fraction = True
            self._generation_target_fraction = max(
                0.0, min(0.98, float(fraction)))
        if self._preview_generation_progress is not None:
            self._preview_generation_progress.show()
            if fraction > 0:
                self._preview_generation_progress.set_fraction(
                    max(0.0, min(0.98, float(fraction))))
        if self._preview_generation_stage is not None:
            # Hand the message to the crossfade; the tick eases the old
            # line out and the new one in, and keeps the percent counting.
            if message and message != self._generation_stage_message:
                self._generation_stage_next = message
            self._preview_generation_stage.show()
        self._set_generation_step_active(
            self._generation_step_index_for_stage(stage))

    def _complete_generation_animation(self, result=None):
        if self._generation_animation_id:
            GLib.source_remove(self._generation_animation_id)
            self._generation_animation_id = 0
        if self._preview_generation_progress is not None:
            self._preview_generation_progress.set_fraction(1.0)
            self._preview_generation_progress.show()
        if self._preview_generation_xo is not None:
            # Settle the pulsing XO on the learner's own colors.
            try:
                from sugar3 import profile
                color = profile.get_color()
                self._preview_generation_xo.props.stroke_color = \
                    color.get_stroke_color()
                self._preview_generation_xo.props.fill_color = \
                    color.get_fill_color()
                self._generation_final_rgb = (
                    self._hex_to_rgb(color.get_stroke_color()),
                    self._hex_to_rgb(color.get_fill_color()))
            except Exception:
                pass
        self._generation_anim_done = True
        self._generation_target_fraction = 1.0
        self._generation_done_at = self._generation_anim_t
        if self._preview_generation_percent is not None:
            self._preview_generation_percent.set_opacity(1.0)
            self._preview_generation_percent.set_markup(
                '100<span size="46%" alpha="50%"> %</span>')
        if self._preview_generation_bar is not None:
            self._preview_generation_bar.queue_draw()
        if self._preview_generation_stage is not None:
            self._generation_stage_next = None
            self._generation_stage_alpha = 1.0
            self._preview_generation_stage.set_opacity(1.0)
            self._preview_generation_stage.set_text(
                _('Your activity is ready!'))
            self._preview_generation_stage.show()
        if self._preview_generation_fun is not None:
            self._generation_fun_next = None
            self._generation_fun_alpha = 1.0
            self._preview_generation_fun.set_opacity(1.0)
            self._preview_generation_fun.set_text(_('Have fun exploring!'))
        self._set_generation_step_active(4)
        if self._generation_animation_hide_id:
            GLib.source_remove(self._generation_animation_hide_id)
        self._generation_animation_hide_id = GLib.timeout_add(
            700, self._show_generated_activity_preview, result)

    def _show_generated_activity_preview(self, result):
        self._generation_animation_hide_id = 0
        self._stop_generation_animation()
        if result is not None:
            self._render_generated_activity_preview(result)
        return False

    def _render_generated_activity_preview(self, result):
        try:
            if self._render_live_generated_activity_preview(result):
                return
        except Exception:
            logging.exception('Could not embed live activity preview')

        self._clear_activity_preview()

        error_box = Gtk.VBox(spacing=style.zoom(12))
        error_box.set_halign(Gtk.Align.CENTER)
        error_box.set_valign(Gtk.Align.CENTER)
        error_box.set_border_width(style.zoom(30))
        # Amber, recoverable framing: the code exists and can be reviewed or
        # refined, unlike a hard generation failure (which produced nothing).
        error_box.get_style_context().add_class('create-ai-error-preview')

        error_icon = Gtk.Label('⚠')
        error_icon.set_markup(
            '<span size="xx-large">⚠</span>')
        error_box.pack_start(error_icon, False, False, 0)

        error_title = Gtk.Label(
            _('Preview could not render this activity'))
        error_title.get_style_context().add_class(
            'create-ai-generated-title')
        error_box.pack_start(error_title, False, False, 0)

        error_note = Gtk.Label(
            _('The generated code has an issue that prevents live '
              'preview. Switch to the Review tab to see the code, '
              'or type a refinement to fix it.'))
        error_note.get_style_context().add_class('create-ai-meta-note')
        error_note.set_line_wrap(True)
        error_note.set_max_width_chars(60)
        error_note.set_justify(Gtk.Justification.CENTER)
        error_box.pack_start(error_note, False, False, 0)

        if self._last_preview_error:
            friendly_err = _format_user_friendly_error(
                self._last_preview_error)
            error_detail = Gtk.Label(friendly_err)
            error_detail.get_style_context().add_class(
                'create-ai-generation-stage')
            error_detail.set_line_wrap(True)
            error_detail.set_max_width_chars(70)
            error_detail.set_justify(Gtk.Justification.CENTER)
            error_box.pack_start(error_detail, False, False, 0)
            try:
                self._append_chat_status(
                    _('Preview issue: %s')
                    % friendly_err)
            except Exception:
                logging.exception('Could not post preview issue to chat')

        self._preview_content_box.pack_start(error_box, True, True, 0)
        error_box.show_all()

    def _render_live_generated_activity_preview(self, result):
        project_path = getattr(result, 'project_path', '')
        if not project_path:
            return False

        try:
            from preview.runner import render_activity_preview
            preview, canvas, toolbar = render_activity_preview(
                project_path,
                getattr(result.spec, 'name', '') or _('Generated Activity'),
            )
        except Exception as error:
            logging.exception('Could not render live generated activity')
            self._last_preview_error = str(error)
            return False

        if preview is None or not isinstance(canvas, Gtk.Widget):
            logging.error(
                'Live preview failed for %s: %s',
                project_path, canvas)
            self._last_preview_error = str(canvas)
            return False
        self._last_preview_error = ''

        self._clear_activity_preview()

        shell = Gtk.EventBox()
        shell.get_style_context().add_class('create-ai-generated-preview')
        shell.set_hexpand(True)
        shell.set_vexpand(True)
        shell.add_events(Gdk.EventMask.BUTTON_PRESS_MASK |
                         Gdk.EventMask.BUTTON_RELEASE_MASK |
                         Gdk.EventMask.POINTER_MOTION_MASK |
                         Gdk.EventMask.BUTTON1_MOTION_MASK)
        shell.connect('button-press-event', self.__preview_shell_press_cb)
        shell.connect('motion-notify-event', self.__preview_shell_motion_cb)
        shell.connect('button-release-event', self.__preview_shell_release_cb)
        shell.connect_after('draw', self.__preview_shell_draw_after_cb)
        # With live edit on, the shell's input window sits above the
        # activity so clicks and drags select targets instead of playing.
        shell.set_above_child(self._live_edit_enabled)
        self._preview_shell = shell
        self._select_start = None
        self._select_rect = None

        box = Gtk.VBox(spacing=style.zoom(6))
        box.set_border_width(style.zoom(4))
        box.set_hexpand(True)
        box.set_vexpand(True)
        shell.add(box)

        if isinstance(toolbar, Gtk.Widget):
            self._detach_preview_widget(toolbar)
            toolbar.set_hexpand(True)
            box.pack_start(toolbar, False, False, 0)

        self._detach_preview_widget(canvas)
        canvas.set_hexpand(True)
        canvas.set_vexpand(True)
        box.pack_start(canvas, True, True, 0)

        # Keyboard-controlled activities receive key events only when the
        # canvas can take focus. Make it focusable, refocus it on click, and
        # forward keys up to any handlers the activity connected on its
        # window (the common `self.connect('key-press-event', ...)` pattern),
        # since that window is never shown in the preview.
        canvas.set_can_focus(True)
        canvas.add_events(Gdk.EventMask.KEY_PRESS_MASK |
                          Gdk.EventMask.KEY_RELEASE_MASK)
        canvas.connect('button-press-event', self.__preview_canvas_focus_cb)
        shell.connect('key-press-event', self.__preview_key_event_cb)
        shell.connect('key-release-event', self.__preview_key_event_cb)

        self._live_preview_canvas = canvas
        self._live_preview_activity = preview
        self._preview_content_box.pack_start(shell, True, True, 0)
        shell.show_all()
        GObject.idle_add(self._focus_live_preview_canvas)
        GObject.idle_add(self._refresh_preview_layout)
        # Attach live-edit handlers after the shell is shown so any failure
        # here never blanks the preview.
        try:
            self._attach_live_edit_handlers_to_preview(
                canvas,
                toolbar if isinstance(toolbar, Gtk.Widget) else None,
            )
        except Exception:
            logging.exception('Could not attach live edit handlers to preview')
        return True

    def _detach_preview_widget(self, widget):
        parent = widget.get_parent()
        if parent is not None:
            parent.remove(widget)

    def _create_quiz_activity_preview(self, plan):
        box = Gtk.VBox(spacing=style.zoom(8))
        box.get_style_context().add_class('create-ai-generated-body')

        questions = plan.get('questions') or []
        first = questions[0] if questions else {}
        question_text = first.get(
            'question', _('What is one idea you can explain?'))

        label = Gtk.Label(_('Question 1'))
        label.get_style_context().add_class('create-ai-generated-kicker')
        label.set_xalign(0)
        box.pack_start(label, False, False, 0)

        question = Gtk.Label(question_text)
        question.get_style_context().add_class('create-ai-generated-question')
        question.set_xalign(0)
        question.set_line_wrap(True)
        box.pack_start(question, True, True, 0)

        entry = Gtk.Entry()
        entry.set_placeholder_text(_('Type your answer here'))
        entry.get_style_context().add_class('create-ai-generated-entry')
        entry.connect('button-press-event',
                      self.__preview_target_button_press_event_cb,
                      _('quiz answer input'))
        box.pack_start(entry, False, False, 0)

        row = Gtk.HBox(spacing=style.zoom(6))
        box.pack_start(row, False, False, 0)
        button = Gtk.Button.new_with_label(_('Check answer'))
        button.get_style_context().add_class('create-ai-generated-action')
        row.pack_start(button, False, False, 0)
        feedback = Gtk.Label(_('Score: 0'))
        feedback.get_style_context().add_class('create-ai-generated-summary')
        row.pack_start(feedback, False, False, 0)
        return box

    def _create_chess_activity_preview(self, plan):
        box = Gtk.VBox(spacing=style.zoom(8))
        box.get_style_context().add_class('create-ai-generated-body')
        box.set_hexpand(True)
        box.set_vexpand(True)
        show_move_log = plan.get('chess_show_move_log', True)

        status = Gtk.Label(_('White to move. Select a piece.'))
        status.get_style_context().add_class('create-ai-generated-summary')
        status.set_justify(Gtk.Justification.CENTER)
        box.pack_start(status, False, False, 0)

        play_area = Gtk.HBox(spacing=style.zoom(16))
        play_area.set_halign(Gtk.Align.FILL)
        play_area.set_valign(Gtk.Align.FILL)
        box.pack_start(play_area, True, True, 0)

        board_frame = Gtk.Alignment(xalign=0.5, yalign=0.5, xscale=0,
                                    yscale=0)
        play_area.pack_start(board_frame, True, True, 0)

        board_box = Gtk.VBox(spacing=style.zoom(4))
        board_frame.add(board_box)

        files = Gtk.HBox(spacing=style.zoom(2))
        files.set_halign(Gtk.Align.CENTER)
        files.pack_start(Gtk.Label(label='  '), False, False, 0)
        for file_name in 'abcdefgh':
            label = Gtk.Label(label=file_name)
            label.get_style_context().add_class('create-ai-generated-summary')
            label.set_size_request(style.zoom(62), style.zoom(16))
            files.pack_start(label, False, False, 0)
        board_box.pack_start(files, False, False, 0)

        board_row = Gtk.HBox(spacing=style.zoom(6))
        board_box.pack_start(board_row, False, False, 0)

        ranks = Gtk.VBox(spacing=style.zoom(2))
        board_row.pack_start(ranks, False, False, 0)

        grid = Gtk.Grid(row_spacing=style.zoom(2), column_spacing=style.zoom(2))
        grid.set_halign(Gtk.Align.CENTER)
        grid.set_valign(Gtk.Align.CENTER)
        board_row.pack_start(grid, False, False, 0)

        side = Gtk.VBox(spacing=style.zoom(8))
        side.set_size_request(style.zoom(320), -1)
        side.set_valign(Gtk.Align.FILL)
        play_area.pack_start(side, False, False, 0)

        hint = Gtk.Label(
            _('Use the preview like the activity: pick a piece, then choose '
              'where it should move. The generated activity saves this work '
              'in the Journal.'))
        hint.get_style_context().add_class('create-ai-generated-summary')
        hint.set_xalign(0)
        hint.set_line_wrap(True)
        side.pack_start(hint, False, False, 0)

        log = None
        if show_move_log:
            log_frame = Gtk.EventBox()
            log_frame.get_style_context().add_class('create-ai-generated-log')
            log_frame.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
            log_frame.connect('button-press-event',
                              self.__preview_target_button_press_event_cb,
                              _('move log panel'))
            side.pack_start(log_frame, True, True, 0)

            log_box = Gtk.VBox(spacing=style.zoom(5))
            log_box.set_border_width(style.zoom(9))
            log_frame.add(log_box)

            log_title = Gtk.Label(_('Move log'))
            log_title.get_style_context().add_class(
                'create-ai-generated-kicker')
            log_title.set_xalign(0)
            log_box.pack_start(log_title, False, False, 0)

            log = Gtk.Label()
            log.get_style_context().add_class('create-ai-generated-summary')
            log.set_xalign(0)
            log.set_yalign(0)
            log.set_line_wrap(True)
            log_box.pack_start(log, True, True, 0)
        else:
            clean_note = Gtk.Label(
                _('Clean board mode: move history is hidden.'))
            clean_note.get_style_context().add_class(
                'create-ai-generated-summary')
            clean_note.set_xalign(0)
            clean_note.set_line_wrap(True)
            side.pack_start(clean_note, False, False, 0)

        reset = Gtk.Button.new_with_label(_('Reset preview'))
        reset.get_style_context().add_class('create-ai-generated-action')
        reset.connect('button-press-event',
                      self.__preview_target_button_press_event_cb,
                      _('reset control'))
        side.pack_start(reset, False, False, 0)

        pieces = [
            ['♜', '♞', '♝', '♛', '♚', '♝', '♞', '♜'],
            ['♟', '♟', '♟', '♟', '♟', '♟', '♟', '♟'],
            ['', '', '', '', '', '', '', ''],
            ['', '', '', '', '', '', '', ''],
            ['', '', '', '', '', '', '', ''],
            ['', '', '', '', '', '', '', ''],
            ['♙', '♙', '♙', '♙', '♙', '♙', '♙', '♙'],
            ['♖', '♘', '♗', '♕', '♔', '♗', '♘', '♖'],
        ]
        state = {
            'board': [row[:] for row in pieces],
            'turn': 'white',
            'selected': None,
            'moves': [],
            'show_move_log': show_move_log,
        }
        buttons = []
        for row in range(8):
            rank = Gtk.Label(label=str(8 - row))
            rank.get_style_context().add_class('create-ai-generated-summary')
            rank.set_size_request(style.zoom(14), style.zoom(58))
            ranks.pack_start(rank, False, False, 0)
            button_row = []
            for col in range(8):
                label = pieces[row][col] or ' '
                button = Gtk.Button.new_with_label(label)
                button.get_style_context().add_class(
                    'create-ai-generated-chess-square')
                if (row + col) % 2:
                    button.get_style_context().add_class(
                        'create-ai-generated-chess-dark')
                button.set_size_request(style.zoom(62), style.zoom(58))
                button.connect('clicked',
                               self.__generated_chess_square_clicked_cb,
                               status, state, buttons, log, row, col)
                grid.attach(button, col, row, 1, 1)
                button_row.append(button)
            buttons.append(button_row)
        reset.connect('clicked', self.__generated_chess_reset_clicked_cb,
                      status, state, buttons, log, pieces)
        self._refresh_generated_chess_preview(status, state, buttons, log)
        return box

    def _create_carrom_activity_preview(self, plan):
        box = Gtk.VBox(spacing=style.zoom(8))
        box.get_style_context().add_class('create-ai-generated-body')
        box.set_hexpand(True)
        box.set_vexpand(True)

        status = Gtk.Label(
            _('Student A to shoot. Click the board to place the striker aim.'))
        status.get_style_context().add_class('create-ai-generated-summary')
        status.set_line_wrap(True)
        status.set_xalign(0)
        box.pack_start(status, False, False, 0)

        play_area = Gtk.HBox(spacing=style.zoom(16))
        play_area.set_halign(Gtk.Align.FILL)
        play_area.set_valign(Gtk.Align.FILL)
        box.pack_start(play_area, True, True, 0)

        drawing = Gtk.DrawingArea()
        drawing.set_size_request(style.zoom(560), style.zoom(420))
        drawing.get_style_context().add_class('create-ai-generated-canvas')
        drawing.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        play_area.pack_start(drawing, True, True, 0)

        side = Gtk.VBox(spacing=style.zoom(8))
        side.set_size_request(style.zoom(320), -1)
        side.set_valign(Gtk.Align.FILL)
        play_area.pack_start(side, False, False, 0)

        score = Gtk.Label()
        score.get_style_context().add_class('create-ai-generated-summary')
        score.set_xalign(0)
        score.set_line_wrap(True)
        side.pack_start(score, False, False, 0)

        buttons = Gtk.Grid(row_spacing=style.zoom(5),
                           column_spacing=style.zoom(5))
        side.pack_start(buttons, False, False, 0)

        log_frame = Gtk.EventBox()
        log_frame.get_style_context().add_class('create-ai-generated-log')
        log_frame.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        log_frame.connect('button-press-event',
                          self.__preview_target_button_press_event_cb,
                          _('carrom shot log'))
        side.pack_start(log_frame, True, True, 0)

        log_box = Gtk.VBox(spacing=style.zoom(5))
        log_box.set_border_width(style.zoom(8))
        log_frame.add(log_box)

        log_title = Gtk.Label(_('Shot log'))
        log_title.get_style_context().add_class('create-ai-generated-kicker')
        log_title.set_xalign(0)
        log_box.pack_start(log_title, False, False, 0)

        log = Gtk.Label()
        log.get_style_context().add_class('create-ai-generated-summary')
        log.set_xalign(0)
        log.set_yalign(0)
        log.set_line_wrap(True)
        log_box.pack_start(log, True, True, 0)

        state = {
            'turn': 'A',
            'scores': {'A': 0, 'B': 0},
            'fouls': {'A': 0, 'B': 0},
            'coins': {'white': 9, 'black': 9, 'queen': 1},
            'aim': [0.5, 0.82],
            'log': [],
        }
        actions = (
            (_('Pocket white'), 'white'),
            (_('Pocket black'), 'black'),
            (_('Pocket queen'), 'queen'),
            (_('Foul'), 'foul'),
            (_('Switch turn'), 'switch'),
            (_('Reset'), 'reset'),
        )
        for index, item in enumerate(actions):
            label, action = item
            button = Gtk.Button.new_with_label(label)
            button.get_style_context().add_class('create-ai-generated-action')
            button.connect('clicked',
                           self.__generated_carrom_action_clicked_cb,
                           action, state, status, score, log, drawing)
            buttons.attach(button, index % 2, index // 2, 1, 1)

        drawing.connect('draw', self.__generated_carrom_draw_cb, state)
        drawing.connect('button-press-event',
                        self.__generated_carrom_board_press_cb,
                        state, status, score, log)
        self._refresh_generated_carrom_preview(
            status, score, log, drawing, state)
        return box

    def _create_grid_activity_preview(self, plan):
        box = Gtk.VBox(spacing=style.zoom(8))
        box.get_style_context().add_class('create-ai-generated-body')

        grid = Gtk.Grid(row_spacing=style.zoom(6), column_spacing=style.zoom(6))
        grid.set_halign(Gtk.Align.CENTER)
        box.pack_start(grid, True, True, 0)
        for index in range(16):
            button = Gtk.ToggleButton.new_with_label(str(index + 1))
            button.get_style_context().add_class('create-ai-generated-tile')
            button.set_size_request(style.zoom(48), style.zoom(40))
            button.connect('clicked',
                           self.__generated_grid_tile_clicked_cb,
                           index)
            if index in (1, 4, 6, 9, 11, 14):
                button.set_active(True)
            grid.attach(button, index % 4, index // 4, 1, 1)

        status = Gtk.Label(_('6 squares are part of your pattern.'))
        status.get_style_context().add_class('create-ai-generated-summary')
        status.set_justify(Gtk.Justification.CENTER)
        box.pack_start(status, False, False, 0)
        return box

    def _create_canvas_activity_preview(self, plan, source=''):
        box = Gtk.VBox(spacing=style.zoom(8))
        box.get_style_context().add_class('create-ai-generated-body')
        box.set_hexpand(True)
        box.set_vexpand(True)

        drawing = Gtk.DrawingArea()
        drawing.set_size_request(style.zoom(720), style.zoom(320))
        drawing.get_style_context().add_class('create-ai-generated-canvas')
        drawing.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        drawing.connect('button-press-event',
                        self.__preview_target_button_press_event_cb,
                        _('drawing canvas'))
        drawing.connect('draw', self.__generated_canvas_draw_cb)
        box.pack_start(drawing, True, True, 0)

        row = Gtk.HBox(spacing=style.zoom(6))
        row.set_halign(Gtk.Align.CENTER)
        box.pack_start(row, False, False, 0)
        labels = self._activity_source_canvas_actions(source)
        if not labels:
            labels = [_('Draw'), _('Clear drawing')]
        for label in labels[:6]:
            button = Gtk.Button.new_with_label(label)
            button.get_style_context().add_class('create-ai-generated-action')
            row.pack_start(button, False, False, 0)
        return box

    def _get_generated_activity_source(self, result):
        files = getattr(result, 'files', None)
        if not isinstance(files, dict):
            return ''
        return files.get('activity.py') or files.get('./activity.py') or ''

    def _source_mentions_paired_canvas(self, source):
        text = (source or '').lower()
        if not self._source_mentions_canvas(source):
            return False
        pair_hits = sum(phrase in text for phrase in (
            'student a',
            'student b',
            'switch turn',
            'two student',
            'two learner',
            'partner',
            'shared drawing',
            'take turns',
            'together',
        ))
        tool_hits = len(self._activity_source_canvas_tools(source))
        if self._source_has_label(source, _('Undo last mark')):
            tool_hits += 1
        if self._source_has_label(source, _('Clear drawing')):
            tool_hits += 1
        return pair_hits >= 2 and tool_hits >= 2

    def _source_mentions_canvas(self, source):
        text = (source or '').lower()
        return (
            ('drawingarea' in text or 'drawing area' in text) and
            any(phrase in text for phrase in (
                'canvas', 'draw', 'drawing', 'paint', 'sketch', 'stroke'))
        )

    def _source_mentions_turn_drawing_canvas(self, source):
        text = (source or '').lower()
        if not self._source_mentions_canvas(source):
            return False
        return (
            'switch turn' in text and
            ('label mode' in text or 'label_entry' in text) and
            ('brush_spin' in text or 'brush size' in text or 'size:' in text)
        )

    def _source_has_label(self, source, label):
        if not source or not label:
            return False
        return ("'%s'" % label) in source or ('"%s"' % label) in source

    def _activity_source_canvas_actions(self, source):
        candidates = (
            _('Draw'),
            _('Free Draw'),
            _('Line'),
            _('Rectangle'),
            _('Circle'),
            _('Eraser'),
            _('Undo last mark'),
            _('Clear drawing'),
        )
        labels = []
        for label in candidates:
            if self._source_has_label(source, label):
                labels.append(label)
        return labels

    def _is_paired_canvas_activity(self, plan):
        fields = [
            plan.get('activity_kind', ''),
            plan.get('summary', ''),
            plan.get('interaction_model', ''),
            plan.get('learner_goal', ''),
            plan.get('state_schema', ''),
        ]
        for key in ('ui_regions', 'features', 'learner_steps',
                    'classroom_flow'):
            value = plan.get(key)
            if isinstance(value, list):
                fields.extend(str(item) for item in value)
        text = ' '.join(fields).lower()
        return any(phrase in text for phrase in (
            'student a',
            'student b',
            'two student',
            'two learners',
            'partner',
            'paired',
            'shared drawing',
            'take turns',
            'switch turns',
            'together',
        ))

    def _create_turn_drawing_activity_preview(self, plan, source=''):
        box = Gtk.VBox(spacing=style.zoom(8))
        box.get_style_context().add_class('create-ai-generated-body')
        box.set_hexpand(True)
        box.set_vexpand(True)

        state = {
            'current_turn': 1,
            'turn_counts': {1: 0, 2: 0},
            'student_colors': {
                1: (0.9, 0.2, 0.2, 1.0),
                2: (0.2, 0.4, 0.9, 1.0),
            },
            'brush_size': 3,
            'strokes': [],
            'labels': [],
            'current_stroke': None,
        }

        controls = Gtk.HBox(spacing=style.zoom(8))
        controls.set_halign(Gtk.Align.FILL)
        box.pack_start(controls, False, False, 0)

        status = Gtk.Label()
        status.get_style_context().add_class('create-ai-generated-summary')
        status.set_xalign(0)
        controls.pack_start(status, False, False, 0)

        palette = Gtk.HBox(spacing=style.zoom(2))
        controls.pack_start(palette, False, False, style.zoom(4))
        colors = [
            ('#e74c3c', (0.9, 0.2, 0.2, 1.0)),
            ('#2ecc71', (0.2, 0.7, 0.2, 1.0)),
            ('#3498db', (0.2, 0.4, 0.9, 1.0)),
            ('#f1c40f', (0.9, 0.8, 0.2, 1.0)),
            ('#9b59b6', (0.7, 0.2, 0.7, 1.0)),
            ('#000000', (0.1, 0.1, 0.1, 1.0)),
        ]
        for hex_color, rgba in colors:
            button = Gtk.Button()
            button.get_style_context().add_class('create-ai-generated-action')
            label = Gtk.Label()
            label.set_markup(
                '<span size="large" foreground="%s">■</span>' % hex_color)
            button.add(label)
            button.connect('clicked',
                           self.__turn_preview_color_clicked_cb,
                           state, rgba)
            palette.pack_start(button, False, False, 0)

        size_row = Gtk.HBox(spacing=style.zoom(3))
        size_row.pack_start(Gtk.Label(label=_('Size:')), False, False, 0)
        adjustment = Gtk.Adjustment(value=3, lower=1, upper=20,
                                    step_increment=1)
        brush_spin = Gtk.SpinButton()
        brush_spin.set_adjustment(adjustment)
        brush_spin.set_numeric(True)
        brush_spin.connect('value-changed',
                           self.__turn_preview_brush_changed_cb,
                           state)
        size_row.pack_start(brush_spin, False, False, 0)
        controls.pack_start(size_row, False, False, style.zoom(4))

        label_entry = Gtk.Entry()
        label_entry.set_placeholder_text(_('Type label...'))
        label_entry.set_width_chars(14)
        controls.pack_start(label_entry, False, False, 0)

        label_toggle = Gtk.ToggleButton.new_with_label(_('Label Mode'))
        label_toggle.get_style_context().add_class(
            'create-ai-generated-action')
        controls.pack_start(label_toggle, False, False, 0)

        switch = Gtk.Button.new_with_label(_('Switch Turn ->'))
        switch.get_style_context().add_class('create-ai-generated-action')
        switch.connect('clicked',
                       self.__turn_preview_switch_clicked_cb,
                       state, status)
        controls.pack_end(switch, False, False, 0)

        drawing = Gtk.DrawingArea()
        drawing.set_size_request(style.zoom(900), style.zoom(420))
        drawing.get_style_context().add_class('create-ai-generated-canvas')
        drawing.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK |
            Gdk.EventMask.BUTTON_RELEASE_MASK |
            Gdk.EventMask.POINTER_MOTION_MASK
        )
        drawing.connect('draw', self.__turn_preview_draw_cb, state)
        drawing.connect('button-press-event',
                        self.__turn_preview_press_cb,
                        state, label_entry, label_toggle)
        drawing.connect('motion-notify-event',
                        self.__turn_preview_motion_cb, state)
        drawing.connect('button-release-event',
                        self.__turn_preview_release_cb, state)
        box.pack_start(drawing, True, True, 0)

        note = Gtk.Label(
            _('Preview mirrors the generated activity.py controls. Install '
              'and open to run the exact Sugar activity.'))
        note.get_style_context().add_class('create-ai-generated-summary')
        note.set_xalign(0)
        note.set_line_wrap(True)
        box.pack_start(note, False, False, 0)

        self._refresh_turn_preview_status(status, state)
        return box

    def _create_paired_canvas_activity_preview(self, plan, source=''):
        box = Gtk.HBox(spacing=style.zoom(10))
        box.get_style_context().add_class('create-ai-generated-body')
        box.set_hexpand(True)
        box.set_vexpand(True)

        state = {
            'active': 'A',
            'tool': _('Free Draw'),
            'marks_a': 1,
            'marks_b': 1,
        }

        side = Gtk.VBox(spacing=style.zoom(7))
        side.set_size_request(style.zoom(235), -1)
        box.pack_start(side, False, False, 0)

        partner_label = Gtk.Label(_('Partner controls'))
        partner_label.get_style_context().add_class('create-ai-generated-kicker')
        partner_label.set_xalign(0)
        side.pack_start(partner_label, False, False, 0)

        status = Gtk.Label()
        status.get_style_context().add_class('create-ai-generated-summary')
        status.set_xalign(0)
        status.set_line_wrap(True)
        side.pack_start(status, False, False, 0)

        student_row = Gtk.HBox(spacing=style.zoom(5))
        side.pack_start(student_row, False, False, 0)
        for student, label in (('A', _('Student A')), ('B', _('Student B'))):
            button = Gtk.Button.new_with_label(label)
            button.get_style_context().add_class('create-ai-generated-action')
            button.connect('clicked',
                           self.__paired_preview_student_clicked_cb,
                           state, status, student)
            student_row.pack_start(button, True, True, 0)

        switch = Gtk.Button.new_with_label(_('Switch Turn'))
        switch.get_style_context().add_class('create-ai-generated-action')
        switch.connect('clicked', self.__paired_preview_switch_clicked_cb,
                       state, status)
        side.pack_start(switch, False, False, 0)

        tools_label = Gtk.Label(_('Drawing tools'))
        tools_label.get_style_context().add_class('create-ai-generated-kicker')
        tools_label.set_xalign(0)
        side.pack_start(tools_label, False, False, 0)

        tool_grid = Gtk.Grid(row_spacing=style.zoom(4),
                             column_spacing=style.zoom(4))
        side.pack_start(tool_grid, False, False, 0)
        tools = self._activity_source_canvas_tools(source)
        if not tools:
            tools = [
                _('Free Draw'), _('Line'), _('Rectangle'),
                _('Circle'), _('Point'), _('Eraser'),
            ]
        for index, tool in enumerate(tools):
            button = Gtk.Button.new_with_label(tool)
            button.get_style_context().add_class('create-ai-generated-action')
            button.connect('clicked',
                           self.__paired_preview_tool_clicked_cb,
                           state, status, tool)
            tool_grid.attach(button, index % 2, index // 2, 1, 1)

        sample = Gtk.Button.new_with_label(_('Add sample mark'))
        sample.get_style_context().add_class('create-ai-generated-action')
        sample.connect('clicked', self.__paired_preview_mark_clicked_cb,
                       state, status)
        side.pack_start(sample, False, False, 0)

        clear = Gtk.Button.new_with_label(_('Clear preview'))
        clear.get_style_context().add_class('create-ai-generated-action')
        clear.connect('clicked', self.__paired_preview_clear_clicked_cb,
                      state, status)
        side.pack_start(clear, False, False, 0)

        if 'undo' in (source or '').lower():
            undo = Gtk.Button.new_with_label(_('Undo last mark'))
            undo.get_style_context().add_class('create-ai-generated-action')
            undo.connect('button-press-event',
                         self.__preview_target_button_press_event_cb,
                         _('undo control'))
            side.pack_start(undo, False, False, 0)

        words = Gtk.Label(_('Word bank: pattern, symmetry, turn, shape, '
                            'coordinate, repeat, rule'))
        words.get_style_context().add_class('create-ai-generated-summary')
        words.set_xalign(0)
        words.set_line_wrap(True)
        side.pack_start(words, False, False, 0)

        right = Gtk.VBox(spacing=style.zoom(7))
        box.pack_start(right, True, True, 0)

        drawing = Gtk.DrawingArea()
        drawing.set_size_request(style.zoom(760), style.zoom(360))
        drawing.get_style_context().add_class('create-ai-generated-canvas')
        drawing.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        drawing.connect('button-press-event',
                        self.__preview_target_button_press_event_cb,
                        _('shared drawing canvas'))
        drawing.connect('draw', self.__paired_canvas_draw_cb, state)
        right.pack_start(drawing, True, True, 0)

        explain = Gtk.TextView()
        explain.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        explain.get_buffer().set_text(
            _('We used a repeating shape rule and took turns adding marks.'))
        explain.connect('button-press-event',
                        self.__preview_target_button_press_event_cb,
                        _('partner explanation box'))
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.set_size_request(-1, style.zoom(88))
        scroll.add(explain)
        right.pack_start(scroll, False, True, 0)

        self._refresh_paired_preview_status(status, state)
        return box

    def _activity_source_canvas_tools(self, source):
        candidates = (
            _('Free Draw'),
            _('Line'),
            _('Rectangle'),
            _('Circle'),
            _('Point'),
            _('Eraser'),
        )
        labels = []
        for label in candidates:
            if self._source_has_label(source, label):
                labels.append(label)
        return labels

    def _create_narrative_activity_preview(self, plan, result):
        box = Gtk.VBox(spacing=style.zoom(8))
        box.get_style_context().add_class('create-ai-generated-body')

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.set_size_request(style.zoom(450), style.zoom(190))
        text = Gtk.TextView()
        text.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        text.get_buffer().set_text(
            plan.get('starter_text') or result.spec.prompt)
        text.connect('button-press-event',
                     self.__preview_target_button_press_event_cb,
                     _('writing area'))
        scroll.add(text)
        box.pack_start(scroll, True, True, 0)
        return box

    def _create_utility_activity_preview(self, plan, result):
        mode = plan.get('utility_mode', 'word_counter')
        if mode == 'counter':
            return self._create_counter_activity_preview()
        if mode == 'timer':
            return self._create_timer_activity_preview()

        box = Gtk.VBox(spacing=style.zoom(8))
        box.get_style_context().add_class('create-ai-generated-body')

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.set_size_request(style.zoom(450), style.zoom(160))
        text = Gtk.TextView()
        text.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        text.get_buffer().set_text(result.spec.prompt)
        text.connect('button-press-event',
                     self.__preview_target_button_press_event_cb,
                     _('utility text area'))
        scroll.add(text)
        box.pack_start(scroll, True, True, 0)

        count = len(result.spec.prompt.split())
        label = Gtk.Label(_('%d words, %d characters') %
                          (count, len(result.spec.prompt)))
        label.get_style_context().add_class('create-ai-generated-summary')
        label.set_xalign(0)
        box.pack_start(label, False, False, 0)
        return box

    def _create_counter_activity_preview(self):
        box = Gtk.VBox(spacing=style.zoom(10))
        box.get_style_context().add_class('create-ai-generated-body')
        box.set_halign(Gtk.Align.CENTER)

        count = Gtk.Label('0')
        count.get_style_context().add_class('create-ai-generated-title')
        count.set_margin_top(style.zoom(24))
        count.set_margin_bottom(style.zoom(12))
        count.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        count.connect('button-press-event',
                      self.__preview_target_button_press_event_cb,
                      _('counter display'))
        box.pack_start(count, True, True, 0)

        state = {'count': 0}
        row = Gtk.HBox(spacing=style.zoom(8))
        row.set_halign(Gtk.Align.CENTER)
        box.pack_start(row, False, False, 0)
        for label, amount in ((_('-1'), -1), (_('+1'), 1)):
            button = Gtk.Button.new_with_label(label)
            button.get_style_context().add_class('create-ai-generated-action')
            button.connect('clicked',
                           self.__generated_counter_clicked_cb,
                           count, state, amount)
            row.pack_start(button, False, False, 0)

        reset = Gtk.Button.new_with_label(_('Reset'))
        reset.get_style_context().add_class('create-ai-generated-action')
        reset.connect('clicked',
                      self.__generated_counter_reset_clicked_cb,
                      count, state)
        row.pack_start(reset, False, False, 0)

        note = Gtk.Label(_('Use the count, then explain what it means.'))
        note.get_style_context().add_class('create-ai-generated-summary')
        note.set_justify(Gtk.Justification.CENTER)
        box.pack_start(note, False, False, 0)
        return box

    def _create_timer_activity_preview(self):
        box = Gtk.VBox(spacing=style.zoom(10))
        box.get_style_context().add_class('create-ai-generated-body')
        box.set_halign(Gtk.Align.CENTER)

        timer = Gtk.Label('00:00')
        timer.get_style_context().add_class('create-ai-generated-title')
        timer.set_margin_top(style.zoom(24))
        timer.set_margin_bottom(style.zoom(12))
        timer.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        timer.connect('button-press-event',
                      self.__preview_target_button_press_event_cb,
                      _('timer display'))
        box.pack_start(timer, True, True, 0)

        row = Gtk.HBox(spacing=style.zoom(8))
        row.set_halign(Gtk.Align.CENTER)
        box.pack_start(row, False, False, 0)
        for label in (_('Start'), _('Reset')):
            button = Gtk.Button.new_with_label(label)
            button.get_style_context().add_class('create-ai-generated-action')
            row.pack_start(button, False, False, 0)

        note = Gtk.Label(_('Generated activity includes a working timer.'))
        note.get_style_context().add_class('create-ai-generated-summary')
        note.set_justify(Gtk.Justification.CENTER)
        box.pack_start(note, False, False, 0)
        return box

    def __turn_preview_color_clicked_cb(self, button, state, rgba):
        state['student_colors'][state['current_turn']] = rgba

    def __turn_preview_brush_changed_cb(self, spin, state):
        state['brush_size'] = spin.get_value_as_int()

    def __turn_preview_switch_clicked_cb(self, button, state, status):
        current = state['current_turn']
        state['turn_counts'][current] = \
            state['turn_counts'].get(current, 0) + 1
        state['current_turn'] = 2 if current == 1 else 1
        self._refresh_turn_preview_status(status, state)

    def __turn_preview_press_cb(self, widget, event, state, label_entry,
                                label_toggle):
        if label_toggle.get_active():
            text = label_entry.get_text().strip()
            if text:
                state['labels'].append({
                    'text': text,
                    'x': event.x,
                    'y': event.y,
                    'student_id': state['current_turn'],
                })
                label_entry.set_text('')
                widget.queue_draw()
            return True

        state['current_stroke'] = {
            'points': [(event.x, event.y)],
            'rgba': state['student_colors'][state['current_turn']],
            'width': state['brush_size'],
            'student_id': state['current_turn'],
        }
        return True

    def __turn_preview_motion_cb(self, widget, event, state):
        stroke = state.get('current_stroke')
        if stroke is not None:
            stroke['points'].append((event.x, event.y))
            widget.queue_draw()
        return True

    def __turn_preview_release_cb(self, widget, event, state):
        stroke = state.get('current_stroke')
        if stroke is not None:
            stroke['points'].append((event.x, event.y))
            state['strokes'].append(stroke)
            state['current_stroke'] = None
            widget.queue_draw()
        return True

    def _refresh_turn_preview_status(self, status, state):
        status.set_markup(
            _('<b>Student %(student)d Turn</b>  '
              '(Turns taken: S1=%(s1)d, S2=%(s2)d)') % {
                  'student': state['current_turn'],
                  's1': state['turn_counts'].get(1, 0),
                  's2': state['turn_counts'].get(2, 0),
              }
        )

    def __turn_preview_draw_cb(self, widget, context, state):
        allocation = widget.get_allocation()
        width = allocation.width
        height = allocation.height
        context.set_source_rgb(1, 1, 1)
        context.rectangle(0, 0, width, height)
        context.fill()

        for stroke in state['strokes']:
            self._draw_turn_preview_stroke(context, stroke)
        if state.get('current_stroke'):
            self._draw_turn_preview_stroke(context, state['current_stroke'])

        for label in state['labels']:
            student_id = label.get('student_id', 1)
            rgba = state['student_colors'].get(
                student_id,
                (0.1, 0.1, 0.1, 1.0),
            )
            context.set_source_rgba(*rgba)
            context.arc(label['x'], label['y'], 5, 0, 2 * math.pi)
            context.fill()
            context.set_source_rgb(0, 0, 0)
            context.set_font_size(14)
            context.move_to(label['x'] + 8, label['y'] + 4)
            context.show_text(label.get('text', ''))
        return False

    def _draw_turn_preview_stroke(self, context, stroke):
        points = stroke.get('points', [])
        if len(points) < 2:
            return
        context.set_source_rgba(*stroke.get('rgba', (0.1, 0.1, 0.1, 1.0)))
        context.set_line_width(stroke.get('width', 3))
        context.move_to(points[0][0], points[0][1])
        for x, y in points[1:]:
            context.line_to(x, y)
        context.stroke()

    def __paired_preview_student_clicked_cb(self, button, state, status,
                                            student):
        state['active'] = student
        self._refresh_paired_preview_status(status, state)

    def __paired_preview_switch_clicked_cb(self, button, state, status):
        state['active'] = 'B' if state.get('active') == 'A' else 'A'
        self._refresh_paired_preview_status(status, state)

    def __paired_preview_tool_clicked_cb(self, button, state, status, tool):
        state['tool'] = tool
        self._refresh_paired_preview_status(status, state)

    def __paired_preview_mark_clicked_cb(self, button, state, status):
        if state.get('active') == 'A':
            state['marks_a'] = state.get('marks_a', 0) + 1
            state['active'] = 'B'
        else:
            state['marks_b'] = state.get('marks_b', 0) + 1
            state['active'] = 'A'
        self._refresh_paired_preview_status(status, state)

    def __paired_preview_clear_clicked_cb(self, button, state, status):
        state['marks_a'] = 0
        state['marks_b'] = 0
        state['active'] = 'A'
        self._refresh_paired_preview_status(status, state)

    def _refresh_paired_preview_status(self, status, state):
        active = _('Student A') if state.get('active') == 'A' else \
            _('Student B')
        status.set_text(
            _('Active: %(active)s\nTool: %(tool)s\nMarks: A=%(a)d B=%(b)d\n'
              'Partners take turns, then explain the pattern or rule.') % {
                'active': active,
                'tool': state.get('tool', _('Free Draw')),
                'a': state.get('marks_a', 0),
                'b': state.get('marks_b', 0),
            }
        )

    def __paired_canvas_draw_cb(self, widget, context, state):
        allocation = widget.get_allocation()
        width = allocation.width
        height = allocation.height
        context.set_source_rgb(1, 1, 1)
        context.rectangle(0, 0, width, height)
        context.fill()

        context.set_line_width(1)
        context.set_source_rgb(0.88, 0.88, 0.88)
        step = style.zoom(28)
        for x in range(0, max(step, width), step):
            context.move_to(x, 0)
            context.line_to(x, height)
        for y in range(0, max(step, height), step):
            context.move_to(0, y)
            context.line_to(width, y)
        context.stroke()

        context.set_line_width(2)
        context.set_source_rgb(0.70, 0.70, 0.70)
        context.move_to(width / 2.0, 0)
        context.line_to(width / 2.0, height)
        context.move_to(0, height / 2.0)
        context.line_to(width, height / 2.0)
        context.stroke()

        context.set_line_width(5)
        context.set_source_rgb(0.12, 0.45, 0.78)
        context.move_to(width * 0.14, height * 0.70)
        context.curve_to(width * 0.26, height * 0.22,
                         width * 0.44, height * 0.28,
                         width * 0.54, height * 0.56)
        context.stroke()

        context.set_source_rgb(0.95, 0.50, 0.08)
        context.rectangle(width * 0.62, height * 0.22,
                          width * 0.19, height * 0.23)
        context.stroke()
        context.arc(width * 0.72, height * 0.68,
                    min(width, height) * 0.09, 0, 2 * math.pi)
        context.stroke()

        context.set_font_size(12)
        context.set_source_rgb(0.12, 0.45, 0.78)
        context.move_to(width * 0.14, height * 0.78)
        context.show_text('Student A')
        context.set_source_rgb(0.95, 0.50, 0.08)
        context.move_to(width * 0.62, height * 0.18)
        context.show_text('Student B')
        return False

    def __generated_canvas_draw_cb(self, widget, context):
        allocation = widget.get_allocation()
        width = allocation.width
        height = allocation.height
        context.set_source_rgb(1, 1, 1)
        context.rectangle(0, 0, width, height)
        context.fill()
        context.set_source_rgb(0.88, 0.88, 0.88)
        for x in range(24, max(24, width), 32):
            context.move_to(x, 0)
            context.line_to(x, height)
        for y in range(24, max(24, height), 32):
            context.move_to(0, y)
            context.line_to(width, y)
        context.stroke()
        context.set_source_rgb(0.18, 0.32, 0.62)
        context.set_line_width(4)
        context.move_to(width * 0.18, height * 0.62)
        context.curve_to(width * 0.34, height * 0.20,
                         width * 0.58, height * 0.78,
                         width * 0.82, height * 0.34)
        context.stroke()
        return False

    def __generated_chess_square_clicked_cb(self, button, status, state,
                                            buttons, log, row, col):
        board = state['board']
        piece = board[row][col]
        turn = state['turn']
        selected = state['selected']
        square = self._generated_chess_square_name(row, col)
        self._set_live_edit_target(_('chess board square %s') % square)

        if selected is None:
            if not piece:
                status.set_text(
                    _('Choose a %s piece first.') % turn.capitalize())
                return
            if self._generated_chess_piece_color(piece) != turn:
                status.set_text(
                    _('%s to move. Pick a %s piece.') %
                    (turn.capitalize(), turn))
                return
            state['selected'] = (row, col)
            status.set_text(
                _('Selected %s on %s. Choose a destination.') %
                (self._generated_chess_piece_name(piece), square))
            self._refresh_generated_chess_preview(
                status, state, buttons, log)
            return

        start_row, start_col = selected
        moving = board[start_row][start_col]
        if (row, col) == selected:
            state['selected'] = None
            status.set_text(_('Selection cleared.'))
            self._refresh_generated_chess_preview(
                status, state, buttons, log)
            return

        if piece and self._generated_chess_piece_color(piece) == turn:
            state['selected'] = (row, col)
            status.set_text(
                _('Selected %s on %s. Choose a destination.') %
                (self._generated_chess_piece_name(piece), square))
            self._refresh_generated_chess_preview(
                status, state, buttons, log)
            return

        if not self._generated_chess_can_move(
                board, moving, start_row, start_col, row, col):
            status.set_text(
                _('%s cannot move to %s. Try a legal chess move.') %
                (self._generated_chess_piece_name(moving), square))
            return

        capture = piece
        board[row][col] = moving
        board[start_row][start_col] = ''
        start_square = self._generated_chess_square_name(start_row, start_col)
        move_text = _('%s %s to %s') % (
            self._generated_chess_piece_name(moving),
            start_square,
            square,
        )
        if capture:
            move_text = _('%s captures %s') % (
                move_text, self._generated_chess_piece_name(capture))
        if state.get('show_move_log', True):
            state['moves'].append(move_text)
        state['turn'] = 'black' if turn == 'white' else 'white'
        state['selected'] = None
        status.set_text(
            _('%s. %s to move.') %
            (move_text, state['turn'].capitalize()))
        self._refresh_generated_chess_preview(status, state, buttons, log)

    def __generated_chess_reset_clicked_cb(self, button, status, state,
                                           buttons, log, pieces):
        self._set_live_edit_target(_('reset control'))
        state['board'] = [row[:] for row in pieces]
        state['turn'] = 'white'
        state['selected'] = None
        state['moves'] = []
        status.set_text(_('Board reset. White to move.'))
        self._refresh_generated_chess_preview(status, state, buttons, log)

    def __generated_grid_tile_clicked_cb(self, button, index):
        self._set_live_edit_target(
            _('grid tile %d') % (index + 1))

    def __generated_carrom_board_press_cb(self, widget, event, state,
                                          status, score, log):
        left, top, size = self._generated_square_geometry(widget)
        if event.x < left or event.y < top or \
                event.x > left + size or event.y > top + size:
            return False
        state['aim'] = [
            (event.x - left) / float(size),
            (event.y - top) / float(size),
        ]
        self._set_live_edit_target(_('carrom striker aim marker'))
        status.set_text(
            _('%s set the striker aim. Record the shot result.') %
            self._generated_carrom_player_name(state))
        self._refresh_generated_carrom_preview(
            status, score, log, widget, state)
        return True

    def __generated_carrom_action_clicked_cb(self, button, action, state,
                                             status, score, log, drawing):
        player = state['turn']
        player_name = self._generated_carrom_player_name(state)
        if action in ('white', 'black', 'queen'):
            coins = state['coins']
            if coins[action] <= 0:
                status.set_text(_('No %s coins remain.') % action)
            else:
                coins[action] -= 1
                points = 3 if action == 'queen' else 1
                state['scores'][player] += points
                state['log'].append(
                    _('%s pocketed %s for %d point%s.') % (
                        player_name,
                        action,
                        points,
                        '' if points == 1 else 's',
                    ))
                status.set_text(
                    _('%s scored. Switch turns when ready.') % player_name)
            self._set_live_edit_target(_('carrom pocket controls'))
        elif action == 'foul':
            state['fouls'][player] += 1
            if state['scores'][player] > 0:
                state['scores'][player] -= 1
            state['log'].append(_('%s made a foul.') % player_name)
            status.set_text(_('Foul recorded. Switch turns.'))
            self._set_live_edit_target(_('carrom foul control'))
        elif action == 'switch':
            state['turn'] = 'B' if player == 'A' else 'A'
            status.set_text(
                _('%s to shoot next.') %
                self._generated_carrom_player_name(state))
            self._set_live_edit_target(_('carrom turn control'))
        elif action == 'reset':
            state['turn'] = 'A'
            state['scores'] = {'A': 0, 'B': 0}
            state['fouls'] = {'A': 0, 'B': 0}
            state['coins'] = {'white': 9, 'black': 9, 'queen': 1}
            state['aim'] = [0.5, 0.82]
            state['log'] = []
            status.set_text(_('New carrom match ready.'))
            self._set_live_edit_target(_('carrom reset control'))
        state['log'] = state['log'][-8:]
        self._refresh_generated_carrom_preview(
            status, score, log, drawing, state)

    def __generated_counter_clicked_cb(self, button, label, state, amount):
        state['count'] += amount
        label.set_text(str(state['count']))
        self._set_live_edit_target(_('counter controls'))

    def __generated_counter_reset_clicked_cb(self, button, label, state):
        state['count'] = 0
        label.set_text('0')
        self._set_live_edit_target(_('counter reset control'))

    def __generated_carrom_draw_cb(self, widget, context, state):
        left, top, size = self._generated_square_geometry(widget)
        context.set_source_rgb(0.92, 0.80, 0.58)
        context.rectangle(left, top, size, size)
        context.fill()

        border = max(style.zoom(7), size * 0.035)
        context.set_source_rgb(0.44, 0.22, 0.10)
        context.set_line_width(border)
        context.rectangle(left + border / 2.0, top + border / 2.0,
                          size - border, size - border)
        context.stroke()

        context.set_source_rgb(0.64, 0.35, 0.16)
        context.set_line_width(max(2, size * 0.006))
        context.rectangle(left + size * 0.12, top + size * 0.12,
                          size * 0.76, size * 0.76)
        context.stroke()

        for nx, ny in ((0.08, 0.08), (0.92, 0.08),
                       (0.08, 0.92), (0.92, 0.92)):
            self._draw_generated_disc(
                context, left + nx * size, top + ny * size,
                size * 0.052, (0.05, 0.05, 0.05), (0.35, 0.18, 0.08))

        context.set_source_rgb(0.52, 0.22, 0.12)
        context.arc(left + size * 0.5, top + size * 0.5,
                    size * 0.16, 0, 2 * math.pi)
        context.stroke()

        self._draw_generated_carrom_coins(context, left, top, size, state)

        aim_x = left + state['aim'][0] * size
        aim_y = top + state['aim'][1] * size
        context.set_source_rgb(0.20, 0.35, 0.75)
        context.set_line_width(max(2, size * 0.006))
        context.move_to(aim_x, aim_y)
        context.line_to(left + size * 0.5, top + size * 0.5)
        context.stroke()
        self._draw_generated_disc(
            context, aim_x, aim_y, size * 0.04,
            (0.94, 0.94, 0.98), (0.20, 0.35, 0.75))
        return False

    def _draw_generated_carrom_coins(self, context, left, top, size, state):
        positions = (
            (0.00, -0.09), (0.08, -0.04), (0.08, 0.05),
            (0.00, 0.10), (-0.08, 0.05), (-0.08, -0.04),
            (0.15, 0.00), (-0.15, 0.00), (0.00, 0.18),
            (0.00, -0.18), (0.14, 0.12), (-0.14, 0.12),
            (0.14, -0.12), (-0.14, -0.12), (0.21, 0.08),
            (-0.21, 0.08), (0.21, -0.08), (-0.21, -0.08),
        )
        radius = size * 0.028
        index = 0
        for count, fill, stroke in (
                (state['coins']['white'],
                 (0.96, 0.94, 0.86), (0.55, 0.48, 0.38)),
                (state['coins']['black'],
                 (0.08, 0.08, 0.08), (0.35, 0.35, 0.35))):
            for unused in range(count):
                dx, dy = positions[index % len(positions)]
                self._draw_generated_disc(
                    context, left + size * (0.5 + dx),
                    top + size * (0.5 + dy), radius, fill, stroke)
                index += 1
        if state['coins']['queen']:
            self._draw_generated_disc(
                context, left + size * 0.5, top + size * 0.5,
                radius * 1.05, (0.72, 0.05, 0.08),
                (0.40, 0.02, 0.04))

    def _draw_generated_disc(self, context, x, y, radius, fill, stroke):
        context.set_source_rgb(fill[0], fill[1], fill[2])
        context.arc(x, y, radius, 0, 2 * math.pi)
        context.fill_preserve()
        context.set_source_rgb(stroke[0], stroke[1], stroke[2])
        context.set_line_width(max(1, radius * 0.16))
        context.stroke()

    def _generated_square_geometry(self, widget):
        allocation = widget.get_allocation()
        size = min(allocation.width, allocation.height) - style.zoom(18)
        if size <= 0:
            size = min(allocation.width, allocation.height)
        left = (allocation.width - size) / 2.0
        top = (allocation.height - size) / 2.0
        return left, top, size

    def _generated_carrom_player_name(self, state):
        return _('Student A') if state['turn'] == 'A' else _('Student B')

    def _refresh_generated_carrom_preview(self, status, score, log, drawing,
                                          state):
        score.set_text(
            _('Score - Student A: %(a)d  Student B: %(b)d\n'
              'Fouls - Student A: %(fa)d  Student B: %(fb)d\n'
              'Coins left - white: %(white)d  black: %(black)d  '
              'queen: %(queen)d\n'
              'Aim marker: %(x).0f%% across, %(y).0f%% down') % {
                  'a': state['scores']['A'],
                  'b': state['scores']['B'],
                  'fa': state['fouls']['A'],
                  'fb': state['fouls']['B'],
                  'white': state['coins']['white'],
                  'black': state['coins']['black'],
                  'queen': state['coins']['queen'],
                  'x': state['aim'][0] * 100,
                  'y': state['aim'][1] * 100,
              })
        moves = state['log']
        if moves:
            log.set_text('\n'.join(
                '%d. %s' % (index + 1, move)
                for index, move in enumerate(moves[-8:])
            ))
        else:
            log.set_text(
                _('1. Student A chooses an aim point\n'
                  '2. Record pocket, queen, or foul\n'
                  '3. Switch to Student B\n'
                  '4. Save the match in the Journal'))
        drawing.queue_draw()

    def _refresh_generated_chess_preview(self, status, state, buttons, log):
        board = state['board']
        selected = state['selected']
        for row in range(8):
            for col in range(8):
                button = buttons[row][col]
                button.set_label(board[row][col] or ' ')
                context = button.get_style_context()
                if selected == (row, col):
                    context.add_class('create-ai-generated-chess-selected')
                else:
                    context.remove_class('create-ai-generated-chess-selected')
                square = self._generated_chess_square_name(row, col)
                piece = board[row][col]
                tooltip = self._generated_chess_piece_name(piece)
                button.set_tooltip_text('%s %s' % (square, tooltip))

        if log is None:
            return

        moves = state['moves']
        if moves:
            first = max(0, len(moves) - 8)
            log.set_text('\n'.join(
                '%d. %s' % (index + 1, move)
                for index, move in enumerate(moves[first:], first)
            ))
        else:
            log.set_text(
                _('1. White makes a legal move\n'
                  '2. Black answers\n'
                  '3. Explain the move idea\n'
                  '4. Install and open when the preview feels ready'))

    def _generated_chess_square_name(self, row, col):
        return '%s%d' % ('abcdefgh'[col], 8 - row)

    def _generated_chess_piece_color(self, piece):
        if piece in '♙♖♘♗♕♔':
            return 'white'
        if piece in '♟♜♞♝♛♚':
            return 'black'
        return ''

    def _generated_chess_piece_name(self, piece):
        names = {
            '♔': _('White king'),
            '♕': _('White queen'),
            '♖': _('White rook'),
            '♗': _('White bishop'),
            '♘': _('White knight'),
            '♙': _('White pawn'),
            '♚': _('Black king'),
            '♛': _('Black queen'),
            '♜': _('Black rook'),
            '♝': _('Black bishop'),
            '♞': _('Black knight'),
            '♟': _('Black pawn'),
        }
        return names.get(piece, _('empty square'))

    def _generated_chess_piece_kind(self, piece):
        kinds = {
            '♔': 'king', '♚': 'king',
            '♕': 'queen', '♛': 'queen',
            '♖': 'rook', '♜': 'rook',
            '♗': 'bishop', '♝': 'bishop',
            '♘': 'knight', '♞': 'knight',
            '♙': 'pawn', '♟': 'pawn',
        }
        return kinds.get(piece, '')

    def _generated_chess_can_move(self, board, piece, start_row, start_col,
                                  row, col):
        if not piece:
            return False
        color = self._generated_chess_piece_color(piece)
        target = board[row][col]
        if target and self._generated_chess_piece_color(target) == color:
            return False

        dr = row - start_row
        dc = col - start_col
        abs_dr = abs(dr)
        abs_dc = abs(dc)
        kind = self._generated_chess_piece_kind(piece)

        if kind == 'pawn':
            direction = -1 if color == 'white' else 1
            home_row = 6 if color == 'white' else 1
            if dc == 0 and not target:
                if dr == direction:
                    return True
                if start_row == home_row and dr == 2 * direction:
                    return not board[start_row + direction][start_col]
            return abs_dc == 1 and dr == direction and bool(target)
        if kind == 'knight':
            return (abs_dr, abs_dc) in ((1, 2), (2, 1))
        if kind == 'king':
            return max(abs_dr, abs_dc) == 1
        if kind == 'bishop':
            return abs_dr == abs_dc and self._generated_chess_path_clear(
                board, start_row, start_col, row, col)
        if kind == 'rook':
            return (dr == 0 or dc == 0) and \
                self._generated_chess_path_clear(
                    board, start_row, start_col, row, col)
        if kind == 'queen':
            diagonal = abs_dr == abs_dc
            straight = dr == 0 or dc == 0
            return (diagonal or straight) and \
                self._generated_chess_path_clear(
                    board, start_row, start_col, row, col)
        return False

    def _generated_chess_path_clear(self, board, start_row, start_col,
                                    row, col):
        step_row = self._generated_chess_step(row - start_row)
        step_col = self._generated_chess_step(col - start_col)
        current_row = start_row + step_row
        current_col = start_col + step_col
        while (current_row, current_col) != (row, col):
            if board[current_row][current_col]:
                return False
            current_row += step_row
            current_col += step_col
        return True

    def _generated_chess_step(self, value):
        if value < 0:
            return -1
        if value > 0:
            return 1
        return 0

    def _set_generation_step_active(self, active_index):
        for index, step in enumerate(self._preview_generation_steps):
            context = step.get_style_context()
            if index <= active_index:
                context.add_class('create-ai-generation-step-active')
            else:
                context.remove_class('create-ai-generation-step-active')
        for index, row in enumerate(
                self._preview_generation_step_boxes):
            context = row.get_style_context()
            if index == active_index:
                context.add_class('create-ai-generation-step-row-active')
            else:
                context.remove_class(
                    'create-ai-generation-step-row-active')

    def _generation_step_index_for_stage(self, stage):
        stage_indexes = {
            'queued': 0,
            'enhancing': 0,
            'planning': 0,
            'provider': 0,
            'grounding': 1,
            'generating': 2,
            'validating': 3,
            'packaging': 4,
            'finished': 4,
        }
        return stage_indexes.get(stage, 0)

    def __option_card_clicked_cb(self, clicked_button, group_name, value):
        if group_name == 'template':
            selected = self._selected_learning_areas()
            if not self._learning_area_selection_started:
                # The preselected area is a suggestion.  The learner's first
                # different choice replaces it; later choices add/remove
                # areas, making combinations such as Science + Games direct.
                self._learning_area_selection_started = True
                if value not in selected:
                    selected = [value]
            elif value in selected:
                # Keep at least one area selected so every request retains a
                # valid primary category.
                if len(selected) > 1:
                    selected.remove(value)
            else:
                selected.append(value)
            self._selected_options['learning_areas'] = selected
            self._selected_options['template'] = selected[0]
            self._set_learning_area_card_states()
            self._update_template_hint()
            self._refresh_generated_context()

            labels = dict(
                (item_value, title)
                for item_value, title, unused_detail, unused_icon
                in self._get_learning_area_options())
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(
                    _('%d learning areas: %s') % (
                        len(selected),
                        ', '.join(labels.get(item, item)
                                  for item in selected)))
            return

        for button in self._option_buttons[group_name]:
            button.get_style_context().remove_class(
                'create-ai-option-card-active')
        clicked_button.get_style_context().add_class(
            'create-ai-option-card-active')
        self._selected_options[group_name] = value

        if group_name in ('planner', 'policy'):
            self._update_planner_hint()
        elif group_name == 'license':
            self._update_license_hint()
        self._refresh_generated_context()

        status = {
            'make': _('Make'),
            'play': _('Play'),
            'share': _('Share'),
            'logic_math': _('Logic & math'),
            'science': _('Science'),
            'language': _('Language'),
            'tools_utils': _('Tools/utilities'),
            'games': _('Games'),
            'creation': _('Creation'),
            'default': _('Default'),
            'rag': _('RAG'),
            'validate': _('Validate'),
            'standard': _('Standard'),
            'local': _('Local'),
            'strict': _('Strict'),
            'on': _('On'),
            'off': _('Off'),
        }
        if self._prompt_status_label is not None:
            if group_name == 'license':
                self._prompt_status_label.set_text(
                    self._get_selected_license()['label'])
            else:
                self._prompt_status_label.set_text(status.get(value, value))

    def __code_size_combo_changed_cb(self, combo):
        self._selected_options['code_size'] = combo.get_active_id() or 'standard'

    def __provider_combo_changed_cb(self, combo):
        provider_name = combo.get_active_id() or 'default'
        if provider_name == self._selected_options['provider']:
            return

        self._selected_options['provider'] = provider_name
        self._provider_key_entry.set_text('')
        self._provider_model_entry.set_text('')
        self._provider_endpoint_entry.set_text('')
        if self._provider_chip_value_label is not None:
            self._provider_chip_value_label.set_text(
                self._get_provider_label(provider_name))
        self._update_provider_controls()
        self._update_planner_hint()

    def __provider_apply_clicked_cb(self, button):
        provider = self._configure_selected_provider(persist=True)
        if provider is not True and provider:
            self._start_provider_test(provider)

    def __provider_paste_clicked_cb(self, button):
        self._paste_provider_key_from_clipboard()

    def __provider_key_entry_key_press_event_cb(self, entry, event):
        modifiers = Gtk.accelerator_get_default_mod_mask()
        state = event.state & modifiers
        ctrl = state & Gdk.ModifierType.CONTROL_MASK
        shift = state & Gdk.ModifierType.SHIFT_MASK
        if ctrl and event.keyval in (Gdk.KEY_v, Gdk.KEY_V):
            if not entry.get_sensitive():
                if self._provider_status_label is not None:
                    self._provider_status_label.set_text(
                        _('Choose a cloud provider before pasting a key.'))
                return True
            if self._provider_status_label is not None:
                self._provider_status_label.set_text(_('Pasting API key...'))
            GObject.idle_add(self.__provider_key_entry_paste_finished_cb)
            return False
        if shift and event.keyval == Gdk.KEY_Insert:
            if self._provider_status_label is not None:
                self._provider_status_label.set_text(_('Pasting API key...'))
            GObject.idle_add(self.__provider_key_entry_paste_finished_cb)
            return False
        if event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self.__provider_apply_clicked_cb(None)
            return True
        return False

    def __provider_remove_clicked_cb(self, button):
        provider_name = self._selected_options['provider']
        if provider_name in ('default', 'local-template', 'ollama'):
            return

        from service.service import get_service

        try:
            get_service().remove_provider_api_key(provider_name)
        except Exception as error:
            logging.exception('Could not remove saved provider key')
            self._provider_status_label.set_text(str(error))
            return
        self._provider_key_entry.set_text('')
        self._update_provider_controls()
        self._provider_status_label.set_text(
            _('%s API key removed.') %
            self._get_provider_label(provider_name))

    def _select_studio_tab(self, tab_name):
        if self._studio_mode_stack is not None:
            self._studio_mode_stack.set_visible_child_name(tab_name)

        if self._studio_preview_tab is not None:
            self._studio_preview_tab.get_style_context().remove_class(
                'create-ai-studio-tab-active')
        if self._studio_review_tab is not None:
            self._studio_review_tab.get_style_context().remove_class(
                'create-ai-studio-tab-active')
        if self._studio_versions_tab is not None:
            self._studio_versions_tab.get_style_context().remove_class(
                'create-ai-studio-tab-active')

        if tab_name == 'review' and self._studio_review_tab is not None:
            self._studio_review_tab.get_style_context().add_class(
                'create-ai-studio-tab-active')
        elif tab_name == 'versions' and self._studio_versions_tab is not None:
            self._studio_versions_tab.get_style_context().add_class(
                'create-ai-studio-tab-active')
        elif self._studio_preview_tab is not None:
            self._studio_preview_tab.get_style_context().add_class(
                'create-ai-studio-tab-active')

    def __studio_tab_clicked_cb(self, button, tab_name):
        self._select_studio_tab(tab_name)

    def __review_file_clicked_cb(self, button, file_key):
        self._set_review_file(file_key)

    def __version_switch_clicked_cb(self, button, mode):
        self._set_versions_mode(mode)

    def __version_card_button_release_cb(self, card, event, version_key):
        if event.button != 1:
            return False

        self._selected_version = version_key
        self._set_versions_mode('source')
        return False

    def __prompt_buffer_changed_cb(self, text_buffer):
        if not self._enhance_running:
            self._prompt_already_enhanced = False
            self._set_enhance_chip_state(
                _('Auto'),
                _('Short prompts are enhanced automatically; click to '
                  'preview the enhanced brief now'))
        if self._prompt_char_label is None:
            return

        start, end = text_buffer.get_bounds()
        count = len(text_buffer.get_text(start, end, True))
        if count > 0:
            self._prompt_char_label.set_text(_('%d chars') % count)
        else:
            self._prompt_char_label.set_text('')

    def __prompt_button_press_event_cb(self, text_view, event):
        self._clear_prompt_placeholder()
        text_view.grab_focus()
        return False

    def __prompt_key_press_event_cb(self, text_view, event):
        self._clear_prompt_placeholder()
        modifiers = Gtk.accelerator_get_default_mod_mask()
        state = event.state & modifiers
        ctrl = state & Gdk.ModifierType.CONTROL_MASK
        shift = state & Gdk.ModifierType.SHIFT_MASK
        if ctrl and event.keyval in (Gdk.KEY_v, Gdk.KEY_V):
            return self._paste_prompt_from_clipboard()
        if shift and event.keyval == Gdk.KEY_Insert:
            return self._paste_prompt_from_clipboard()
        if event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            # The composer follows chat-style keyboard behavior: Enter starts
            # the complete enhance -> clarify -> generate flow, while
            # Shift+Enter remains available for a deliberate newline.
            if shift:
                return False
            self.__send_button_clicked_cb(text_view)
            return True
        return False

    def _paste_prompt_from_clipboard(self):
        if self._prompt_text is None:
            return False

        if self._paste_reference_image_from_clipboard():
            return True

        self._clear_prompt_placeholder()
        self._prompt_text.grab_focus()
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).request_text(
            self.__prompt_clipboard_text_received_cb)
        return True

    def __prompt_clipboard_text_received_cb(self, clipboard, text):
        if not text:
            text = self._read_external_prompt_clipboard_text()
        if not text:
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Clipboard empty'))
            return

        text_buffer = self._prompt_text.get_buffer()
        insert_iter = text_buffer.get_iter_at_mark(text_buffer.get_insert())
        text_buffer.insert(insert_iter, text)
        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text(_('Ready'))

    def __prompt_example_clicked_cb(self, button):
        self._set_prompt_text(
            _('Treasure-map quest where teams solve clues and explain each '
              'step.'))
        self._prompt_text.grab_focus()
        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text(_('Ready'))

    def __send_button_clicked_cb(self, button):
        prompt = self._get_prompt_text()
        if not prompt:
            self._clear_prompt_placeholder()
            self._prompt_text.grab_focus()
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Need prompt'))
            return

        if self._reference_loading_running:
            self._set_reference_status(
                _('Wait for the reference image to finish preparing.'))
            return

        if self._reference_image is not None:
            self._begin_reference_image_refinement(prompt, 'create')
            return

        self._begin_guided_generation(prompt)

    def _submit_generation_from_prompt(self, prompt, chat_prompt=None,
                                       display_prompt=None,
                                       already_enhanced=False):
        from core.spec import ActivitySpec
        from core.spec import name_from_prompt

        license_info = self._get_selected_license()

        age_band_map = {
            'primary': 'ages 6-9',
            'middle': 'ages 10-13',
            'senior': 'ages 14+',
            'all': 'all',
        }
        age_band = age_band_map.get(
            self._selected_options.get('age_band', 'all'), 'all')

        collab_prefix = {
            'pair': _('Two learners collaborate together. '),
            'class': _('Whole class activity with teacher facilitation. '),
        }.get(self._selected_options.get('collab', 'solo'), '')

        learning_areas = self._selected_learning_areas()
        spec = ActivitySpec(
            # Name from the learner's actual idea, not the answers-enriched
            # prompt (which would read like "Confirmed requirements ...").
            name=name_from_prompt(chat_prompt or prompt),
            prompt=collab_prefix + prompt,
            category=learning_areas[0],
            categories=tuple(learning_areas),
            license_id=license_info['spdx'],
            code_size=self._selected_options.get('code_size', 'standard'),
            age_band=age_band,
        )
        self._submit_generation_spec(
            spec,
            chat_prompt=chat_prompt or prompt,
            display_prompt=display_prompt or prompt,
            is_refinement=False,
            already_enhanced=already_enhanced,
        )

    def _submit_refinement_from_prompt(self, refinement, source='chat',
                                       display_refinement=None):
        if self._generation_result is None:
            self._submit_generation_from_prompt(
                refinement,
                chat_prompt=display_refinement or refinement,
                display_prompt=display_refinement or refinement,
            )
            return

        target = self._live_edit_target or _('activity canvas')
        backend_refinement = refinement
        display_refinement = display_refinement or refinement
        if source == 'preview':
            shown_refinement = display_refinement
            target_note = self._preview_target_note()
            backend_refinement = (
                '%(note)s Keep the rest of the activity working '
                'unchanged.\n'
                'Target: %(target)s\n'
                'Change: %(change)s'
            ) % {
                'note': target_note,
                'target': target,
                'change': refinement,
            }
            display_refinement = _('%(target)s: %(change)s') % {
                'target': target,
                'change': shown_refinement,
            }
        if source == 'preview':
            self._set_live_edit_status(_('Refining preview...'))
        spec = self._build_refinement_spec(backend_refinement)
        self._submit_generation_spec(
            spec,
            chat_prompt=display_refinement,
            display_prompt=_('Refine: %s') % display_refinement,
            is_refinement=True,
        )

    def _build_refinement_spec(self, refinement):
        from core.spec import ActivitySpec

        result = self._generation_result
        base_spec = result.spec.normalized()
        plan = result.plan if isinstance(result.plan, dict) else {}
        # The refinement pipeline already supplies the complete current
        # activity.py and its plan.  Embedding both of them inside spec.prompt
        # duplicated thousands of tokens and, more importantly, made the old
        # activity look like part of the teacher's *new* request.  Keep this
        # field authoritative and focused on exactly what the teacher typed.
        prompt = (refinement or '').strip()
        template = plan.get('template', base_spec.template)
        return ActivitySpec(
            name=base_spec.name,
            prompt=prompt,
            category=base_spec.category,
            categories=base_spec.learning_categories(),
            license_id=base_spec.license_id,
            template=template,
            age_band=base_spec.age_band,
            learner_goal=base_spec.learner_goal or
            plan.get('learner_goal', ''),
            code_size=self._selected_options.get('code_size', 'standard'),
        )

    def _compact_source_for_refinement(self, source):
        if len(source) <= 6500:
            return source
        head = source[:4200].rstrip()
        tail = source[-2200:].lstrip()
        return '%s\n\n# ... current source shortened ...\n\n%s' % (
            head,
            tail,
        )

    def _limit_refinement_prompt(self, prompt):
        from core.spec import MAX_PROMPT_LENGTH

        if len(prompt) <= MAX_PROMPT_LENGTH:
            return prompt
        marker = '\n\n[Previous context shortened]\n\n'
        available = MAX_PROMPT_LENGTH - len(marker)
        head_size = available // 2
        tail_size = available - head_size
        keep_head = prompt[:head_size].rstrip()
        keep_tail = prompt[-tail_size:].lstrip()
        limited = '%s%s%s' % (keep_head, marker, keep_tail)
        return limited[:MAX_PROMPT_LENGTH]

    def _submit_generation_spec(self, spec, chat_prompt=None,
                                display_prompt=None,
                                is_refinement=False,
                                already_enhanced=False):
        # The image is memory-only, but it must remain authoritative for a
        # rebuild.  Do not make delivery depend solely on the short-lived
        # analysis marker: guided questions and rebuild transitions can clear
        # that marker while the attachment is still visibly present.
        reference_for_message = self._reference_image
        reference_sha = (
            reference_for_message.sha256
            if reference_for_message is not None
            else self._reference_pending_sha)
        if self._has_active_generation_job():
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Already generating'))
            self._set_activity_tools_change_status(
                _('Wait for the current generation to finish.'))
            self._append_chat_message(
                _('Please wait for the current activity generation to finish.'))
            return
        self._reference_pending_sha = ''

        from service.service import get_service

        license_info = self._get_selected_license()
        planner = self._selected_options['planner']
        policy = self._selected_options['policy']
        service = get_service()
        provider_name = self._resolve_generation_provider_name(service)
        selected_provider = self._selected_options['provider']
        if provider_name == selected_provider and \
                provider_name not in ('default', 'local-template'):
            if not self._configure_selected_provider(persist=True):
                return

        use_rag = (planner != 'direct'
                   and policy not in ('local', 'strict'))
        # Validation is always enabled.  It is part of the generation safety
        # contract rather than a user-selectable prompt option.
        validate_code = True

        self._detach_generation_job()
        # Keep the accepted parent revision while a refinement is running.
        # If repair is interrupted or fails, the next message must continue
        # from that same source instead of falling into a fresh generation.
        if not is_refinement:
            self._generation_result = None
        if not is_refinement:
            self._aod_session_id = ''
            self._aod_active_revision_id = ''
            self._aod_original_prompt = spec.prompt
        if display_prompt is None:
            display_prompt = spec.prompt
        self._set_prompt_text(display_prompt)
        self._set_studio_prompt(display_prompt)
        self._update_preview_license_summary()
        self._append_chat_message(chat_prompt or display_prompt,
                                  from_user=True,
                                  reference=reference_for_message)
        if is_refinement:
            self._append_chat_status(_('Refining selected activity'))
        else:
            self._append_chat_status(_('Generating activity'))
        self._append_chat_status(
            _('Planner: %s · %s') %
            (self._get_provider_label(provider_name),
             license_info['label']))
        self._append_chat_message(
            self._random_opener(spec, is_refinement),
            from_user=False, scroll=False)
        self._start_generation_steps()
        self._review_generation_context = {
            'provider': self._get_provider_label(provider_name),
            'stage': 'queued',
            'progress': 0.0,
            'message': _('Queued generation request'),
            'prompt': chat_prompt or display_prompt,
            'is_refinement': is_refinement,
            'draft_activity_source': '',
            'repair_history': [],
            'repair_diagnostics': {},
        }
        self._review_draft_was_shown = False
        self._repair_events_shown = 0
        self._set_review_file(self._current_review_file)
        self._use_studio_layout()
        self._select_studio_tab('preview')
        self._stack.set_visible_child_name('studio')
        if self._preview_empty_title is not None:
            if is_refinement:
                self._preview_empty_title.set_text(_('Refining activity'))
            else:
                self._preview_empty_title.set_text(_('Generating activity'))
        if is_refinement:
            self._start_generation_animation(
                _('Applying the refinement and preparing files...'))
        else:
            self._start_generation_animation(
                _('Planning the activity and preparing files...'))

        if self._provider_status_label is not None:
            self._provider_status_label.set_text(
                _('Generating with %s...') %
                self._get_provider_label(provider_name))
        if self._prompt_status_label is not None:
            if is_refinement:
                self._prompt_status_label.set_text(_('Refining'))
            else:
                self._prompt_status_label.set_text(_('Generating'))

        self._enhanced_prompt_announced = False
        try:
            job = service.submit_activity(
                spec,
                provider_name=provider_name,
                use_rag=use_rag,
                validate_code=validate_code,
                session_id=self._aod_session_id if is_refinement else '',
                parent_revision_id=(
                    self._aod_active_revision_id if is_refinement else ''),
                user_prompt=chat_prompt or display_prompt,
                enhance=(
                    self._selected_options.get('enhance', 'on') == 'on' and
                    not already_enhanced
                ),
                reference_image_data=(
                    reference_for_message.data
                    if reference_for_message is not None else None),
                reference_image_mime_type=(
                    reference_for_message.mime_type
                    if reference_for_message is not None else ''),
            )
        except Exception as error:
            logging.exception('Could not submit Activity on Demand job')
            self._generation_failed_cb(str(error))
            return

        self._generation_job_id = job.job_id
        self._set_activity_tools_open(False)
        self._refresh_activity_tools()
        if reference_sha and self._reference_image is not None and \
                self._reference_image.sha256 == reference_sha:
            self._reference_inflight_sha = reference_sha
            self._reference_inflight_job_id = job.job_id
        self._aod_session_id = job.session_id
        self._set_chat_entry_sensitive(False)
        service.watch(job.job_id, self._generation_job_callback)
        self._generation_job_updated_from_worker(job)

    def _set_chat_entry_sensitive(self, sensitive):
        if self._chat_entry is not None:
            self._chat_entry.set_sensitive(sensitive)
            if sensitive:
                self._chat_entry.set_placeholder_text(
                    _('Ask for a refinement...'))
                if self._stack.get_visible_child_name() == 'studio':
                    self._chat_entry.grab_focus()
        if sensitive:
            self._refresh_refinement_suggestions()
        elif self._chat_suggestions is not None:
            self._chat_suggestions.hide()

    def _refresh_refinement_suggestions(self):
        """Offer quick, editable follow-up prompts for the accepted result."""
        suggestions = self._chat_suggestions
        flow = self._chat_suggestions_flow
        result = self._generation_result
        if suggestions is None or flow is None:
            return
        if result is None or self._has_active_generation_job():
            suggestions.hide()
            return

        result_plan = getattr(result, 'plan', {})
        plan = result_plan if isinstance(result_plan, dict) else {}
        files = getattr(result, 'files', {})
        source = (files.get('activity.py', '')
                  if isinstance(files, dict) else '')
        presets = _activity_tools_presets(plan, source)[:4]
        labels = [label for label, unused_prompt in presets]
        current_labels = [button.get_label()
                          for button in self._chat_suggestion_buttons]
        if labels != current_labels:
            self._clear_box(flow)
            self._chat_suggestion_buttons = []
            for label, prompt in presets:
                button = Gtk.Button.new_with_label(label)
                button.set_relief(Gtk.ReliefStyle.NONE)
                button.get_style_context().add_class(
                    'create-ai-refinement-suggestion')
                button.set_tooltip_text(prompt)
                button.get_accessible().set_description(prompt)
                button.connect(
                    'clicked', self.__refinement_suggestion_clicked_cb,
                    prompt)
                flow.add(button)
                button.show()
                self._chat_suggestion_buttons.append(button)
        suggestions.show()

    def __refinement_suggestion_clicked_cb(self, button, prompt):
        """Put a suggested refinement in the composer so it stays editable."""
        if self._chat_entry is None or self._generation_result is None:
            return
        self._chat_entry.set_text(prompt)
        self._chat_entry.set_position(-1)
        self._chat_entry.grab_focus()

    def _has_active_generation_job(self):
        if self._generation_job_id is None:
            return False

        from service.service import get_service

        job = get_service().get_job(self._generation_job_id)
        return job is not None and not job.is_terminal()

    def _generation_job_updated_from_worker(self, job):
        GObject.idle_add(self._generation_job_updated_cb, job.job_id)

    def _generation_job_updated_cb(self, job_id):
        if job_id != self._generation_job_id:
            return False

        from service.jobs import STATUS_CANCELLED
        from service.jobs import STATUS_FAILED
        from service.jobs import STATUS_FINISHED
        from service.service import get_service

        job = get_service().get_job(job_id)
        if job is None:
            return False

        if job.status == STATUS_FINISHED:
            if job.result is not None:
                self._aod_session_id = job.session_id
                self._aod_active_revision_id = job.result_summary.get(
                    'revision_id', '')
                self._generation_finished_cb(job.result, job_id=job.job_id)
            return False

        if job.status == STATUS_FAILED:
            self._generation_failed_cb(job.error or job.message, job=job)
            return False

        if job.status == STATUS_CANCELLED:
            self._generation_failed_cb(_('Generation cancelled'))
            return False

        self._generation_progress_cb(
            job.stage,
            job.progress,
            job.message,
            job,
        )
        return False

    def _generation_progress_cb(self, stage, fraction, message, job=None):
        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text(message)
        enhanced = getattr(job, 'enhanced_prompt', '') if job else ''
        if enhanced and not self._enhanced_prompt_announced:
            self._enhanced_prompt_announced = True
            self._append_chat_status(_('✨ Got your idea'))
        self._announce_repair_events(job)
        self._update_generation_steps(getattr(job, 'status', '') if job
                                      else '')
        self._update_live_review_generation(stage, fraction, message, job)
        self._update_provider_call_status(stage, fraction, message)
        self._update_generation_animation(stage, fraction, message)
        if self._preview_empty_title is not None:
            if self._preview_empty_title.get_text() != _('Building your activity'):
                self._preview_empty_title.set_text(_('Building your activity'))
        # The note stays a calm static subtitle; the live step + percent
        # is shown once, on the animated status line (no duplicate).
        return False

    def _announce_repair_events(self, job):
        """Surface the debugging loop in the chat as new events arrive.

        The service appends each repair attempt to job.repair_history; show one
        concise human line per new event so the learner sees the code being
        fixed instead of a silent pause.
        """
        if job is None:
            return
        history = getattr(job, 'repair_history', ()) or ()
        while self._repair_events_shown < len(history):
            event = history[self._repair_events_shown]
            self._repair_events_shown += 1
            line = self._repair_event_chat_line(event)
            if line:
                self._append_chat_status(line)

    @staticmethod
    def _verification_badge_line(plan):
        """A trust badge describing whether the code was actually run."""
        if plan.get('code_source') != 'provider':
            return ''
        status = str(plan.get('verification_status') or '')
        if status == 'passed':
            return _('✅ Run-tested: the activity started and completed a '
                     'Journal save and restore.')
        if status == 'runtime_unverified':
            return _('⚠ Not run-tested here (no display available); static '
                     'checks passed but execution is unverified.')
        if status in ('runtime_check', 'static_validation'):
            return _('⚠ This activity did not pass runtime testing; review '
                     'the code before classroom use.')
        return ''

    @staticmethod
    def _repair_event_chat_line(event):
        if not isinstance(event, dict):
            return ''
        outcome = event.get('outcome', '')
        attempt = event.get('attempt', 0) or 0
        if outcome in ('passed', 'critic_patch_passed',
                       'refinement_patch_passed'):
            return _('🔧 Fixed a problem in the code — it now passes every '
                     'check.')
        if outcome in ('initial_candidate_rejected',
                       'refinement_patch_rejected'):
            return _('⚠ The generated code had a problem — repairing it in '
                     'place...')
        if outcome == 'intermediate_committed':
            return _('🔧 Repair attempt %d made progress; checking again...') \
                % attempt
        if attempt > 0:
            return _('🔧 Repair attempt %d did not hold; trying a different '
                     'fix...') % attempt
        return ''

    def _update_live_review_generation(self, stage, fraction, message,
                                       job=None):
        if not self._review_generation_context:
            return
        self._review_generation_context['stage'] = stage
        self._review_generation_context['progress'] = max(
            0.0,
            min(1.0, float(fraction)),
        )
        self._review_generation_context['message'] = message
        draft_source = getattr(job, 'draft_activity_source', '') if job else ''
        if draft_source:
            self._review_generation_context['draft_activity_source'] = \
                draft_source
            if not self._review_draft_was_shown:
                self._review_draft_was_shown = True
        if job is not None:
            self._review_generation_context['repair_history'] = list(
                getattr(job, 'repair_history', ()) or ())
            self._review_generation_context['repair_diagnostics'] = dict(
                getattr(job, 'repair_diagnostics', {}) or {})
        self._set_review_file(self._current_review_file)

    def _update_provider_call_status(self, stage, fraction, message):
        if self._provider_status_label is None:
            return

        provider = self._get_provider_label(
            self._selected_options.get('provider', 'default'))
        percent = int(fraction * 100)
        if stage == 'enhancing':
            self._provider_status_label.set_text(
                _('%(provider)s is clarifying the idea before planning '
                  '- %(percent)d%%') % {
                    'provider': provider,
                    'percent': percent,
                }
            )
        elif stage == 'grounding':
            self._provider_status_label.set_text(
                _('RAG selected Sugar examples for %(provider)s context - '
                  '%(percent)d%%. No training or ingestion is happening.') % {
                    'provider': provider,
                    'percent': percent,
                }
            )
        elif stage == 'provider':
            self._provider_status_label.set_text(
                _('API call active: %(provider)s is planning from RAG context '
                  '- '
                  '%(percent)d%%. %(message)s') % {
                    'provider': provider,
                    'percent': percent,
                    'message': message,
                }
            )
        elif stage == 'generating':
            self._provider_status_label.set_text(
                _('API/code step active: %(provider)s is preparing the '
                  'activity - %(percent)d%%. %(message)s') % {
                    'provider': provider,
                    'percent': percent,
                    'message': message,
                }
            )
        elif stage == 'validating':
            self._provider_status_label.set_text(
                _('Model response received. Sugar is assembling the activity '
                  '- %(percent)d%%') % {'percent': percent}
            )
        elif stage == 'packaging':
            self._provider_status_label.set_text(
                _('Activity generated. Sugar is packaging the XO - '
                  '%(percent)d%%') % {'percent': percent}
            )

    def _generation_finished_cb(self, result, job_id=None):
        self._apply_generation_result(
            result, announce=True, completed_job_id=job_id)
        return False

    def _apply_generation_result(self, result, announce=True,
                                 completed_job_id=None):
        """Show a finished (or reopened) result in the studio.

        announce=False reuses the same wiring for reopening an existing
        project without pretending it was just generated in chat.
        """
        self._detach_generation_job()
        self._finish_generation_steps()
        previous_result = self._generation_result
        self._generation_result = result
        self._review_generation_context = {}
        self._review_draft_was_shown = False
        self._complete_generation_animation(result)
        plan = result.plan if isinstance(result.plan, dict) else {}
        provider_status = self._generation_provider_status_text(result, plan)
        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text(_('Ready'))
        if self._provider_status_label is not None:
            self._provider_status_label.set_text(provider_status)
        if self._preview_empty_title is not None:
            self._preview_empty_title.set_text(result.spec.name)
        if self._preview_empty_note is not None:
            provider = result.provider
            if result.model:
                provider = '%s / %s' % (provider, result.model)
            self._preview_empty_note.set_text(
                _('Reference family: %(template)s\nPlanner: %(provider)s\n'
                  '%(provider_status)s\n'
                  'Project: %(project)s\n'
                  'XO will be packaged when you export or install.') % {
                    'template': plan.get('template', ''),
                    'provider': provider,
                    'provider_status': provider_status,
                    'project': os.path.basename(result.project_path),
                }
            )
        self._set_review_file(self._current_review_file)
        if self._aod_active_revision_id:
            self._selected_version = self._aod_active_revision_id
        self._refresh_version_history()
        if announce:
            self._append_chat_status(provider_status)
            badge = self._verification_badge_line(plan)
            if badge:
                self._append_chat_status(badge)
            chat_msgs = self._build_generation_chat_messages(result, plan)
            for i, msg in enumerate(chat_msgs):
                self._append_chat_message(
                    msg, from_user=False,
                    scroll=(i == len(chat_msgs) - 1))
        self._set_chat_entry_sensitive(True)
        previous_source = ''
        if announce and previous_result is not None:
            prev_files = getattr(previous_result, 'files', None)
            if isinstance(prev_files, dict):
                previous_source = prev_files.get('activity.py', '') or ''
        self._update_sidebar_learning(result, plan, previous_source)
        if announce and previous_result is not None:
            self._set_activity_tools_change_status(
                _('Change applied. The accepted version is ready to play.'))
            if self._activity_tools_change_entry is not None:
                self._activity_tools_change_entry.set_text('')
        if announce:
            self._clear_reference_for_completed_job(completed_job_id)
        return False

    def _clear_reference_for_completed_job(self, completed_job_id):
        if not completed_job_id or \
                completed_job_id != self._reference_inflight_job_id or \
                self._reference_image is None or \
                self._reference_image.sha256 != self._reference_inflight_sha:
            return False
        # Keep normalized pixels in memory so Rebuild and follow-up visual
        # refinements can still compare against the same reference. They are
        # never serialized by AODJob/session storage and are removed by the
        # explicit X action, reset_view(), or closing the Studio.
        self._reference_inflight_sha = ''
        self._reference_inflight_job_id = ''
        self._reference_pending_sha = self._reference_image.sha256
        self._set_reference_status(
            _('Reference kept for rebuild. Remove it when finished.'))
        self._update_reference_image_ui()
        return True

    # Sparky speaks with a little variety so it never feels canned.
    _OPENERS = (
        'Ooh, {name} — I love it! Give me a moment. 🛠️',
        'Nice one! Let me put {name} together for you. ✨',
        'Great pick! Building {name} right now… 🧩',
        'Love this idea — firing up the workshop! 🔧',
        "Fun choice! I'm on {name} — give me a sec. 🚀",
        'Alright, let\'s make {name}! One moment. ✨',
        'Oh, this\'ll be fun. Building {name}… 🛠️',
        'Say no more — {name} coming right up! 🎨',
    )
    _REFINE_OPENERS = (
        "Got it — I'll tweak that now. ✏️",
        'Sure thing! Adjusting it… ✏️',
        'On it — making that change. 🔧',
        'Good call! Updating it now… ✨',
        'You got it — reworking that bit. ✏️',
        'Nice idea — folding that in. 🛠️',
    )
    _DONE_MESSAGES = (
        '🎉 All done! {name} is ready — open the preview and give it a try. '
        'What would you like to change?',
        '✨ Ta-da! {name} is built. Take it for a spin in the preview, then '
        'tell me what to tweak.',
        '🎉 {name} is ready to play! Try it in the preview — I can change '
        'anything you like.',
        'Boom — {name} is done! Have a look in the preview and let me know '
        'what to adjust.',
        'There we go — {name} is ready! Open the preview, and just say the '
        'word to refine it.',
        '🎉 Built it! {name} is live in the preview. Tell me what you\'d '
        'like different.',
    )

    def _random_opener(self, spec, is_refinement):
        if is_refinement:
            return random.choice(self._REFINE_OPENERS)
        name = (getattr(spec, 'name', '') or _('your activity')).strip()
        return random.choice(self._OPENERS).format(name=name)

    def _build_generation_chat_messages(self, result, plan):
        """One warm, varied, student-friendly recap — the step list already
        showed the work, so there's no need to dump the whole plan again."""
        spec = result.spec
        name = (spec.name or _('your activity')).strip()
        messages = [random.choice(self._DONE_MESSAGES).format(name=name)]
        notice = self._template_fallback_notice(result, plan)
        if notice:
            messages.append(notice)
        return messages

    @staticmethod
    def _template_fallback_notice(result, plan):
        """Explain when the local template builder, not an AI, made this."""
        if getattr(result, 'provider', '') != 'local':
            return ''
        if plan.get('provider_fallback_reason'):
            return _(
                'Heads up: the AI model did not answer, so I built a basic '
                'template instead of your idea. Press Back, check your '
                'model and API key, then send your idea again.')
        return _(
            'Heads up: no AI model is set up, so I built a basic template '
            'that only borrows its name from your idea. Press Back, choose '
            'a model and add your API key, then send your idea again.')

    @staticmethod
    def _error_needs_model(error_text):
        """True when the failure is only because no AI model is set up."""
        text = str(error_text or '').lower()
        return 'configured model' in text

    def _generation_provider_status_text(self, result, plan):
        fallback_reason = plan.get('provider_fallback_reason', '')
        if fallback_reason:
            return _('Provider did not answer: %s') % (
                self._short_provider_status(fallback_reason))

        if result.provider == 'local':
            return _('Provider: local activity builder')

        provider = self._get_provider_label(result.provider)
        if result.model:
            provider = '%s / %s' % (provider, result.model)

        if plan.get('code_source') == 'provider':
            return _('Provider plan and code received: %s') % provider

        code_fallback_reason = plan.get('codegen_fallback_reason', '')
        if code_fallback_reason:
            return _(
                'Provider planned activity; code generation failed: %s'
            ) % self._short_provider_status(code_fallback_reason)

        return _('Provider response received: %s') % provider

    def _short_provider_status(self, text):
        text = ' '.join(str(text).split())
        if len(text) <= 140:
            return text
        return text[:137].rstrip() + '...'

    def _generation_failed_cb(self, error_text, job=None):
        failed_job_id = getattr(job, 'job_id', '') if job is not None \
            else self._generation_job_id
        self._detach_generation_job()
        if failed_job_id and failed_job_id == \
                self._reference_inflight_job_id:
            self._reference_inflight_job_id = ''
            self._reference_inflight_sha = ''
        self._fail_generation_steps()
        display_error = _clean_generation_error_text(error_text)
        draft_source = ''
        if job is not None:
            draft_source = getattr(job, 'draft_activity_source', '') or ''
        if self._review_generation_context:
            self._review_generation_context['stage'] = 'failed'
            self._review_generation_context['progress'] = 1.0
            self._review_generation_context['message'] = display_error
            if draft_source:
                self._review_generation_context['draft_activity_source'] = \
                    draft_source
            if job is not None:
                self._review_generation_context['repair_history'] = list(
                    getattr(job, 'repair_history', ()) or ())
                self._review_generation_context['repair_diagnostics'] = dict(
                    getattr(job, 'repair_diagnostics', {}) or {})
        self._stop_generation_animation()
        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text(_('Generation failed'))
        if self._provider_status_label is not None:
            self._provider_status_label.set_text(
                _('API/generation failed: %s') %
                self._short_provider_status(display_error))
        if self._generation_result is not None:
            tools_error = _(
                'The change was not applied. Your previous working activity '
                'is still safe. %(error)s') % {
                    'error': self._short_provider_status(display_error)}
        else:
            tools_error = _('Generation failed: %s') % \
                self._short_provider_status(display_error)
        self._set_activity_tools_change_status(tools_error)
        self._refresh_activity_tools()
        if draft_source and job is not None:
            self._render_generation_failed_preview(job.job_id, display_error)
        else:
            if self._preview_empty_title is not None:
                self._preview_empty_title.set_text(
                    _('Could not generate activity'))
            if self._preview_empty_note is not None:
                self._preview_empty_note.set_text(
                    _format_user_friendly_error(display_error))
        self._append_chat_status(
            _('Generation failed: %s') % display_error)
        self._set_chat_entry_sensitive(True)
        self._set_review_file(self._current_review_file)
        return False

    def _render_generation_failed_preview(self, job_id, error_text):
        """Show a clear failure panel with a Continue-repairing action.

        Red framing marks a hard failure (unlike the amber preview-render
        warning), and the saved draft can be repaired again without
        re-generating the file.
        """
        no_model = self._error_needs_model(error_text)
        self._clear_activity_preview()
        box = Gtk.VBox(spacing=style.zoom(12))
        box.set_halign(Gtk.Align.CENTER)
        box.set_valign(Gtk.Align.CENTER)
        box.set_border_width(style.zoom(30))
        box.get_style_context().add_class('create-ai-error-generation')

        icon = Gtk.Label()
        icon.set_markup('<span size="xx-large">⛔</span>')
        box.pack_start(icon, False, False, 0)

        title = Gtk.Label(_('Could not finish this activity'))
        title.get_style_context().add_class('create-ai-generated-title')
        box.pack_start(title, False, False, 0)

        if no_model:
            note_text = _(
                'No AI model is set up. Press Back, choose a model and '
                'add your API key, then try again.')
        else:
            note_text = _(
                'The model wrote a draft but it did not pass every check. '
                'Keep repairing the same draft, or open the Review tab to '
                'read the code.')
        note = Gtk.Label(note_text)
        note.get_style_context().add_class('create-ai-meta-note')
        note.set_line_wrap(True)
        note.set_max_width_chars(60)
        note.set_justify(Gtk.Justification.CENTER)
        box.pack_start(note, False, False, 0)

        friendly_err = _format_user_friendly_error(error_text)
        detail = Gtk.Label(friendly_err)
        detail.get_style_context().add_class('create-ai-generation-stage')
        detail.set_line_wrap(True)
        detail.set_max_width_chars(70)
        detail.set_justify(Gtk.Justification.CENTER)
        box.pack_start(detail, False, False, 0)

        actions = Gtk.HBox(spacing=style.zoom(8))
        actions.set_halign(Gtk.Align.CENTER)
        if not no_model:
            resume = Gtk.Button.new_with_label(_('Continue repairing'))
            resume.get_style_context().add_class('create-ai-studio-primary')
            resume.connect('clicked', lambda *_a: self._resume_repair(job_id))
            actions.pack_start(resume, False, False, 0)
        review = Gtk.Button.new_with_label(_('View draft code'))
        review.get_style_context().add_class('create-ai-studio-secondary')
        review.connect(
            'clicked', lambda *_a: self._select_studio_tab('review'))
        actions.pack_start(review, False, False, 0)
        box.pack_start(actions, False, False, 0)

        self._preview_content_box.pack_start(box, True, True, 0)
        box.show_all()

    def _resume_repair(self, failed_job_id):
        """Continue the repair loop from a preserved failed draft."""
        from service.service import get_service

        service = get_service()
        self._detach_generation_job()
        self._repair_events_shown = 0
        self._enhanced_prompt_announced = True
        self._review_generation_context = {
            'is_refinement': False,
            'provider': self._get_provider_label(
                self._selected_options.get('provider', 'default')),
            'prompt': _('Continue repairing the previous draft'),
            'stage': 'generating',
            'progress': 0.3,
            'message': _('Continuing repair...'),
            'draft_activity_source': '',
            'repair_history': [],
            'repair_diagnostics': {},
        }
        self._review_draft_was_shown = False
        self._use_studio_layout()
        self._select_studio_tab('preview')
        self._stack.set_visible_child_name('studio')
        self._start_generation_animation(
            _('Continuing repair on the saved draft...'))
        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text(_('Repairing'))
        self._append_chat_status(
            _('🔧 Continuing repair on the saved draft...'))

        try:
            job = service.resume_repair(failed_job_id)
        except Exception as error:
            logging.exception('Could not resume repair')
            self._generation_failed_cb(str(error))
            return
        if job is None:
            self._generation_failed_cb(
                _('There is no saved draft to continue repairing.'))
            return

        self._generation_job_id = job.job_id
        self._set_activity_tools_open(False)
        self._refresh_activity_tools()
        self._aod_session_id = job.session_id
        self._set_chat_entry_sensitive(False)
        service.watch(job.job_id, self._generation_job_callback)
        self._generation_job_updated_from_worker(job)

    def __review_and_install_cb(self, button):
        self._select_studio_tab('review')

    # Default width for the Activity Tools overlay drawer. At supported Sugar
    # sizes it uses at most 60% of the preview and never resizes the generated
    # activity underneath it.
    _SIDEBAR_DEFAULT_WIDTH = 375
    _SIDEBAR_MIN_WIDTH = 240
    _SIDEBAR_MAX_PREVIEW_FRACTION = 0.60

    def __inner_paned_size_allocate_cb(self, paned, alloc):
        if alloc.width <= 1:
            return
        self._inner_paned_initialised = True
        # The Paned now contains only the base preview. Keeping its handle at
        # the right edge preserves the existing anti-flash invariant while
        # the separate Gtk.Revealer supplies the overlay drawer.
        if paned.get_position() != alloc.width:
            paned.set_position(alloc.width)
        self._resize_activity_tools_drawer(alloc.width)

    def _resize_activity_tools_drawer(self, preview_width=None):
        if self._studio_right_panel is None:
            return
        if preview_width is None and self._inner_paned is not None:
            preview_width = self._inner_paned.get_allocated_width()
        if preview_width is None or preview_width <= 1:
            return
        default_width = style.zoom(self._SIDEBAR_DEFAULT_WIDTH)
        minimum = style.zoom(self._SIDEBAR_MIN_WIDTH)
        drawer_width = min(
            default_width,
            max(minimum, int(
                preview_width * self._SIDEBAR_MAX_PREVIEW_FRACTION)))
        self._studio_right_panel.set_size_request(drawer_width, -1)

    def _enforce_closed_sidebar_position(self):
        if self._sidebar_visible or self._inner_paned is None:
            return False
        if self._sidebar_revealer is not None:
            self._sidebar_revealer.set_reveal_child(False)
            self._sidebar_revealer.set_no_show_all(True)
            self._sidebar_revealer.hide()
        width = self._inner_paned.get_allocated_width()
        if width > 1:
            if self._inner_paned.get_position() != width:
                self._inner_paned.set_position(width)
        return False

    def _animate_paned(self, paned, target, done=None):
        if paned is None:
            return
        start = paned.get_position()
        target = int(target)
        # Cancel any in-flight tween on this paned before starting a new
        # one, so overlapping toggles don't fight each other.
        old = self._paned_anim_ids.pop(id(paned), None)
        if old is not None:
            try:
                paned.remove_tick_callback(old)
            except Exception:
                pass
        if start == target:
            paned.set_position(target)
            if done is not None:
                done()
            return
        # Frame-clock driven, time-based tween: vsync-synced updates and
        # an ease-out cubic give a soft, smooth glide independent of the
        # timer jitter a fixed-step tween would suffer.
        duration = 340000.0  # microseconds
        state = {'start': None}

        def tick(widget, frame_clock):
            now = frame_clock.get_frame_time()
            if state['start'] is None:
                state['start'] = now
            progress = min(1.0, (now - state['start']) / duration)
            eased = 1.0 - (1.0 - progress) ** 3
            widget.set_position(int(start + (target - start) * eased))
            if progress >= 1.0:
                self._paned_anim_ids.pop(id(paned), None)
                if done is not None:
                    done()
                return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE

        self._paned_anim_ids[id(paned)] = paned.add_tick_callback(tick)

    def _set_pane_shrink(self, paned, child, shrink):
        if paned is None or child is None:
            return
        try:
            paned.child_set_property(child, 'shrink', shrink)
        except Exception:
            pass

    def _collapse_pane(self, paned, child, target, hide_after=False):
        # Let this pane close past its content minimum for the slide,
        # then leave it tucked away. Manual drags keep shrink=False so
        # the content is never clipped.
        self._set_pane_shrink(paned, child, True)

        def done():
            if hide_after and child is not None:
                child.hide()

        self._animate_paned(paned, target, done if hide_after else None)

    def _expand_pane(self, paned, child, target):
        def done():
            self._set_pane_shrink(paned, child, False)
            self._refresh_preview_layout()
        self._animate_paned(paned, target, done)

    def __preview_fullscreen_toggle_cb(self, button):
        self._preview_is_fullscreen = not self._preview_is_fullscreen
        if self._preview_is_fullscreen:
            # Slide the left chat away and tuck the right sidebar in.
            if self._body_paned is not None:
                self._left_saved_pos = self._body_paned.get_position()
                self._collapse_pane(self._body_paned,
                                    self._studio_left_panel, 0)
            if self._sidebar_revealer is not None:
                self._sidebar_revealer.set_reveal_child(False)
            if self._preview_fullscreen_button is not None:
                self._preview_fullscreen_button.set_label(
                    _('⛶ Exit Fullscreen'))
            if self._ask_bar is not None:
                self._ask_bar.show()
                if self._ask_bar_entry is not None:
                    self._ask_bar_entry.grab_focus()
        else:
            if self._body_paned is not None:
                self._expand_pane(
                    self._body_paned, self._studio_left_panel,
                    self._left_saved_pos
                    if self._left_saved_pos is not None
                    else style.zoom(455))
            if self._sidebar_revealer is not None and self._sidebar_visible:
                self._sidebar_revealer.set_no_show_all(False)
                self._sidebar_revealer.show()
                self._sidebar_revealer.set_reveal_child(True)
            if self._preview_fullscreen_button is not None:
                self._preview_fullscreen_button.set_label(
                    _('⛶ Fullscreen'))
            if self._ask_bar is not None:
                self._ask_bar.hide()
            self._refresh_preview_layout()

    def __sidebar_toggle_cb(self, button):
        opening = not self._sidebar_visible
        if opening and self._preview_is_fullscreen:
            self.__preview_fullscreen_toggle_cb(
                self._preview_fullscreen_button)
        self._set_activity_tools_open(opening)

    def _set_activity_tools_open(self, opened):
        self._sidebar_visible = bool(opened)
        if not self._sidebar_visible:
            self._invalidate_activity_tools_review()
        if self._sidebar_toggle_button is not None:
            self._sidebar_toggle_button.set_label(_('🔧 Change'))
            trigger_context = \
                self._sidebar_toggle_button.get_style_context()
            if self._sidebar_visible:
                trigger_context.add_class(
                    'create-ai-activity-tools-trigger-active')
            else:
                trigger_context.remove_class(
                    'create-ai-activity-tools-trigger-active')
            self._sidebar_toggle_button.set_tooltip_text(
                _('Close Activity Tools') if self._sidebar_visible else
                _('Activity Tools: change this activity or see how it works'))
            self._sidebar_toggle_button.get_accessible().set_name(
                _('Close Activity Tools') if self._sidebar_visible else
                _('Open Activity Tools'))
        revealer = self._sidebar_revealer
        if revealer is None:
            return
        if self._sidebar_visible:
            self._resize_activity_tools_drawer()
            self._show_activity_tools_page('home')
            revealer.set_no_show_all(False)
            revealer.show()
            if self._studio_right_panel is not None:
                self._studio_right_panel.show_all()
            revealer.set_reveal_child(True)
            # Recalculate after the overlay is mapped; the preview allocation
            # may have settled since the first pre-map measurement.
            GObject.idle_add(self._resize_activity_tools_drawer)
            if self._activity_tools_close_button is not None:
                GObject.idle_add(self._focus_activity_tools_close)
        else:
            revealer.set_reveal_child(False)
            GLib.timeout_add(260, self._hide_closed_activity_tools)
        self._refresh_preview_layout()

    def _focus_activity_tools_close(self):
        if self._sidebar_visible and \
                self._activity_tools_close_button is not None:
            self._activity_tools_close_button.grab_focus()
        return False

    def _hide_closed_activity_tools(self):
        if not self._sidebar_visible and self._sidebar_revealer is not None:
            self._sidebar_revealer.set_no_show_all(True)
            self._sidebar_revealer.hide()
            if self._sidebar_toggle_button is not None and \
                    self._sidebar_toggle_button.get_sensitive():
                self._sidebar_toggle_button.grab_focus()
        return False

    def _refresh_preview_layout(self):
        GObject.idle_add(self.__do_refresh_preview_layout)
        GLib.timeout_add(200, self.__do_refresh_preview_layout)

    def __do_refresh_preview_layout(self):
        if self._studio_mode_stack is not None:
            self._studio_mode_stack.queue_resize()
            self._studio_mode_stack.queue_draw()
        if self._live_preview_canvas is not None:
            self._live_preview_canvas.queue_resize()
            self._live_preview_canvas.queue_draw()
        return False

    def _ensure_generation_bundle(self):
        if self._generation_result is None:
            raise ValueError('Generate first')

        bundle_path = self._generation_result.bundle_path
        if bundle_path and os.path.isfile(bundle_path):
            return bundle_path

        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text(_('Packaging XO...'))
        self._append_chat_status(_('Packaging XO bundle...'))

        from generation.pipeline import package_generation_result

        bundle_path = package_generation_result(self._generation_result)
        self._append_chat_status(_('XO bundle packaged.'))
        if self._provider_status_label is not None:
            self._provider_status_label.set_text(
                _('XO packaged for export or install.'))
        return bundle_path

    def _prompt_install_setup(self):
        """Review name and license before packaging an install."""
        if self._generation_result is None:
            return False

        from generation.icons import icon_entity_colors

        result = self._generation_result
        icon_path = os.path.join(
            result.project_path, 'activity', 'activity.svg')
        try:
            with open(icon_path, encoding='utf-8') as icon_file:
                installed_icon = icon_file.read()
        except OSError:
            installed_icon = ''
        default_stroke, default_fill = icon_entity_colors(installed_icon)
        stroke = result.plan.get('icon_stroke_color', default_stroke)
        fill = result.plan.get('icon_fill_color', default_fill)

        dialog = Gtk.Dialog(transient_for=self.get_toplevel(), modal=True)
        dialog.set_decorated(False)
        dialog.get_style_context().add_class('create-ai-dialog')
        dialog.get_style_context().add_class('create-ai-install-dialog')
        dialog.set_size_request(style.zoom(520), -1)

        cancel_btn = dialog.add_button(_('Cancel'), Gtk.ResponseType.CANCEL)
        cancel_btn.get_style_context().add_class('create-ai-dialog-cancel')
        accept_btn = dialog.add_button(
            _('Install & Open'), Gtk.ResponseType.ACCEPT)
        accept_btn.get_style_context().add_class('create-ai-dialog-accept')
        dialog.set_default_response(Gtk.ResponseType.ACCEPT)

        content = dialog.get_content_area()
        content.get_style_context().add_class('create-ai-dialog-content')
        content.set_spacing(0)

        header = Gtk.HBox()
        header.get_style_context().add_class('create-ai-dialog-header')
        title_label = Gtk.Label(_('Install your activity'))
        title_label.get_style_context().add_class('create-ai-dialog-title')
        title_label.set_xalign(0)
        header.pack_start(title_label, True, True, 0)
        close_btn = Gtk.Button(label='✕')
        close_btn.set_tooltip_text(_('Close'))
        close_btn.get_accessible().set_name(_('Close'))
        close_btn.get_style_context().add_class('create-ai-dialog-close')
        close_btn.connect(
            'clicked', lambda b: dialog.response(Gtk.ResponseType.CANCEL))
        header.pack_end(close_btn, False, False, 0)
        content.pack_start(header, False, False, 0)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_max_content_height(style.zoom(620))
        scroll.set_propagate_natural_height(True)
        content.pack_start(scroll, True, True, 0)
        body = Gtk.VBox(spacing=style.zoom(14))
        body.set_border_width(style.zoom(18))
        scroll.add_with_viewport(body)

        intro = Gtk.Label(
            _('Confirm these details before Sugar installs the activity.'))
        intro.get_style_context().add_class('create-ai-dialog-heading')
        intro.set_xalign(0)
        body.pack_start(intro, False, False, 0)

        name_section = Gtk.VBox(spacing=style.zoom(6))
        name_title = Gtk.Label(_('1  Name your activity'))
        name_title.get_style_context().add_class(
            'create-ai-install-section-title')
        name_title.set_xalign(0)
        name_section.pack_start(name_title, False, False, 0)
        name_entry = Gtk.Entry()
        name_entry.set_text(getattr(result.spec, 'name', '') or '')
        name_entry.set_max_length(80)
        name_entry.get_style_context().add_class('create-ai-dialog-entry')
        name_entry.set_activates_default(True)
        name_section.pack_start(name_entry, False, False, 0)
        body.pack_start(name_section, False, False, 0)

        license_section = Gtk.VBox(spacing=style.zoom(6))
        license_title = Gtk.Label(_('2  Choose a license'))
        license_title.get_style_context().add_class(
            'create-ai-install-section-title')
        license_title.set_xalign(0)
        license_section.pack_start(license_title, False, False, 0)
        license_combo = Gtk.ComboBoxText()
        license_combo.get_style_context().add_class(
            'create-ai-install-license')
        for option in self._get_license_options():
            license_combo.append(
                option['spdx'], '%s — %s' % (
                    option['label'], option['description']))
        license_combo.set_active_id(result.spec.license_id)
        if license_combo.get_active_id() is None:
            license_combo.set_active_id('MIT')
        license_section.pack_start(license_combo, False, False, 0)
        body.pack_start(license_section, False, False, 0)

        def name_changed(entry):
            accept_btn.set_sensitive(bool(entry.get_text().strip()))

        name_entry.connect('changed', name_changed)
        name_changed(name_entry)
        header.show_all()
        scroll.show_all()

        response = dialog.run()
        activity_name = ' '.join(name_entry.get_text().split())[:80]
        license_id = license_combo.get_active_id() or 'MIT'
        dialog.destroy()

        if response != Gtk.ResponseType.ACCEPT or not activity_name:
            return False

        from generation.pipeline import apply_generation_install_options
        try:
            apply_generation_install_options(
                result,
                activity_name,
                license_id,
                icon_svg=installed_icon,
                stroke_color=stroke,
                fill_color=fill,
                icon_source=result.plan.get('icon_source', 'generated'),
            )
        except Exception as error:
            logging.exception('Could not apply install options')
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Install setup failed'))
            self._append_chat_message(
                _('Could not prepare activity for installation: %s') % error)
            return False

        for option in self._get_license_options():
            if option['spdx'] == license_id:
                self._selected_options['license'] = option['value']
                break
        if self._preview_empty_title is not None:
            self._preview_empty_title.set_text(activity_name)
        self._refresh_generated_context()
        self._append_chat_status(
            _('Install details confirmed for "%s".') % activity_name)
        return True

    def _prompt_activity_name(self):
        """Prompt the learner to name their activity before export or install.

        Returns True when the learner provides a valid name and it is updated,
        False when they cancel or provide an empty name.
        """
        if self._generation_result is None:
            return False

        current_name = getattr(self._generation_result.spec, 'name', '') or ''

        dialog = Gtk.Dialog(
            transient_for=self.get_toplevel(),
            modal=True,
        )
        dialog.set_decorated(False)
        dialog.get_style_context().add_class('create-ai-dialog')
        dialog.set_size_request(style.zoom(340), -1)

        cancel_btn = dialog.add_button(_('Cancel'), Gtk.ResponseType.CANCEL)
        cancel_btn.get_style_context().add_class('create-ai-dialog-cancel')
        accept_btn = dialog.add_button(_('Next'), Gtk.ResponseType.ACCEPT)
        accept_btn.get_style_context().add_class('create-ai-dialog-accept')
        dialog.set_default_response(Gtk.ResponseType.ACCEPT)

        content = dialog.get_content_area()
        content.get_style_context().add_class('create-ai-dialog-content')
        content.set_spacing(0)

        # Custom light header row (replaces dark WM titlebar).
        header = Gtk.HBox()
        header.get_style_context().add_class('create-ai-dialog-header')
        title_label = Gtk.Label(_('Name your activity'))
        title_label.get_style_context().add_class('create-ai-dialog-title')
        title_label.set_xalign(0)
        header.pack_start(title_label, True, True, 0)
        close_btn = Gtk.Button(label='✕')
        close_btn.set_tooltip_text(_('Close'))
        close_btn.get_accessible().set_name(_('Close'))
        close_btn.get_style_context().add_class('create-ai-dialog-close')
        close_btn.connect(
            'clicked', lambda b: dialog.response(Gtk.ResponseType.CANCEL))
        header.pack_end(close_btn, False, False, 0)
        content.pack_start(header, False, False, 0)
        header.show_all()

        # Body with padding.
        body = Gtk.VBox(spacing=style.zoom(10))
        body.set_border_width(style.zoom(16))
        content.pack_start(body, True, True, 0)
        body.show()

        heading = Gtk.Label(_('Enter a name for your activity:'))
        heading.set_xalign(0)
        heading.get_style_context().add_class('create-ai-dialog-heading')
        body.pack_start(heading, False, False, 0)
        heading.show()

        entry = Gtk.Entry()
        entry.set_text(current_name)
        entry.set_activates_default(True)
        entry.get_style_context().add_class('create-ai-dialog-entry')
        body.pack_start(entry, False, False, style.zoom(4))
        entry.show()

        response = dialog.run()
        new_name = ' '.join(entry.get_text().split())
        dialog.destroy()

        if response != Gtk.ResponseType.ACCEPT or not new_name:
            return False

        if len(new_name) > 80:
            new_name = new_name[:80]

        if new_name != current_name:
            self._generation_result.spec.name = new_name
            self._generation_result.bundle_path = ''
            if self._preview_empty_title is not None:
                self._preview_empty_title.set_text(new_name)
            self._append_chat_status(
                _('Activity name updated to "%s".') % new_name)

        return True

    def _prompt_and_apply_license(self, action_label):
        """Ask which license to bundle with, then apply it to the result.

        Returns True when the learner confirms and the license is applied,
        False when they cancel or the update fails.
        """
        if self._generation_result is None:
            return False

        options = self._get_license_options()
        current = self._selected_options.get('license', 'mit')

        dialog = Gtk.Dialog(
            transient_for=self.get_toplevel(),
            modal=True,
        )
        dialog.set_decorated(False)
        dialog.get_style_context().add_class('create-ai-dialog')
        dialog.set_size_request(style.zoom(380), -1)

        cancel_btn = dialog.add_button(_('Cancel'), Gtk.ResponseType.CANCEL)
        cancel_btn.get_style_context().add_class('create-ai-dialog-cancel')
        accept_btn = dialog.add_button(
            action_label, Gtk.ResponseType.ACCEPT)
        accept_btn.get_style_context().add_class('create-ai-dialog-accept')
        dialog.set_default_response(Gtk.ResponseType.ACCEPT)

        content = dialog.get_content_area()
        content.get_style_context().add_class('create-ai-dialog-content')
        content.set_spacing(0)

        # Custom light header row (replaces dark WM titlebar).
        header = Gtk.HBox()
        header.get_style_context().add_class('create-ai-dialog-header')
        title_label = Gtk.Label(_('Choose a license'))
        title_label.get_style_context().add_class('create-ai-dialog-title')
        title_label.set_xalign(0)
        header.pack_start(title_label, True, True, 0)
        close_btn = Gtk.Button(label='✕')
        close_btn.set_tooltip_text(_('Close'))
        close_btn.get_accessible().set_name(_('Close'))
        close_btn.get_style_context().add_class('create-ai-dialog-close')
        close_btn.connect(
            'clicked', lambda b: dialog.response(Gtk.ResponseType.CANCEL))
        header.pack_end(close_btn, False, False, 0)
        content.pack_start(header, False, False, 0)
        header.show_all()

        # Body with padding.
        body = Gtk.VBox(spacing=style.zoom(10))
        body.set_border_width(style.zoom(16))
        content.pack_start(body, True, True, 0)
        body.show()

        heading = Gtk.Label(
            _('Pick the license to bundle with this activity.'))
        heading.set_xalign(0)
        heading.get_style_context().add_class('create-ai-dialog-heading')
        body.pack_start(heading, False, False, 0)
        heading.show()

        buttons = []
        group = None
        for option in options:
            radio = Gtk.RadioButton.new_with_label_from_widget(
                group, '%s — %s' % (option['label'], option['description']))
            if group is None:
                group = radio
            if option['value'] == current:
                radio.set_active(True)
            radio.get_style_context().add_class('create-ai-dialog-radio')
            body.pack_start(radio, False, False, 0)
            radio.show()
            buttons.append((option['value'], radio))

        response = dialog.run()
        selected = current
        for value, radio in buttons:
            if radio.get_active():
                selected = value
                break
        dialog.destroy()

        if response != Gtk.ResponseType.ACCEPT:
            return False

        self._selected_options['license'] = selected

        from generation.pipeline import reapply_generation_license

        license_info = self._get_selected_license()
        try:
            reapply_generation_license(
                self._generation_result, license_info['spdx'])
        except Exception as error:
            logging.exception('Could not apply the selected license')
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('License update failed'))
            self._append_chat_message(
                _('License update failed: %s') % error)
            return False

        self._refresh_generated_context()
        self._append_chat_status(
            _('License set to %s.') % license_info['label'])
        return True

    def __export_xo_cb(self, button):
        if self._generation_result is None:
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Generate first'))
            return

        if not self._prompt_activity_name():
            return

        if not self._prompt_and_apply_license(_('Export')):
            return

        try:
            bundle_path = self._ensure_generation_bundle()
        except Exception as error:
            logging.exception('Could not package generated XO bundle')
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Packaging failed'))
            self._append_chat_message(_('Packaging failed: %s') % error)
            return

        dialog = Gtk.FileChooserDialog(
            title=_('Export XO bundle'),
            parent=self.get_toplevel(),
            action=Gtk.FileChooserAction.SAVE,
        )
        dialog.add_buttons(
            _('Cancel'), Gtk.ResponseType.CANCEL,
            _('Export'), Gtk.ResponseType.ACCEPT,
        )
        dialog.set_do_overwrite_confirmation(True)
        dialog.set_current_name(os.path.basename(bundle_path))
        response = dialog.run()
        destination = dialog.get_filename()
        dialog.destroy()

        if response != Gtk.ResponseType.ACCEPT or not destination:
            return

        try:
            shutil.copy2(bundle_path, destination)
        except OSError as error:
            logging.exception('Could not export generated XO bundle')
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Export failed'))
            self._append_chat_message(_('Export failed: %s') % error)
            return

        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text(_('Exported'))
        self._append_chat_message(
            _('XO bundle exported to %s') % destination)
        self._show_export_result(_('XO bundle exported'), destination)

    def __export_flatpak_cb(self, button):
        if self._generation_result is None:
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Generate first'))
            return

        if self._flatpak_export_running:
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Packaging Flatpak...'))
            return

        if not self._prompt_activity_name():
            return

        if not self._prompt_and_apply_license(_('Export')):
            return

        # Packaging can invoke flatpak-builder, which may run for many
        # minutes, so it must not block the Sugar shell's main loop.
        self._flatpak_export_running = True
        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text(_('Packaging Flatpak...'))
        self._append_chat_status(_('Packaging Flatpak export...'))

        worker = threading.Thread(
            target=self._flatpak_export_worker,
            args=(self._generation_result,),
        )
        worker.daemon = True
        worker.start()

    def _flatpak_export_worker(self, result):
        from exports.flatpak import package_flatpak

        try:
            export = package_flatpak(result)
        except Exception as error:
            logging.exception('Could not package Flatpak export')
            GObject.idle_add(
                self._flatpak_export_finished_cb, None, str(error))
            return
        GObject.idle_add(self._flatpak_export_finished_cb, export, None)

    def _flatpak_export_finished_cb(self, export, error):
        # Hold the guard flag through the whole interaction, including the
        # (non-modal) save dialog's nested loop, so a second click cannot
        # start a concurrent export that collides on the staging paths.
        try:
            if error is not None or export is None:
                if self._prompt_status_label is not None:
                    self._prompt_status_label.set_text(_('Packaging failed'))
                self._append_chat_message(
                    _('Flatpak packaging failed: %s')
                    % (error or _('unknown')))
                return False

            artifact_path = export['path']
            if export['kind'] == 'flatpak':
                self._append_chat_status(
                    _('Built installable Flatpak bundle.'))
                title = _('Export Flatpak bundle')
            elif export.get('builder_available'):
                self._append_chat_status(
                    _('Flatpak build did not finish; exported buildable '
                      'Flatpak sources instead.'))
                title = _('Export Flatpak sources')
            else:
                self._append_chat_status(
                    _('flatpak-builder not found; exported buildable Flatpak '
                      'sources instead.'))
                title = _('Export Flatpak sources')

            dialog = Gtk.FileChooserDialog(
                title=title,
                parent=self.get_toplevel(),
                action=Gtk.FileChooserAction.SAVE,
            )
            dialog.add_buttons(
                _('Cancel'), Gtk.ResponseType.CANCEL,
                _('Export'), Gtk.ResponseType.ACCEPT,
            )
            dialog.set_do_overwrite_confirmation(True)
            dialog.set_current_name(os.path.basename(artifact_path))
            response = dialog.run()
            destination = dialog.get_filename()
            dialog.destroy()

            if response != Gtk.ResponseType.ACCEPT or not destination:
                return False

            try:
                shutil.copy2(artifact_path, destination)
            except OSError as copy_error:
                logging.exception('Could not export Flatpak artifact')
                if self._prompt_status_label is not None:
                    self._prompt_status_label.set_text(_('Export failed'))
                self._append_chat_message(
                    _('Export failed: %s') % copy_error)
                return False

            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Exported'))
            if export['kind'] == 'flatpak':
                self._append_chat_message(
                    _('Flatpak bundle exported to %s') % destination)
                self._show_export_result(
                    _('Flatpak bundle exported'), destination)
            else:
                self._append_chat_message(
                    _('Flatpak sources exported to %s. Run flatpak-builder '
                      'to build the bundle.') % destination)
                self._show_export_result(
                    _('Flatpak sources exported'), destination,
                    note=export.get('reason', '') or _(
                        'Run flatpak-builder on these sources to build the '
                        'installable bundle.'))
            return False
        finally:
            self._flatpak_export_running = False

    def __install_and_open_cb(self, button):
        if self._generation_result is None:
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Generate first'))
            return

        if not self._prompt_install_setup():
            return

        from sugar3.bundle.activitybundle import ActivityBundle

        try:
            bundle_path = self._ensure_generation_bundle()
            install_path = ActivityBundle(bundle_path).install()
            try:
                subprocess.Popen(['sugar-activity3'], cwd=install_path)
            except FileNotFoundError:
                raise ValueError(
                    'sugar-activity3 is not installed; install the Sugar '
                    'toolkit (sugar-toolkit-gtk3) to open activities.')
        except Exception as error:
            logging.exception('Could not install generated activity')
            if self._prompt_status_label is not None:
                self._prompt_status_label.set_text(_('Install failed'))
            self._append_chat_message(_('Install failed: %s') % error)
            return

        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text(_('Installed'))
        self._append_chat_message(
            _('Installed to %s and opened with sugar-activity3.')
            % install_path)
        self._show_export_result(
            _('Activity installed'), install_path,
            note=_('Opened with sugar-activity3. You can also launch it '
                   'from the Sugar home view.'))

    def _show_export_result(self, title, path, note=''):
        """Confirm where an exported/installed artifact landed.

        Offers quick "Reveal in files" and "Copy path" actions so the learner
        can find the bundle without hunting through the profile directory.
        """
        body = path
        size_text = self._format_file_size(path)
        if size_text:
            body = '%s\n%s' % (path, size_text)
        if note:
            body = '%s\n\n%s' % (body, note)
        try:
            dialog = Gtk.MessageDialog(
                parent=self.get_toplevel(),
                modal=True,
                message_type=Gtk.MessageType.INFO,
                buttons=Gtk.ButtonsType.NONE,
                text=title,
            )
        except Exception:
            logging.exception('Could not show export result dialog')
            return
        dialog.format_secondary_text(body)
        dialog.add_button(_('Reveal in files'), 1)
        dialog.add_button(_('Copy path'), 2)
        dialog.add_button(_('Close'), Gtk.ResponseType.CLOSE)
        while True:
            response = dialog.run()
            if response == 1:
                self._reveal_in_files(path)
                continue
            if response == 2:
                self._copy_to_clipboard(path)
                continue
            break
        dialog.destroy()

    def _reveal_in_files(self, path):
        target = path if os.path.isdir(path) else os.path.dirname(path)
        try:
            subprocess.Popen(['xdg-open', target])
        except OSError:
            logging.exception('Could not open the file manager')

    def _copy_to_clipboard(self, text):
        try:
            clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            clipboard.set_text(text, -1)
            clipboard.store()
        except Exception:
            logging.exception('Could not copy the path to the clipboard')

    @staticmethod
    def _format_file_size(path):
        try:
            if os.path.isdir(path):
                return ''
            size = float(os.path.getsize(path))
        except OSError:
            return ''
        for unit in ('bytes', 'KB', 'MB', 'GB'):
            if size < 1024 or unit == 'GB':
                if unit == 'bytes':
                    return '%d %s' % (int(size), unit)
                return '%.1f %s' % (size, unit)
            size /= 1024.0
        return ''

        if self._prompt_status_label is not None:
            self._prompt_status_label.set_text(_('Opening'))

    def __studio_back_cb(self, button):
        self._use_centered_layout()
        self._stack.set_visible_child_name('create')

    def __studio_rebuild_cb(self, button):
        self.__send_button_clicked_cb(button)

    def __live_edit_entry_activate_cb(self, entry):
        self.__live_edit_add_clicked_cb(entry)

    def __chat_entry_activate_cb(self, entry):
        self.__chat_send_clicked_cb(entry)

    def __chat_send_clicked_cb(self, button):
        if self._chat_entry is None:
            return

        text = self._chat_entry.get_text().strip()
        if not text:
            self._chat_entry.grab_focus()
            return

        self._chat_entry.set_text('')
        if self._generation_result is not None:
            self._submit_refinement_from_prompt(text, source='chat')
            return

        current_prompt = self._get_prompt_text()
        if current_prompt:
            prompt = _('%(prompt)s\n\nRefinement: %(refinement)s') % {
                'prompt': current_prompt,
                'refinement': text,
            }
        else:
            prompt = text
        self._set_prompt_text(prompt)
        self._submit_generation_from_prompt(prompt, chat_prompt=text)

    def __live_toggle_clicked_cb(self, button, enabled):
        self._live_edit_enabled = enabled
        self._select_start = None
        self._select_rect = None
        if self._preview_shell is not None:
            try:
                self._preview_shell.set_above_child(enabled)
                self._preview_shell.queue_draw()
            except Exception:
                pass
        if self._live_edit_on_button is not None:
            self._live_edit_on_button.get_style_context().remove_class(
                'create-ai-live-toggle-active')
        if self._live_edit_off_button is not None:
            self._live_edit_off_button.get_style_context().remove_class(
                'create-ai-live-toggle-active')

        if enabled and self._live_edit_on_button is not None:
            self._live_edit_on_button.get_style_context().add_class(
                'create-ai-live-toggle-active')
        elif self._live_edit_off_button is not None:
            self._live_edit_off_button.get_style_context().add_class(
                'create-ai-live-toggle-active')

        for mode_button, mode_enabled in (
                (self._ask_bar_edit_on, True),
                (self._ask_bar_edit_off, False)):
            if mode_button is None:
                continue
            mode_context = mode_button.get_style_context()
            if mode_enabled == enabled:
                mode_context.add_class('create-ai-ask-mode-active')
            else:
                mode_context.remove_class('create-ai-ask-mode-active')

        if self._ask_bar_plus is not None:
            self._ask_bar_plus.set_visible(enabled)
        if self._ask_bar_target_label is not None:
            self._ask_bar_target_label.set_visible(enabled)
        if self._ask_bar_entry is not None:
            self._ask_bar_entry.set_placeholder_text(
                _('Describe a change for the selected part')
                if enabled else _('Ask anything'))

        if self._live_edit_entry is not None:
            self._live_edit_entry.set_sensitive(enabled)
        if enabled:
            self._set_live_edit_status(
                _('Click or drag on the preview to pick a target.'))
        else:
            self._set_live_edit_status(
                _('Play mode: clicks go to the activity.'))

    def __live_edit_add_clicked_cb(self, button):
        if self._live_edit_entry is None:
            return

        if not self._live_edit_enabled:
            self._set_live_edit_status(
                _('Turn Live Edit on before adding changes.'))
            return

        text = self._live_edit_entry.get_text().strip()
        if not text:
            self._live_edit_entry.grab_focus()
            self._set_live_edit_status(
                _('Describe the preview change first.'))
            return

        self._live_edit_entry.set_text('')
        if self._generation_result is None:
            self._set_live_edit_status(
                _('Generate an activity before preview refinements.'))
            self._append_chat_message(
                _('Generate an activity first, then describe refinements.'))
            return

        self._submit_refinement_from_prompt(text, source='preview')

    def __stage_card_enter_notify_cb(self, card, event):
        if event.mode == Gdk.CrossingMode.NORMAL:
            card.get_style_context().add_class('create-ai-stage-card-hover')
        return False

    def __stage_card_leave_notify_cb(self, card, event):
        card.get_style_context().remove_class('create-ai-stage-card-hover')
        return False

    def __stage_card_button_release_cb(self, card, event, callback):
        if event.button != 1:
            return False
        alloc = card.get_allocation()
        if 0 < event.x < alloc.width and 0 < event.y < alloc.height:
            callback()
        return False

    def __open_create_view(self):
        self._use_centered_layout()
        self._stack.set_visible_child_name('create')
        self.focus_prompt()

    def __home_create_new_cb(self, button):
        self.__open_create_view()

    def __back_to_home_cb(self, button):
        self._go_home()

    def __home_mapped_cb(self, widget):
        self._refresh_home_projects()

    def __home_refresh_cb(self, button):
        self._refresh_home_projects()

    def __home_icon_release_cb(self, icon, event, project):
        if event.button != 1:
            return False
        self._launch_generated_project(project)
        return False

    def __home_center_release_cb(self, icon, event):
        if event.button != 1:
            return False
        self.__home_create_new_cb(None)
        return False

    def __home_palette_open_cb(self, item, project):
        self._launch_generated_project(project)

    def __home_palette_modify_cb(self, item, project):
        self._open_project_in_studio(project)

    def _launch_generated_project(self, project):
        try:
            subprocess.Popen(['sugar-activity3'],
                             cwd=project['project_path'])
        except FileNotFoundError:
            if self._home_status_label is not None:
                self._home_status_label.set_text(
                    _('sugar-activity3 is not installed; install the '
                      'Sugar toolkit (sugar-toolkit-gtk3) to open '
                      'activities.'))
            return
        except OSError as error:
            logging.exception('Could not launch generated activity')
            if self._home_status_label is not None:
                self._home_status_label.set_text(
                    _('Could not open %(name)s: %(error)s') % {
                        'name': project['name'],
                        'error': error,
                    })
            return
        if self._home_status_label is not None:
            self._home_status_label.set_text(
                _('Opening %s...') % project['name'])

    def _open_project_in_studio(self, project):
        from generation.generator import restore_generation_result
        from core.projects import build_spec_from_plan
        from core.projects import find_session_for_project
        from service.service import get_service

        session = None
        revision = None
        try:
            match = find_session_for_project(
                project['project_path'], get_service().list_sessions())
            if match is not None:
                session, revision = match
        except Exception:
            logging.exception('Could not read sessions while reopening')

        if session is not None:
            spec = session.spec
            summary = dict(revision.result_summary)
        else:
            # No session recorded for this project (older build): rebuild
            # a spec from the plan; refinements will start a new thread.
            spec = build_spec_from_plan(project['plan'])
            summary = {
                'project_path': project['project_path'],
                'bundle_path': project['bundle_path'],
            }

        result = restore_generation_result(spec, summary)
        if result is None:
            if self._home_status_label is not None:
                self._home_status_label.set_text(
                    _('Could not reopen %s: its files are missing or '
                      'damaged.') % project['name'])
            return

        self.cancel_generation()
        self._aod_session_id = session.session_id if session else ''
        self._aod_active_revision_id = \
            revision.revision_id if revision else ''
        self._aod_original_prompt = spec.prompt
        self._set_prompt_text(spec.prompt)
        self._set_studio_prompt(spec.prompt)

        self._use_studio_layout()
        self._select_studio_tab('preview')
        self._stack.set_visible_child_name('studio')

        self._apply_generation_result(result, announce=False)
        self._append_chat_status(_('Reopened from your activities'))

    def __focus_prompt_text(self):
        if self._prompt_text is not None and \
                not self._provider_control_has_focus():
            self._prompt_text.grab_focus()
        return False

    def _provider_control_has_focus(self):
        top_level = self.get_toplevel()
        if not isinstance(top_level, Gtk.Window):
            return False

        focused = top_level.get_focus()
        return focused in (
            self._provider_combo,
            self._provider_key_entry,
            self._provider_paste_button,
            self._provider_model_entry,
            self._provider_endpoint_entry,
            self._provider_apply_button,
            self._provider_remove_button,
        )


def _clean_generation_error_text(error_text):
    """Strip redundant pipeline prefixes so the learner sees the real
    validation reasons instead of a doubled-up error chain.

    The pipeline wraps validation/repair failures with implementation detail.
    These prefixes are implementation details; the learner only needs
    the <reasons> part.
    """
    text = str(error_text or '').strip()
    for prefix in (
            'Provider could not repair activity code: ',
            'Provider could not generate valid activity code: ',
            'Provider generated code did not pass validation: '):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
    return text


def _format_user_friendly_error(error_text):
    """Format raw pipeline/preview errors into human-friendly explanations
    describing what went wrong so the learner understands the issue clearly.
    """
    cleaned = _clean_generation_error_text(error_text)
    if not cleaned:
        return _('What went wrong: An unknown issue occurred during processing.')

    text_lower = cleaned.lower()

    if any(k in text_lower for k in (
            'attempt_limit_reached', 'validation still failed',
            'could not repair')):
        return _(
            'What went wrong: The AI generated draft code, but could not '
            'automatically pass all validation checks after several retries.'
        )

    if any(k in text_lower for k in (
            'syntaxerror', 'invalid syntax', 'indentationerror')):
        return _(
            'What went wrong: The generated Python code has a syntax '
            'error. You can review the code in the Review tab or try refining.'
        )

    if any(k in text_lower for k in (
            'nameerror', 'is not defined', 'importerror',
            'modulenotfounderror', 'attributeerror')):
        return _(
            'What went wrong: The activity code refers to a missing '
            'variable, function, or library.'
        )

    if any(k in text_lower for k in (
            'api key', 'unauthorized', 'quota', 'rate limit', '401', '403',
            'connection refused', 'timeout')):
        return _(
            'What went wrong: Could not connect to the AI model provider. '
            'Please check your API key or network connection.'
        )

    if any(k in text_lower for k in (
            'drawingarea', 'cairo', 'canvas', 'zerodivisionerror',
            'typeerror', 'valueerror')):
        return _(
            'What went wrong: A runtime issue occurred while rendering the '
            'activity preview.'
        )

    first_line = cleaned.split('\n')[0]
    if len(first_line) > 160:
        first_line = first_line[:157].rstrip() + '...'
    return _('What went wrong: %s') % first_line
