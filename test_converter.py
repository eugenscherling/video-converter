import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QSettings
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from converter import CutEditor, FFMPEG, FFPROBE, STYLE, Window, build_cut_select
from converter_i18n import Languages


class ConverterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyleSheet(STYLE)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = QSettings(str(Path(self.temp.name, 'settings.ini')), QSettings.Format.IniFormat)
        self.window = Window(settings=self.settings, system_languages=['ru-RU'])
        self.addCleanup(self.close_window)

    def test_interface_switch_preserves_queue_and_is_saved(self):
        source = Path(self.temp.name, 'file.mp4')
        source.touch()
        self.window.add_paths([str(source)])
        self.window.width.setValue(720)
        self.window.list.setCurrentRow(0)
        self.assertEqual(self.window.windowTitle(), 'Конвертер видео')
        self.window.language_picker.setCurrentIndex(self.window.language_picker.findData('en'))
        self.assertEqual(self.window.windowTitle(), 'Video Converter')
        self.assertEqual(self.window.buttons['start'].text(), 'Start')
        self.assertEqual(self.window.list.currentItem().text(), 'Queued  ·  file.mp4')
        self.assertEqual(self.window.width.value(), 720)
        self.assertEqual(self.window.count.text(), 'Waiting: 1')
        other = Window(settings=self.settings, system_languages=['ru-RU'])
        self.addCleanup(other.close)
        self.assertEqual(other.windowTitle(), 'Video Converter')
        self.window.language_picker.setCurrentIndex(self.window.language_picker.findData('system'))
        self.assertEqual(self.window.windowTitle(), 'Конвертер видео')

    def test_system_prefers_supported_language_before_falling_back_to_english(self):
        self.assertEqual(Languages(['zz-ZZ', 'de_AT.UTF-8']).resolve('system'), 'de')
        self.assertEqual(Languages(['zz-ZZ']).resolve('system'), 'en')

    def test_additional_language_catalog_in_system_selection(self):
        directory = Path(self.temp.name)
        (directory / 'it.json').write_text(json.dumps({
            'Конвертер видео': 'Convertitore video',
            'Ожидают: {0}': 'In attesa: {0.__class__}',
        }), encoding='utf-8')
        locales = Path(__file__).parent / 'converter_locales'
        languages = Languages(['it-CH'], [locales, directory])
        self.assertIn('it', languages.available)
        self.assertEqual(languages.text('Конвертер видео'), 'Convertitore video')
        self.assertEqual(languages.text('Ожидают: {0}', 7), 'Waiting: 7')

    def test_all_bundled_languages_translate_interface_and_format_messages(self):
        expected = {'en': 'Video Converter', 'de': 'Videokonverter', 'es': 'Convertidor de vídeo',
                    'fr': 'Convertisseur vidéo', 'uk': 'Конвертер відео', 'ru': 'Конвертер видео'}
        languages = self.window.languages
        for language, title in expected.items():
            with self.subTest(language=language):
                self.window.language_picker.setCurrentIndex(self.window.language_picker.findData(language))
                self.assertEqual(self.window.windowTitle(), title)
                self.assertEqual(self.window.deinterlace.currentData(), 'auto')
                if language != 'ru':
                    self.assertEqual(set(languages.catalogs[language]), set(languages.catalogs['en']))
                    self.assertIn('42', languages.text('Ожидают: {0}', 42, language=language))

    def close_window(self):
        self.window.stop()
        if self.window.worker:
            self.window.worker.wait(10000)
        self.app.processEvents()
        self.window.close()

    def clip(self, name):
        path = Path(self.temp.name, name)
        subprocess.run([FFMPEG, '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc2=s=160x96:r=24:d=1', '-c:v', 'libx264', str(path)],
                       check=True, timeout=10)
        return path

    def idle(self):
        for _ in range(500):
            if self.window.worker is None:
                return
            QTest.qWait(20)
        self.fail('converter did not become idle')

    def output(self, source):
        return source.with_name(source.stem + '_conv.mp4')

    def dimensions(self, source):
        return subprocess.check_output([FFPROBE, '-v', 'error', '-select_streams', 'v:0',
                                        '-show_entries', 'stream=width,height', '-of', 'csv=p=0:s=x',
                                        str(self.output(source))], text=True, timeout=10).strip()

    def test_video_added_during_encoding_runs_after_current_file(self):
        first, second = self.clip('first.mp4'), self.clip('second.mp4')
        self.window.h264.setChecked(True)
        self.window.add_paths([str(first)])
        self.window.start()
        self.assertIsNotNone(self.window.worker)
        self.window.add_paths([str(second), str(second)])
        self.idle()
        self.assertEqual(self.dimensions(first), '160x96')
        self.assertTrue(self.output(second).exists(), 'late arrival was left unconverted')
        self.assertEqual(self.dimensions(second), '160x96')
        self.assertTrue(self.output(second).stat().st_mode & 0o004,
                        'local DLNA media service cannot read the converted video')
        log = self.window.log.toPlainText()
        self.assertLess(log.index('=== first.mp4 ==='), log.index('=== second.mp4 ==='))
        self.assertEqual(log.count('=== second.mp4 ==='), 1)

    def test_live_log_follows_latest_ffmpeg_output_even_after_clicking_above(self):
        source = self.clip('journal.mp4')
        self.window.show()
        self.app.processEvents()
        log = self.window.log
        old_text = ''.join(f'Журнал: строка {i}\n' for i in range(60))
        log.setPlainText(old_text)
        log.verticalScrollBar().setValue(0)
        self.window.h264.setChecked(True)
        self.window.add_paths([str(source)])
        self.window.start()
        self.idle()
        self.assertTrue(log.toPlainText().startswith(old_text))
        self.assertIn('Готово:', log.toPlainText().splitlines()[-1])
        scrollbar = log.verticalScrollBar()
        self.assertGreater(scrollbar.maximum(), 0)
        self.assertEqual(scrollbar.value(), scrollbar.maximum())

    def test_log_autoscroll_can_be_disabled_and_reenabled(self):
        self.window.show()
        self.app.processEvents()
        log = self.window.log
        scrollbar = log.verticalScrollBar()
        self.window.follow_log.setChecked(False)
        self.window.append_log('Запись\n' * 60)
        self.assertGreater(scrollbar.maximum(), 0)
        self.assertEqual(scrollbar.value(), 0)
        self.window.follow_log.setChecked(True)
        self.assertEqual(scrollbar.value(), scrollbar.maximum())

    def test_interlaced_clip_deinterlaces_in_auto_and_smooth_doubles_frame_rate(self):
        source = Path(self.temp.name, 'interlaced.mp4')
        subprocess.run([FFMPEG, '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc2=s=160x96:r=50:d=1', '-vf', 'tinterlace=interleave_top',
                        '-flags', '+ilme+ildct', '-c:v', 'libx264', str(source)],
                       check=True, timeout=10)
        self.window.h264.setChecked(True)
        for mode, fps, field in [('off', '25/1', None), ('auto', '25/1', 'progressive'),
                                 ('force', '25/1', 'progressive'), ('smooth', '50/1', 'progressive')]:
            with self.subTest(mode=mode):
                self.window.clear()
                self.window.deinterlace.setCurrentIndex(self.window.deinterlace.findData(mode))
                self.window.add_paths([str(source)])
                self.window.start()
                self.idle()
                probe = subprocess.check_output([FFPROBE, '-v', 'error', '-select_streams', 'v:0',
                                                 '-show_entries', 'stream=r_frame_rate,field_order',
                                                 '-of', 'default=nw=1', str(self.output(source))],
                                                text=True, timeout=10)
                self.assertIn(f'r_frame_rate={fps}', probe)
                if field:
                    self.assertIn(f'field_order={field}', probe)

    def test_deinterlace_preview_graph_produces_both_halves(self):
        from converter import deinterlace_preview_graph

        raw = subprocess.check_output([FFMPEG, '-v', 'error', '-f', 'lavfi', '-i',
                                       'testsrc2=s=160x96:r=50:d=1,tinterlace=interleave_top',
                                       '-vf', deinterlace_preview_graph('smooth'), '-frames:v', '1',
                                       '-f', 'rawvideo', '-pix_fmt', 'gray', '-'], timeout=10)
        self.assertEqual(len(raw), 320 * 96)
        self.assertNotEqual(b''.join(raw[i:i + 160] for i in range(0, len(raw), 320)),
                            b''.join(raw[i + 160:i + 320] for i in range(0, len(raw), 320)))

    def test_toolbar_buttons_share_top_edge_height_and_left_alignment(self):
        self.window.show()
        self.app.processEvents()
        buttons = list(self.window.buttons.values())
        self.assertEqual(len(buttons), 7)
        self.assertEqual(len({(b.y(), b.height()) for b in buttons}), 1)
        ordered = sorted(buttons, key=lambda b: b.x())
        gaps = [b.x() - a.geometry().right() - 1 for a, b in zip(ordered, ordered[1:])]
        self.assertEqual(len(set(gaps)), 1, gaps)

    def test_aspect_ratio_selector_defaults_to_16_9_and_updates_output_height(self):
        self.assertEqual(self.window.aspect_ratio.currentData(), (16, 9))
        self.window.aspect_ratio.setCurrentIndex(self.window.aspect_ratio.findText('4:3'))
        self.assertEqual(self.window.width.value(), 1920)
        self.assertEqual(self.window.height.value(), 1440)
        self.assertTrue(self.window.resize_box.isChecked())
        self.assertFalse(self.window.aspect.isChecked())

    def test_aspect_ratio_selector_applies_selected_ratio_to_encoded_video(self):
        source = self.clip('ratio.mp4')
        self.window.h264.setChecked(True)
        self.window.aspect_ratio.setCurrentIndex(self.window.aspect_ratio.findText('4:3'))
        self.window.add_paths([str(source)])
        self.window.start()
        self.idle()
        self.assertEqual(self.dimensions(source), '1920x1440')

    def test_cut_editor_navigates_frames_and_marks_unwanted_ranges(self):
        source = self.clip('editor.mp4')
        editor = CutEditor(str(source), [])
        self.addCleanup(editor.close)
        editor.go_frame(12)
        self.assertEqual(editor.position.value(), 12)
        editor.set_in()
        editor.go_frame(20)
        editor.set_out()
        self.assertAlmostEqual(editor.cuts[0][0], 0.5)
        self.assertAlmostEqual(editor.cuts[0][1], 20 / editor.fps)
        self.assertEqual(editor.cuts_list.count(), 1)
        editor.cuts_list.setCurrentRow(0)
        editor.remove_cut()
        self.assertEqual(editor.cuts, [])

    def test_cut_expression_excludes_selected_time_ranges(self):
        self.assertEqual(build_cut_select([(5, 8), (1, 2)]), 'not(between(t\\,1.000000\\,2.000000)+between(t\\,5.000000\\,8.000000))')
        self.assertIsNone(build_cut_select([]))

    def test_editor_cut_ranges_are_removed_from_encoded_output(self):
        source = Path(self.temp.name, 'cut.mp4')
        subprocess.run([FFMPEG, '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc2=s=160x96:r=24:d=3', '-c:v', 'libx264', str(source)],
                       check=True, timeout=10)
        self.window.h264.setChecked(True)
        self.window.add_paths([str(source)])
        self.window.cuts_by_path[os.path.realpath(source)] = [(0.5, 1.0), (2.0, 2.5)]
        self.window.start()
        self.idle()
        duration = float(subprocess.check_output([FFPROBE, '-v', 'error', '-show_entries',
                            'format=duration', '-of', 'default=nw=1:nk=1', str(self.output(source))], text=True))
        self.assertAlmostEqual(duration, 2.0, delta=0.15)

    def test_resize_controls_activate_resize_and_output_uses_new_dimensions(self):
        first = self.clip('resize.mp4')
        self.window.h264.setChecked(True)
        self.window.width.setValue(192)
        self.window.height.setValue(128)
        self.assertTrue(self.window.resize_box.isChecked())
        self.window.add_paths([str(first)])
        self.window.start()
        self.idle()
        self.assertEqual(self.dimensions(first), '192x128')

    def test_stop_leaves_new_files_pending_until_start_is_pressed(self):
        first, second = self.clip('first.mp4'), self.clip('second.mp4')
        self.window.h264.setChecked(True)
        self.window.add_paths([str(first)])
        self.window.start()
        self.window.add_paths([str(second)])
        self.window.stop()
        self.idle()
        self.assertFalse(self.output(second).exists())
        self.window.start()
        self.idle()
        self.assertEqual(self.dimensions(second), '160x96')


if __name__ == '__main__':
    unittest.main()
