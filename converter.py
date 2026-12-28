#!/usr/bin/env python3
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading

from PySide6.QtCore import (
    QCoreApplication, QLibraryInfo, QLocale, QLockFile, QProcess, QSettings,
    QStandardPaths, Qt, QThread, QTimer, QTranslator, Signal,
)
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QApplication, QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog, QInputDialog,
    QGridLayout, QGroupBox, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMessageBox,
    QMainWindow, QPlainTextEdit, QProgressBar, QPushButton, QRadioButton,
    QSlider, QSpinBox, QVBoxLayout, QWidget,
)

from converter_i18n import Languages

VIDEO_EXTENSIONS = ('.mp4', '.mkv', '.avi', '.mov', '.ts', '.h265', '.hevc')
FFMPEG = shutil.which('ffmpeg') or 'ffmpeg'
FFPROBE = shutil.which('ffprobe') or 'ffprobe'
FFPLAY = shutil.which('ffplay')
DEINTERLACE_MODES = (('auto', 'Авто'), ('force', 'Принудительно'),
                     ('off', 'Выкл.'), ('smooth', 'Плавное движение'))
ASPECT_RATIOS = (((16, 9), '16:9'), ((4, 3), '4:3'), ((1, 1), '1:1'),
                 ((21, 9), '21:9'), ((9, 16), '9:16'))
LOW_PRIORITY = ([p, '-n', '10'] if (p := shutil.which('nice')) else []) + (
    [p, '-c', '3'] if (p := shutil.which('ionice')) else [])
PATH_ROLE = Qt.ItemDataRole.UserRole
STATE_ROLE = int(PATH_ROLE) + 1
STATES = {
    'pending': 'В очереди', 'active': 'Конвертируется',
    'done': 'Готово', 'error': 'Ошибка',
}

STYLE = '''
QWidget { color:#e7edf5; font-size:14px; }
QMainWindow, QWidget#body { background:#151922; }
QGroupBox { border:1px solid #323b4d; border-radius:8px; margin-top:12px; padding:8px; font-weight:600; }
QGroupBox::title { subcontrol-origin:margin; left:12px; padding:0 6px; color:#b5cafa; }
QLabel#hint, QLabel#queueCount { color:#aab8cf; }
QPushButton { background:#263044; border:1px solid #46546c; border-radius:6px; padding:0 12px; font-weight:600; }
QPushButton:hover, QPushButton:focus { background:#34425b; border-color:#8daef5; }
QPushButton#start:enabled { background:#9dbbff; color:#101827; border:1px solid #9dbbff; }
QPushButton#start:hover { background:#bdcfff; }
QPushButton#stop:enabled { background:#492c38; color:#ffe0e8; border:1px solid #8e4c61; }
QPushButton#stop:hover { background:#653748; }
QPushButton:disabled { background:#202633; color:#8692a9; border:1px solid #323b4d; }
QListWidget, QPlainTextEdit, QSpinBox, QComboBox { background:#10141c; border:1px solid #323b4d; border-radius:6px; padding:4px; }
QListWidget::item { padding:5px 8px; }
QListWidget::item:alternate { background:#171d29; }
QListWidget::item:selected { background:#374d78; color:white; }
QComboBox QAbstractItemView { background:#202633; selection-background-color:#374d78; }
QCheckBox, QRadioButton { spacing:7px; }
QCheckBox:disabled, QRadioButton:disabled, QSpinBox:disabled { color:#9aa7bd; }
QProgressBar { background:#10141c; border:1px solid #323b4d; border-radius:5px; text-align:center; min-height:20px; }
QProgressBar::chunk { background:#47669e; border-radius:4px; }
'''


def is_video_file(path):
    return str(path).lower().endswith(VIDEO_EXTENSIONS)


def collect_video_files(paths):
    result, seen = [], set()
    for raw in paths:
        path = os.path.abspath(raw)
        candidates = []
        if os.path.isfile(path) and is_video_file(path):
            candidates = [path]
        elif os.path.isdir(path):
            for root, dirs, files in os.walk(path):
                dirs.sort()
                candidates.extend(os.path.join(root, f) for f in sorted(files) if is_video_file(f))
        for candidate in candidates:
            key = os.path.realpath(candidate)
            if key not in seen:
                seen.add(key)
                result.append(candidate)
    return result


def build_resize_filter(w, h, keep):
    if keep:
        return f'scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2'
    return f'scale={w}:{h}'



