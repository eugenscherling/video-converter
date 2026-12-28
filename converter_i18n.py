"""Load offline interface translations and resolve desktop language preferences."""

import json
import os
import re
from pathlib import Path
from string import Formatter

from PySide6.QtCore import QLocale, QStandardPaths


def locale_key(value):
    value = value.strip()
    base, _, modifier = value.partition('@')
    parts = base.split('.', 1)[0].replace('-', '_').split('_')
    if len(parts) == 1 and parts[0].lower() in {'c', 'posix'}:
        return 'en'
    if modifier in {'latin', 'cyrillic'} and (len(parts) < 2 or len(parts[1]) != 4):
        parts.insert(1, {'latin': 'Latn', 'cyrillic': 'Cyrl'}[modifier])
    if not re.fullmatch(r'[A-Za-z]{2,3}(?:_[A-Za-z]{4})?(?:_(?:[A-Za-z]{2}|\d{3}))?', '_'.join(parts)):
        return ''
    return '_'.join([parts[0].lower(), *[p.title() if len(p) == 4 else p.upper() for p in parts[1:]]])


def system_preferences():
    locale = os.environ.get('LC_ALL') or os.environ.get('LC_MESSAGES') or os.environ.get('LANG')
    if locale and locale_key(locale) == 'en' and locale.split('.', 1)[0].lower() in {'c', 'posix'}:
        return ['en']
    return [*os.environ.get('LANGUAGE', '').split(':'), locale or '', *QLocale.system().uiLanguages()]


def valid_template(source, target):
    if not isinstance(target, str) or not target.strip():
        return False
    try:
        def fields(text):
            tokens = [token for token in Formatter().parse(text) if token[1] is not None]
            return sorted((name, spec, conv or '') for _, name, spec, conv in tokens)
        return fields(source) == fields(target)
    except ValueError:
        return False


class Languages:
    def __init__(self, system_languages=None, directories=None):
        self.system = system_preferences() if system_languages is None else list(system_languages)
        if directories is None:
            data = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)
            directories = [Path(__file__).resolve().parent / 'converter_locales']
            if data:
                directories.append(Path(data) / 'video-converter' / 'locales')
        self.catalogs = {'ru': {}, 'en': {}}
        for directory in directories:
            for file in sorted(Path(directory).glob('*.json')):
                name = locale_key(file.stem)
                if not name or name == 'ru':
                    continue
                try:
                    mapping = json.loads(file.read_text(encoding='utf-8'))
                except (OSError, UnicodeError, ValueError):
                    continue
                if isinstance(mapping, dict):
                    clean = {k: v for k, v in mapping.items() if valid_template(k, v)}
                    if clean:
                        self.catalogs.setdefault(name, {}).update(clean)
        self.available = sorted(self.catalogs, key=lambda x: (x not in {'en', 'ru'}, x))
        self.options = {'system', *self.available}

    def candidates(self, value):
        parts = locale_key(value).split('_')
        for count in range(len(parts), 0, -1):
            candidate = '_'.join(parts[:count])
            if candidate in self.catalogs:
                yield candidate

    def resolve(self, choice):
        requested = self.system if choice == 'system' else [choice]
        return next((code for value in requested for code in self.candidates(value)), 'en')

    def text(self, message, *args, language=None):
        language = language or self.resolve('system')
        translated = message
        for code in (*self.candidates(language), 'en'):
            if code == 'ru':
                break
            if message in self.catalogs[code]:
                translated = self.catalogs[code][message]
                break
        return translated.format(*args) if args else translated
