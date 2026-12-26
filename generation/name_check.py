# Copyright (C) 2026 Sugar Labs
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Find and fix names a generated activity uses but never gets.

Smaller models often forget an import, or import a Sugar name that does
not exist.  Python only reports the first one, at run time, so a draft with
four of them needs four repair rounds.  Reading the source finds all of them
at once, and most can be fixed without asking the model again.
"""

import ast
import builtins
import difflib
import functools
import importlib.util
import os


_GI_NAMES = (
    'Gdk', 'GdkPixbuf', 'GLib', 'GObject', 'Gtk', 'Pango', 'PangoCairo')

# Only names with one sensible meaning.  ``datetime`` is left out because it
# is both a module and a class.
_IMPORT_FOR_NAME = {
    '_': 'from gettext import gettext as _',
    'Fraction': 'from fractions import Fraction',
    'ActivityToolbarButton':
        'from sugar3.activity.widgets import ActivityToolbarButton',
    'StopButton': 'from sugar3.activity.widgets import StopButton',
    'ToolbarBox': 'from sugar3.graphics.toolbarbox import ToolbarBox',
    'ToolButton': 'from sugar3.graphics.toolbutton import ToolButton',
    'ToggleToolButton':
        'from sugar3.graphics.toggletoolbutton import ToggleToolButton',
    'RadioToolButton':
        'from sugar3.graphics.radiotoolbutton import RadioToolButton',
    'activity': 'from sugar3.activity import activity',
    'style': 'from sugar3.graphics import style',
    'sugar3': 'import sugar3',
}
_IMPORT_FOR_NAME.update(
    (name, 'import %s' % name)
    for name in ('cairo', 'json', 'logging', 'math', 'random', 'time'))
_IMPORT_FOR_NAME.update(
    (name, 'from gi.repository import %s' % name) for name in _GI_NAMES)

_MODULE_NAMES = {
    '__builtins__', '__doc__', '__file__', '__name__', '__package__',
    '__spec__',
}
_MAX_LISTED_NAMES = 60

# Pattern matching nodes only exist on Python 3.10 and newer.
_MATCH_MAPPING = getattr(ast, 'MatchMapping', ())
_NAMED_PATTERNS = tuple(getattr(ast, name) for name in ('MatchAs', 'MatchStar')
                        if hasattr(ast, name))


def find_name_issues(source):
    """Return one error for each group of names that cannot resolve."""
    tree = _parse(source)
    if tree is None:
        return []

    issues = []
    for name, line in sorted(_undefined_names(tree).items()):
        statement = _IMPORT_FOR_NAME.get(name)
        issues.append(
            "'%s' is used on line %d but never imported or defined; %s." % (
                name, line,
                'add `%s`' % statement if statement else
                'define it before it is used, or remove it'))

    for name, line in sorted(_undefined_members(tree).items()):
        issues.append(
            'self.%s is used on line %d but GeneratedActivity never defines '
            'it, so the activity will crash in Sugar; write that method or '
            'set that attribute in __init__, or use one that exists.'
            % (name, line))

    for module, names in sorted(_missing_module_names(tree).items()):
        available = _names_in_module(module)
        if available is None:
            issues.append('The module %s does not exist.' % module)
            continue
        issues.append('%s has no %s. %s' % (
            module, ', '.join(sorted(names)),
            _suggestions(names, available)))
    return issues


def repair_names(source):
    """Return ``(source, repairs)`` after adding or correcting imports."""
    repairs = []
    source, fixed = _repair_sugar_imports(source)
    if fixed:
        repairs.append({
            'kind': 'unknown_sugar_import',
            'count': len(fixed),
            'replacement': ', '.join(fixed),
        })

    tree = _parse(source)
    if tree is None:
        return source, repairs
    missing = {name: line for name, line in _undefined_names(tree).items()
               if name in _IMPORT_FOR_NAME}
    if missing:
        statements = sorted({_IMPORT_FOR_NAME[name] for name in missing})
        source = _insert_imports(
            source, tree, statements, min(missing.values()))
        repairs.append({
            'kind': 'missing_import',
            'count': len(statements),
            'replacement': '; '.join(statements),
        })
    return source, repairs


def _parse(source):
    try:
        return ast.parse(source)
    except (SyntaxError, TypeError, ValueError):
        return None


def _undefined_names(tree):
    """Map each name that is bound nowhere in the file to its first line.

    Scopes are ignored on purpose: a name bound anywhere counts as defined,
    so valid code is never reported.
    """
    bound = set(dir(builtins)) | _MODULE_NAMES
    loaded = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                loaded[node.id] = min(
                    node.lineno, loaded.get(node.id, node.lineno))
            else:
                bound.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == '*':
                    return {}
                bound.add(alias.asname or alias.name.split('.')[0])
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.update(node.names)
        elif isinstance(node, _MATCH_MAPPING):
            bound.add(node.rest)
        elif isinstance(node, (
                ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                ast.ExceptHandler) + _NAMED_PATTERNS):
            bound.add(node.name)
    return {name: line for name, line in loaded.items() if name not in bound}


def _undefined_members(tree):
    """Map each ``self`` attribute that GeneratedActivity lacks to its line.

    The preview answers any unknown attribute with a do-nothing stand-in, so
    the runtime check cannot see these.
    """
    defined = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and \
                not isinstance(node.ctx, ast.Load):
            defined.add(node.attr)
        elif isinstance(node, (
                ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, ast.Name):
            if node.id == 'setattr':
                return {}
            if not isinstance(node.ctx, ast.Load):
                defined.add(node.id)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            # hasattr(self, 'name') and getattr(self, 'name', default).
            defined.add(node.value)

    missing = {}
    for class_node in tree.body:
        if not isinstance(class_node, ast.ClassDef) or \
                class_node.name != 'GeneratedActivity' or \
                [_last_name(base) for base in class_node.bases] != \
                ['Activity']:
            continue
        for node in ast.walk(class_node):
            if isinstance(node, ast.Attribute) and \
                    isinstance(node.value, ast.Name) and \
                    node.value.id == 'self' and \
                    node.attr not in defined and \
                    not _activity_has(node.attr):
                missing[node.attr] = min(
                    node.lineno, missing.get(node.attr, node.lineno))
        # A nested class has its own ``self``.
        if any(isinstance(node, ast.ClassDef) and node is not class_node
               for node in ast.walk(class_node)):
            return {}
    return missing


def _last_name(node):
    return getattr(node, 'attr', getattr(node, 'id', ''))


@functools.lru_cache(maxsize=None)
def _activity_has(name):
    """Return whether a Sugar Activity provides ``name`` by itself."""
    if name.startswith('__'):
        return True
    for module in ('sugar3.activity.activity', 'sugar3.graphics.window'):
        members = _members_in_module(module)
        if members is None or name in members:
            return True
    try:
        import gi
        gi.require_version('Gtk', '3.0')
        from gi.repository import Gtk
    except (ImportError, ValueError):
        return True
    return hasattr(Gtk.Window, name)


@functools.lru_cache(maxsize=None)
def _members_in_module(module):
    tree = _module_tree(module)
    if tree is None:
        return None
    return frozenset(
        node.attr if isinstance(node, ast.Attribute) else node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Attribute, ast.FunctionDef)))


def _missing_module_names(tree):
    """Map each sugar3 module to the names the code wrongly expects in it."""
    missing = {}
    module_aliases = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.level or \
                not _is_sugar_module(node.module):
            continue
        if not _module_exists(node.module):
            missing.setdefault(node.module, set())
            continue
        available = _names_in_module(node.module)
        for alias in node.names:
            submodule = '%s.%s' % (node.module, alias.name)
            if available is not None and alias.name != '*' and \
                    alias.name not in available:
                missing.setdefault(node.module, set()).add(alias.name)
            elif _module_exists(submodule):
                module_aliases[alias.asname or alias.name] = submodule

    # ``style.MISSING`` fails just like importing MISSING, but only once that
    # line runs.  Skip an alias that the code also uses as a variable.
    reassigned = {
        node.id for node in ast.walk(tree)
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load)
    } | {node.arg for node in ast.walk(tree) if isinstance(node, ast.arg)}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or \
                not isinstance(node.value, ast.Name) or \
                not isinstance(node.ctx, ast.Load) or \
                node.value.id in reassigned:
            continue
        module = module_aliases.get(node.value.id)
        available = _names_in_module(module) if module else None
        if available is not None and node.attr not in available:
            missing.setdefault(module, set()).add(node.attr)
    return missing


def _repair_sugar_imports(source):
    """Correct sugar3 imports whose right form is not in doubt.

    An unknown name that is never used is dropped.  ``BLACK`` becomes
    ``COLOR_BLACK as BLACK`` when the module has that constant.
    """
    tree = _parse(source)
    if tree is None:
        return source, []
    used = {
        node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    lines = source.splitlines(keepends=True)
    fixed = []
    for node in sorted(
            (item for item in tree.body if isinstance(item, ast.ImportFrom)),
            key=lambda item: item.lineno, reverse=True):
        if node.level or not _is_sugar_module(node.module):
            continue
        available = _names_in_module(node.module)
        if available is None:
            continue
        kept = []
        changed = []
        for alias in node.names:
            bound_name = alias.asname or alias.name
            constant = 'COLOR_%s' % alias.name
            if alias.name == '*' or alias.name in available:
                kept.append(alias)
            elif bound_name not in used:
                changed.append(alias.name)
            elif constant in available:
                kept.append(ast.alias(name=constant, asname=bound_name))
                changed.append(alias.name)
            else:
                kept.append(alias)
        # Leave anything that shares its line with other code alone.
        first, last = node.lineno - 1, node.end_lineno
        if not changed or ast.get_source_segment(source, node) != \
                ''.join(lines[first:last]).strip():
            continue
        replacement = ''
        if kept:
            # ast.unparse is unavailable on Python 3.8.
            names = [alias.name + (' as ' + alias.asname if alias.asname
                                   else '') for alias in kept]
            replacement = 'from %s import %s\n' % (
                node.module, ', '.join(names))
        lines[first:last] = [replacement]
        fixed.extend(changed)
    return ''.join(lines), sorted(fixed)


def _insert_imports(source, tree, statements, first_use):
    """Keep imports after setup but before any repaired name is used."""
    position = 0
    if ast.get_docstring(tree) is not None:
        position = tree.body[0].end_lineno
    has_gi_version = False
    for node in tree.body:
        if node.end_lineno >= first_use:
            break
        if isinstance(node, (
                ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            break
        is_version_call = (
            isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and
            isinstance(node.value.func, ast.Attribute) and
            node.value.func.attr == 'require_version')
        has_gi_version = has_gi_version or is_version_call
        if is_version_call or isinstance(node, (ast.Import, ast.ImportFrom)):
            position = node.end_lineno

    if not has_gi_version and \
            'from gi.repository import Gtk' in statements:
        statements = [
            'import gi', "gi.require_version('Gtk', '3.0')"] + statements
    lines = source.splitlines(keepends=True)
    if position and not lines[position - 1].endswith('\n'):
        lines[position - 1] += '\n'
    lines[position:position] = [line + '\n' for line in statements]
    return ''.join(lines)


def _suggestions(names, available):
    close = sorted({
        match for name in names
        for match in difflib.get_close_matches(name, available, 3, 0.6)})
    public = sorted(name for name in available if not name.startswith('_'))
    if len(public) <= _MAX_LISTED_NAMES:
        return 'It only provides: %s.' % ', '.join(public)
    if close:
        return 'Close matches: %s.' % ', '.join(close)
    return 'Remove it.'


def _is_sugar_module(module):
    return bool(module) and module.split('.')[0] == 'sugar3'


@functools.lru_cache(maxsize=None)
def _find_spec(module):
    try:
        return importlib.util.find_spec(module)
    except Exception:
        return None


def _module_tree(module):
    origin = getattr(_find_spec(module), 'origin', None)
    if not origin or not origin.endswith('.py'):
        return None
    try:
        with open(origin, encoding='utf-8') as module_file:
            return ast.parse(module_file.read())
    except (OSError, SyntaxError, ValueError):
        return None


def _module_exists(module):
    # Without sugar3 itself there is nothing to compare against.
    return _find_spec('sugar3') is None or _find_spec(module) is not None


@functools.lru_cache(maxsize=None)
def _names_in_module(module):
    """Return the names a module defines, or None when that is unknown.

    The file is read rather than imported, so checking has no side effects.
    """
    tree = _module_tree(module)
    if tree is None:
        return None

    names = set()
    for directory in _find_spec(module).submodule_search_locations or ():
        for entry in os.listdir(directory):
            names.add(os.path.splitext(entry)[0])
    pending = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (
                ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(
                alias.asname or alias.name.split('.')[0]
                for alias in node.names)
        elif isinstance(node, ast.Name) and \
                not isinstance(node.ctx, ast.Load):
            names.add(node.id)
        elif isinstance(node, ast.Global):
            names.update(node.names)
        pending.extend(ast.iter_child_nodes(node))
    if '*' in names or '__getattr__' in names:
        return None
    return frozenset(names)