def build_cut_select(cuts):
    cuts = sorted((float(a), float(b)) for a, b in cuts if float(b) > float(a) >= 0)
    if not cuts:
        return None
    terms = [f'between(t\\,{a:.6f}\\,{b:.6f})' for a, b in cuts]
    return 'not(' + '+'.join(terms) + ')'


def deinterlace_filter(mode):
    return {
        'auto': 'yadif=mode=send_frame:parity=auto:deint=interlaced',
        'force': 'yadif=mode=send_frame:parity=auto:deint=all',
        'off': None,
        'smooth': 'bwdif=mode=send_field:parity=auto:deint=all',
    }[mode]


def deinterlace_preview_graph(mode):
    treatment = deinterlace_filter(mode) or 'null'
    scale = "scale=w='min(iw,640)':h=-2"
    return (f'split[left][right];[left]{scale}[before];'
            f'[right]{treatment},{scale}[after];[before][after]hstack=inputs=2:shortest=1')


class DropList(QListWidget):
    dropped = Signal(list)

    def __init__(self):
        super().__init__()
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event):
        if any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()
        else:
            event.ignore()

    dragMoveEvent = dragEnterEvent

    def dropEvent(self, event):
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.dropped.emit(paths)
            event.acceptProposedAction()
        else:
            event.ignore()


class CutEditor(QDialog):
    """Frame navigator with persistent cut ranges for one queued source."""
    def __init__(self, path, cuts, parent=None):
        super().__init__(parent)
        self.t = parent.t if parent is not None else Languages().text
        self.path = path
        self.cuts = list(cuts)
        self.fps = self._probe_number(['-select_streams', 'v:0', '-show_entries', 'stream=avg_frame_rate', '-of', 'default=nw=1:nk=1'])
        if not self.fps or '/' in str(self.fps):
            value = str(self.fps or '25/1').split('/')
            self.fps = float(value[0]) / max(float(value[1]), 1)
        self.duration = self._probe_number(['-show_entries', 'format=duration', '-of', 'default=nw=1:nk=1']) or 0
        raw = subprocess.run([FFPROBE, '-v', 'error', '-select_streams', 'v:0', '-skip_frame', 'nokey',
                              '-show_entries', 'frame=best_effort_timestamp_time', '-of', 'csv=p=0', path],
                             capture_output=True, text=True, timeout=30).stdout
        self.keyframes = sorted(float(line.split(',')[0]) for line in raw.splitlines()
                                if line.strip() and line.split(',')[0] not in ('N/A', ''))
        self.setWindowTitle(self.t('Редактор фрагментов — ') + os.path.basename(path))
        self.resize(820, 650)
        layout = QVBoxLayout(self)
        self.preview = QLabel(self.t('Загрузка кадра…'))
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumHeight(360)
        layout.addWidget(self.preview, 1)
        self.position = QSlider(Qt.Orientation.Horizontal)
        self.position.setRange(0, max(0, round(self.duration * self.fps)))
        self.position.valueChanged.connect(self.show_frame)
        layout.addWidget(self.position)
        self.time_label = QLabel()
        layout.addWidget(self.time_label)
        buttons = QHBoxLayout()
        for title, action in [(self.t('В начало'), lambda: self.go_frame(0)), (self.t('← Ключевой'), lambda: self.jump_key(-1)),
                              (self.t('← Кадр'), lambda: self.position.setValue(max(0, self.position.value()-1))),
                              (self.t('Кадр →'), lambda: self.position.setValue(min(self.position.maximum(), self.position.value()+1))),
                              (self.t('Ключевой →'), lambda: self.jump_key(1)), (self.t('В конец'), lambda: self.go_frame(self.position.maximum()))]:
            button = QPushButton(title); button.clicked.connect(action); buttons.addWidget(button)
        layout.addLayout(buttons)
        marks = QHBoxLayout()
        self.mark_in = QPushButton(self.t('Начало фрагмента'))
        self.mark_out = QPushButton(self.t('Конец фрагмента'))
        self.delete_cut = QPushButton(self.t('Удалить выбранный вырез'))
        self.mark_in.clicked.connect(self.set_in)
        self.mark_out.clicked.connect(self.set_out)
        self.delete_cut.clicked.connect(self.remove_cut)
        marks.addWidget(self.mark_in); marks.addWidget(self.mark_out); marks.addWidget(self.delete_cut)
        layout.addLayout(marks)
        self.cuts_list = QListWidget(); layout.addWidget(self.cuts_list)
        done = QPushButton(self.t('Сохранить вырезы и закрыть'))
        done.clicked.connect(self.accept)
        layout.addWidget(done)
        self.in_point = 0.0; self.out_point = None
        self.refresh_cuts()
        self.show_frame(0)

    def _probe_number(self, args):
        try:
            text = subprocess.run([FFPROBE, '-v', 'error', *args, self.path], capture_output=True,
                                  text=True, timeout=10).stdout.strip()
            if '/' in text:
                n, d = text.split('/', 1); return float(n) / float(d)
            return float(text) if text else 0
        except (OSError, ValueError, ZeroDivisionError, subprocess.TimeoutExpired):
            return 0

    def go_frame(self, frame):
        self.position.setValue(frame)

    def show_frame(self, frame):
        import tempfile
        timestamp = frame / max(self.fps, 1)
        with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as image:
            name = image.name
        try:
            subprocess.run([FFMPEG, '-v', 'error', '-y', '-ss', f'{timestamp:.6f}', '-i', self.path,
                            '-frames:v', '1', name], capture_output=True, timeout=10)
            from PySide6.QtGui import QPixmap
            pixmap = QPixmap(name)
            if not pixmap.isNull():
                self.preview.setPixmap(pixmap.scaled(self.preview.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                                     Qt.TransformationMode.SmoothTransformation))
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            try: os.unlink(name)
            except OSError: pass
        self.time_label.setText(self.t('Кадр {0} · {1:.3f} с', frame, timestamp))

    def jump_key(self, direction):
        here = self.position.value() / max(self.fps, 1)
        options = [t for t in self.keyframes if t < here - 1e-6] if direction < 0 else [t for t in self.keyframes if t > here + 1e-6]
        if options:
            t = (max(options) if direction < 0 else min(options))
            self.go_frame(round(t * self.fps))

    def set_in(self):
        self.in_point = self.position.value() / max(self.fps, 1)

    def set_out(self):
        end = self.position.value() / max(self.fps, 1)
        if end > self.in_point:
            self.out_point = end
            self.cuts.append((self.in_point, end))
            self.refresh_cuts()

    def remove_cut(self):
        row = self.cuts_list.currentRow()
        if 0 <= row < len(self.cuts):
            self.cuts.pop(row); self.refresh_cuts()

    def refresh_cuts(self):
        self.cuts_list.clear()
        for a, b in self.cuts:
            self.cuts_list.addItem(self.t('{0:.3f} – {1:.3f} с', a, b))


class Worker(QThread):
    log = Signal(str)
    progress = Signal(int)

    def __init__(self, path, output, settings, translate=None):
        super().__init__()
        self.t = translate if translate is not None else Languages().text
        self.path, self.output, self.settings = path, output, settings.copy()
        self.outcome = 'error'
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._proc = None

    def stop(self):
        with self._lock:
            self._cancel.set()
            if self._proc and self._proc.poll() is None:
                try:
                    self._proc.kill()
                except ProcessLookupError:
                    pass

    def probe(self, args):
        if self._cancel.is_set():
            return ''
        try:
            return subprocess.run([FFPROBE, '-v', 'error', *args], capture_output=True,
                                  text=True, timeout=8).stdout
        except (OSError, subprocess.TimeoutExpired) as error:
            self.log.emit(f'ffprobe: {error}\n')
            return ''

    def info(self, path):
        out = self.probe(['-select_streams', 'v:0', '-show_entries',
                          'stream=width,height,field_order', '-of', 'default=nw=1', path])
        data = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
        return int(data.get('width', 0)), int(data.get('height', 0)), data.get('field_order', 'unknown').lower()

    def encode(self, target, hw, duration, filters):
        s = self.settings
        codec = ('hevc_qsv' if s['codec'] == 'h265' else 'h264_qsv') if hw else (
            'libx265' if s['codec'] == 'h265' else 'libx264')
        vf = filters + (['format=nv12'] if hw else [])
        cmd = LOW_PRIORITY + [FFMPEG, '-hide_banner', '-nostdin', '-i', self.path]
        cut_expr = build_cut_select(s.get('cuts', []))
        if cut_expr:
            graph = f'[0:v]select={cut_expr},setpts=N/FRAME_RATE/TB'
            graph += (',' + ','.join(vf)) if vf else ''
            graph += '[vout]'
            audio_streams = subprocess.run([FFPROBE, '-v', 'error', '-select_streams', 'a:0', '-show_entries', 'stream=index', '-of', 'csv=p=0', self.path], capture_output=True, text=True, timeout=10).stdout.strip()
            if audio_streams and s['audio']:
                graph += f';[0:a]aselect={cut_expr},asetpts=N/SR/TB[aout]'
                cmd += ['-filter_complex', graph, '-map', '[vout]', '-map', '[aout]', '-c:a', 'aac']
            else:
                cmd += ['-filter_complex', graph, '-map', '[vout]']
        else:
            if vf:
                cmd += ['-vf', ','.join(vf)]
        cmd += ['-c:v', codec, '-global_quality' if hw else '-crf', str(s['quality']), '-preset', 'medium']
        if not cut_expr:
            cmd += ['-c:a', 'copy'] if s['audio'] else ['-an']
        elif not s['audio']:
            cmd += ['-an']
        cmd += ['-sn', '-y', target]
        self.log.emit(self.t('Кодек: {0}\n', codec))
        with self._lock:
            if self._cancel.is_set():
                return False
            proc = self._proc = subprocess.Popen(cmd, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                                text=True, errors='replace', bufsize=1)
        try:
            with proc:
                for line in proc.stderr:
                    self.log.emit(line)
                    match = re.search(r'time=(\d+):(\d+):(\d+\.?\d*)', line)
                    if match and duration:
                        seconds = int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])
                        self.progress.emit(min(99, int(seconds / duration * 100)))
                return proc.wait() == 0
        finally:
            with self._lock:
                self._proc = None

    def run(self):
        staging = None
        try:
            self.log.emit(f'\n=== {os.path.basename(self.path)} ===\n')
            if self._cancel.is_set():
                return
            if not os.access(self.path, os.R_OK):
                raise OSError(self.t('Не удалось прочитать: {0}', self.path))
            duration = float(self.probe(['-show_entries', 'format=duration', '-of',
                                         'default=nw=1:nk=1', self.path]).strip().replace('N/A', '') or 0)
            width, height, field = self.info(self.path)
            s = self.settings
            mode = s.get('deinterlace', 'auto')
            treatment = deinterlace_filter(mode)
            filters = [treatment] if treatment else []
            self.log.emit(self.t('Гребёнка: {0}; развёртка источника: {1}\n', self.t(dict(DEINTERLACE_MODES)[mode]), field))
            if s['resize']:
                filters.append(build_resize_filter(s['width'], s['height'], s['aspect']))
            if s['enhance']:
                filters.append('nlmeans=s=3:r=7,unsharp=5:5:1.2:5:5:0.6')
            if self._cancel.is_set():
                return
            self.log.emit(self.t('Исходное разрешение: {0}×{1}\n', width, height))
            staging = tempfile.TemporaryDirectory(prefix='.video-converter-', dir=os.path.dirname(self.output))
            target = os.path.join(staging.name, 'result.mp4')
            ok = self.encode(target, s['hw'], duration, filters)
            if not ok and s['hw'] and not self._cancel.is_set():
                self.log.emit(self.t('Intel QSV не сработал. Повтор текущего файла на CPU.\n'))
                self.progress.emit(0)
                ok = self.encode(target, False, duration, filters)
            if not ok or self._cancel.is_set():
                return
            width, height, _ = self.info(target)
            if self._cancel.is_set():
                return
            if not width or not height or (s['resize'] and (width, height) != (s['width'], s['height'])):
                raise ValueError(self.t('Некорректное разрешение результата: {0}×{1}', width, height))
            with self._lock:
                if self._cancel.is_set():
                    return
                os.replace(target, self.output)
                self.outcome = 'done'
            self.progress.emit(100)
            self.log.emit(self.t('Готово: {0} ({1}×{2})\n', self.output, width, height))
        except (OSError, ValueError) as error:
            self.log.emit(self.t('Ошибка: {0}\n', error))
        finally:
            if staging:
                try:
                    staging.cleanup()
                except OSError as error:
                    self.log.emit(self.t('Не удалось очистить временный каталог: {0}\n', error))
            if self._cancel.is_set() and self.outcome != 'done':
                self.outcome = 'pending'


class Window(QMainWindow):
    def __init__(self, settings=None, system_languages=None):
        super().__init__()
        self.preferences = settings if settings is not None else QSettings('VideoConverter', 'VideoConverter')
        self.languages = Languages(system_languages)
        self.language_choice = self.preferences.value('interface/language', 'system', type=str)
        if self.language_choice not in self.languages.options:
            self.language_choice = 'system'
        self.language = self.languages.resolve(self.language_choice)
        self._text_bindings = []
        self._status_message = ('Добавьте видео и нажмите «Запустить».', ())
        self._qt_translator = QTranslator(self)
        self.localize(self.setWindowTitle, 'Конвертер видео')
        self.resize(1060, 780)
        self.worker = None
        self.active_item = None
        self.batch_settings = None
        self.cuts_by_path = {}
        self.pausing = False
        self.closing = False
        self.preview = QProcess(self)
        self.preview.readyReadStandardError.connect(self.read_preview_log)
        self.preview.stateChanged.connect(self.update_controls)
        self.preview.errorOccurred.connect(self.preview_error)
        self.build()
        self.apply_language(persist=False)

    def t(self, message, *args):
        return self.languages.text(message, *args, language=self.language)

    def localize(self, setter, message):
        self._text_bindings.append((setter, message))
        setter(self.t(message))

    def localized(self, widget, message):
        setter = widget.setTitle if isinstance(widget, QGroupBox) else widget.setText
        self.localize(setter, message)
        return widget

    def set_status(self, message, *args):
        self._status_message = (message, args)
        self.status.setText(self.t(message, *args))

    def apply_language(self, _index=None, *, persist=True):
        self.language_choice = self.language_picker.currentData()
        self.language = self.languages.resolve(self.language_choice)
        if persist:
            self.preferences.setValue('interface/language', self.language_choice)
        QCoreApplication.removeTranslator(self._qt_translator)
        locale = QLocale(self.language)
        if self.language != 'en' and self._qt_translator.load(
                locale, 'qtbase', '_', QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
            QCoreApplication.installTranslator(self._qt_translator)
        self.setLayoutDirection(locale.textDirection())
        for setter, message in self._text_bindings:
            setter(self.t(message))
        self.language_picker.setItemText(0, self.t('Системный язык'))
        for index, (_, title) in enumerate(DEINTERLACE_MODES):
            self.deinterlace.setItemText(index, self.t(title))
        for item in self.items():
            self.set_state(item, item.data(STATE_ROLE))
        self.set_status(self._status_message[0], *self._status_message[1])
        self.update_controls()

    def build(self):
        body = QWidget()
        body.setObjectName('body')
        self.setCentralWidget(body)
        root = QVBoxLayout(body)
        root.setContentsMargins(18, 14, 18, 16)
        root.setSpacing(10)
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.buttons = {}
        for key, text, slot in (
            ('add', 'Добавить файлы', self.add_files), ('folder', 'Добавить папку', self.add_folder),
            ('remove', 'Убрать выбранные', self.remove_selected), ('edit', 'Редактор фрагментов', self.open_editor), ('clear', 'Очистить список', self.clear),
            ('start', 'Запустить', self.start), ('stop', 'Остановить', self.stop),
        ):
            button = self.localized(QPushButton(), text)
            button.setObjectName(key)
            button.setFixedHeight(38)
            button.clicked.connect(slot)
            self.buttons[key] = button
            bar.addWidget(button)
        bar.addStretch()
        root.addLayout(bar)
        language_row = QHBoxLayout()
        language_label = self.localized(QLabel(), 'Язык интерфейса')
        self.language_picker = QComboBox()
        self.language_picker.addItem('', 'system')
        for code in self.languages.available:
            locale = QLocale(code)
            name = locale.nativeLanguageName() or code
            if '_' in code and locale.nativeTerritoryName():
                name += f' ({locale.nativeTerritoryName()})'
            self.language_picker.addItem(name, code)
        self.language_picker.setCurrentIndex(self.language_picker.findData(self.language_choice))
        self.language_picker.currentIndexChanged.connect(self.apply_language)
        language_label.setBuddy(self.language_picker)
        language_row.addWidget(language_label)
        language_row.addWidget(self.language_picker)
        language_row.addStretch()
        root.addLayout(language_row)

        self.settings_box = self.localized(QGroupBox(), 'Настройки конвертации')
        grid = QGridLayout(self.settings_box)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)
        self.h265, self.h264 = QRadioButton('H.265 / HEVC'), QRadioButton('H.264')
        self.h265.setChecked(True)
        self.codec_group = QButtonGroup(self)
        self.codec_group.addButton(self.h265)
        self.codec_group.addButton(self.h264)
        self.hw = QCheckBox('Intel QSV')
        self.audio = self.localized(QCheckBox(), 'Копировать аудио')
        self.enhance = self.localized(QCheckBox(), 'Улучшать изображение')
        self.remove_box = self.localized(QCheckBox(), 'Убирать готовые из списка')
        self.resize_box = self.localized(QCheckBox(), 'Менять размер')
        self.aspect = self.localized(QCheckBox(), 'Сохранять пропорции')
        self.aspect.setChecked(True)
        self.width, self.height = QSpinBox(), QSpinBox()
        for spin, value in ((self.width, 1920), (self.height, 1080)):
            spin.setRange(16, 16384)
            spin.setValue(value)
            spin.setFixedWidth(85)
            spin.valueChanged.connect(lambda _: self.resize_box.setChecked(True))
        size = QHBoxLayout()
        for widget in (self.width, QLabel('×'), self.height):
            size.addWidget(widget)
        size.addStretch()
        self.quality = QSlider(Qt.Orientation.Horizontal)
        self.quality.setRange(18, 32)
        self.quality.setValue(20)
        self.quality_value = QLabel('20')
        self.quality_value.setFixedWidth(28)
        self.quality.valueChanged.connect(lambda value: self.quality_value.setText(str(value)))
        quality = QHBoxLayout()
        quality.addWidget(self.quality)
        quality.addWidget(self.quality_value)
        for row, widgets in enumerate((
            (self.localized(QLabel(), 'Кодек'), self.h265, self.h264, self.hw),
            (self.localized(QLabel(), 'Параметры'), self.audio, self.enhance, self.remove_box),
            (self.localized(QLabel(), 'Разрешение'), self.resize_box, size, self.aspect),
            (self.localized(QLabel(), 'Качество'), self.localized(QLabel(), 'Меньше = выше качество'), quality),
        )):
            for col, widget in enumerate(widgets):
                if isinstance(widget, QHBoxLayout):
                    grid.addLayout(widget, row, col, 1, 2 if row == 3 else 1)
                else:
                    grid.addWidget(widget, row, col)
        self.deinterlace = QComboBox()
        for mode, title in DEINTERLACE_MODES:
            self.deinterlace.addItem(title, mode)
        self.localize(self.deinterlace.setToolTip, 'Авто — по меткам кадров. Принудительно — для гребёнки без меток. Плавное движение — один кадр из каждого поля ТВ-записи.')
        deinterlace_label = self.localized(QLabel(), 'Убрать гребёнку')
        deinterlace_label.setBuddy(self.deinterlace)
        grid.addWidget(deinterlace_label, 4, 0)
        grid.addWidget(self.deinterlace, 4, 1)
        self.aspect_ratio = QComboBox()
        for ratio, label in ASPECT_RATIOS:
            self.aspect_ratio.addItem(label, ratio)
        self.aspect_ratio.setCurrentIndex(0)
        self.aspect_ratio.currentIndexChanged.connect(self.apply_aspect_ratio)
        ratio_label = self.localized(QLabel(), 'Соотношение сторон')
        ratio_label.setBuddy(self.aspect_ratio)
        grid.addWidget(ratio_label, 5, 0)
        grid.addWidget(self.aspect_ratio, 5, 1)
        self.localize(self.aspect_ratio.setToolTip, 'Выбор формата задаёт ширину и высоту результата и включает изменение размера.')
        self.preview_button = self.localized(QPushButton(), 'Сравнить до / после')
        self.preview_button.setFixedHeight(38)
        self.preview_button.clicked.connect(self.start_preview)
        self.localize(self.preview_button.setToolTip, 'Выберите один ролик в очереди. Сравнение покажет только обработку гребёнки.' if FFPLAY else 'Для предпросмотра нужен ffplay.')
        grid.addWidget(self.preview_button, 4, 2, alignment=Qt.AlignmentFlag.AlignLeft)
        grid.setColumnStretch(3, 1)
        root.addWidget(self.settings_box)

        queue_box = self.localized(QGroupBox(), 'Очередь')
        queue = QVBoxLayout(queue_box)
        info = QHBoxLayout()
        hint = self.localized(QLabel(), 'Перетащите сюда видео или папку. Добавлять файлы можно и во время конвертации.')
        hint.setWordWrap(True)
        hint.setObjectName('hint')
        self.count = QLabel()
        self.count.setObjectName('queueCount')
        info.addWidget(hint, 1)
        info.addWidget(self.count)
        queue.addLayout(info)
        self.list = DropList()
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.setAlternatingRowColors(True)
        self.list.dropped.connect(self.add_paths)
        self.list.itemSelectionChanged.connect(self.update_controls)
        queue.addWidget(self.list)
        root.addWidget(queue_box, 1)

        self.status = QLabel()
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self.progress = QProgressBar()
        root.addWidget(self.progress)
        journal = self.localized(QGroupBox(), 'Журнал')
        journal_layout = QVBoxLayout(journal)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(4000)
        self.log.setMaximumHeight(132)
        self.follow_log = self.localized(QCheckBox(), 'Автопрокрутка журнала')
        self.follow_log.setChecked(True)
        self.follow_log.toggled.connect(self.scroll_log_to_end)
        journal_layout.addWidget(self.follow_log)
        journal_layout.addWidget(self.log)
        root.addWidget(journal)

    def apply_aspect_ratio(self, _index):
        ratio = self.aspect_ratio.currentData()
        if not ratio:
            return
        width = self.width.value()
        height = max(16, round(width * ratio[1] / ratio[0] / 2) * 2)
        self.height.setValue(height)
        self.aspect.setChecked(False)
        self.resize_box.setChecked(True)

    def scroll_log_to_end(self, enabled=True):
        if enabled:
            scrollbar = self.log.verticalScrollBar()
            scrollbar.setValue(scrollbar.maximum())

    def append_log(self, text):
        cursor = QTextCursor(self.log.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(text)
        self.scroll_log_to_end(self.follow_log.isChecked())

    def items(self):
        return [self.list.item(i) for i in range(self.list.count())]

    def set_state(self, item, state):
        path = item.data(PATH_ROLE)
        item.setData(STATE_ROLE, state)
        item.setText(f'{self.t(STATES[state])}  ·  {os.path.basename(path)}')
        item.setToolTip(path)

    def update_controls(self):
        items = self.items()
        pending = sum(item.data(STATE_ROLE) == 'pending' for item in items)
        self.count.setText(self.t('Ожидают: {0}', pending))
        preview_idle = self.preview.state() == QProcess.ProcessState.NotRunning
        self.preview_button.setEnabled(bool(FFPLAY) and self.worker is None and preview_idle
                                       and len(self.list.selectedItems()) == 1)
        self.buttons['start'].setEnabled(self.worker is None and preview_idle and any(
            item.data(STATE_ROLE) in ('pending', 'error') for item in items))
        self.buttons['stop'].setEnabled(self.worker is not None and not self.pausing)
        self.buttons['remove'].setEnabled(any(item is not self.active_item for item in self.list.selectedItems()))
        self.buttons['edit'].setEnabled(self.worker is None and len(self.list.selectedItems()) == 1)
        self.buttons['clear'].setEnabled(any(item is not self.active_item for item in items))
        self.settings_box.setEnabled(self.worker is None)

    def start_preview(self):
        selected = self.list.selectedItems()
        if not self.preview_button.isEnabled() or len(selected) != 1:
            return
        seconds, ok = QInputDialog.getInt(self, self.t('Сравнение до / после'),
                                          self.t('Начать с секунды (показывается до 8 секунд):'), 0, 0, 86400)
        if not ok:
            return
        mode = self.deinterlace.currentData()
        path = selected[0].data(PATH_ROLE)
        command = LOW_PRIORITY + [FFPLAY, '-hide_banner', '-loglevel', 'error', '-autoexit',
                                  '-an', '-sn', '-ss', str(seconds), '-t', '8',
                                  '-vf', deinterlace_preview_graph(mode), '-x', '1000',
                                  '-window_title', self.t('До (слева) / После (справа)'), '-i', path]
        self.preview.start(command[0], command[1:])

    def read_preview_log(self):
        text = bytes(self.preview.readAllStandardError()).decode(errors='replace')
        text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text)
        if text.strip():
            self.append_log(self.t('Предпросмотр: {0}', text))

    def preview_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self.append_log(self.t('Предпросмотр: {0}\n', self.preview.errorString()))

    def open_editor(self):
        selected = self.list.selectedItems()
        if len(selected) != 1 or self.worker is not None:
            return
        path = selected[0].data(PATH_ROLE)
        editor = CutEditor(path, self.cuts_by_path.get(os.path.realpath(path), []), self)
        if editor.exec() == QDialog.DialogCode.Accepted:
            self.cuts_by_path[os.path.realpath(path)] = editor.cuts

    def add_paths(self, paths):
        seen = {os.path.realpath(item.data(PATH_ROLE)) for item in self.items()}
        for path in collect_video_files(paths):
            if os.path.realpath(path) not in seen:
                item = QListWidgetItem()
                item.setData(PATH_ROLE, path)
                self.set_state(item, 'pending')
                self.list.addItem(item)
                seen.add(os.path.realpath(path))
        self.update_controls()

    def add_files(self):
        pattern = ' '.join('*' + ext for ext in VIDEO_EXTENSIONS)
        self.add_paths(QFileDialog.getOpenFileNames(self, self.t('Выберите видео'), '',
                                                    self.t('Видео ({0});;Все файлы (*)', pattern),
                                                    options=QFileDialog.Option.DontUseNativeDialog)[0])

    def add_folder(self):
        path = QFileDialog.getExistingDirectory(
            self, self.t('Выберите папку'),
            options=QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontUseNativeDialog,
        )
        if path:
            self.add_paths([path])

    def remove_items(self, items):
        for item in items:
            if item is not self.active_item:
                self.list.takeItem(self.list.row(item))
        self.update_controls()

    def remove_selected(self):
        self.remove_items(self.list.selectedItems())

    def clear(self):
        self.remove_items(self.items())

    def start(self):
        if self.worker is not None:
            return
        self.pausing = False
        self.batch_settings = dict(
            codec='h265' if self.h265.isChecked() else 'h264', hw=self.hw.isChecked(),
            quality=self.quality.value(), resize=self.resize_box.isChecked(),
            width=self.width.value(), height=self.height.value(), aspect=self.aspect.isChecked(),
            enhance=self.enhance.isChecked(), audio=self.audio.isChecked(), remove=self.remove_box.isChecked(),
            deinterlace=self.deinterlace.currentData(),
            cuts=[],
        )
        for item in self.items():
            if item.data(STATE_ROLE) == 'error':
                self.set_state(item, 'pending')
        self.start_next()

    def start_next(self):
        item = next((i for i in self.items() if i.data(STATE_ROLE) == 'pending'), None)
        if item is None:
            errors = sum(i.data(STATE_ROLE) == 'error' for i in self.items())
            if errors:
                self.set_status('Очередь обработана. Ошибок: {0}.', errors)
            else:
                self.set_status('Очередь обработана.')
            self.batch_settings = None
            self.update_controls()
            return
        path = item.data(PATH_ROLE)
        stem, ext = os.path.splitext(path)
        output = stem + '_conv.mp4'
        # Distinguish clips with the same stem but different source extensions.
        if any(os.path.splitext(i.data(PATH_ROLE))[0] == stem and i is not item for i in self.items()):
            output = stem + ext + '_conv.mp4'
        self.active_item = item
        self.set_state(item, 'active')
        self.set_status('Конвертируется: {0}', os.path.basename(path))
        self.progress.setValue(0)
        settings = self.batch_settings.copy()
        settings['cuts'] = list(self.cuts_by_path.get(os.path.realpath(path), []))
        # Keep each file's diagnostics in the language selected when it started.
        language = self.language
        languages = self.languages
        self.worker = Worker(path, output, settings,
                             lambda msg, *args: languages.text(msg, *args, language=language))
        self.worker.log.connect(self.append_log)
        self.worker.progress.connect(self.progress.setValue)
        self.worker.finished.connect(self.worker_finished)
        self.update_controls()
        self.worker.start()

    def worker_finished(self):
        worker, item = self.worker, self.active_item
        self.worker, self.active_item = None, None
        self.set_state(item, worker.outcome)
        if worker.outcome == 'done' and self.batch_settings['remove']:
            self.remove_items([item])
        worker.deleteLater()
        if self.pausing:
            self.batch_settings = None
            self.set_status('Остановлено. Ожидающие файлы сохранены в очереди.')
            self.update_controls()
            if self.closing:
                QTimer.singleShot(0, self.close)
        else:
            self.start_next()

    def stop(self):
        if self.worker is not None:
            self.pausing = True
            self.set_status('Остановка…')
            self.update_controls()
            self.worker.stop()

    def closeEvent(self, event):
        if self.worker is not None:
            self.closing = True
            self.stop()
            event.ignore()
        else:
            if self.preview.state() != QProcess.ProcessState.NotRunning:
                self.preview.kill()
                self.preview.waitForFinished(1500)
            super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    runtime = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.RuntimeLocation)
                   or QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation))
    runtime.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(runtime / 'video-converter-qt.lock'))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        return 0
    if not shutil.which(FFMPEG) or not shutil.which(FFPROBE):
        languages = Languages()
        choice = QSettings('VideoConverter', 'VideoConverter').value('interface/language', 'system', type=str)
        language = languages.resolve(choice)
        QMessageBox.critical(None, languages.text('Ошибка запуска', language=language),
                             languages.text('Не найдены FFmpeg и/или FFprobe. Установите их и добавьте в PATH.',
                                            language=language))
        return 1
    app.setStyleSheet(STYLE)
    window = Window()
    window.show()
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
