# Video Converter / Конвертер видео

A desktop queue for converting videos to MP4 with FFmpeg. It supports H.264 and H.265, optional Intel QSV, resizing, deinterlacing with a side-by-side preview, and cutting selected time ranges.

## Run on Linux

Install Python 3.10+ and a build of FFmpeg that provides `ffmpeg`, `ffprobe`, `libx264`, and `libx265`. `ffplay` is optional and enables the deinterlacing preview. Download the whole repository, then run these commands from its directory:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python converter.py
```

The app ignores duplicate launches. It uses `nice` and `ionice` for video encoding when available. Run the tests with `.venv/bin/python -m unittest -v`; several tests encode and inspect short synthetic clips with FFmpeg.

## Язык интерфейса / Interface language

Use the language selector under the toolbar. Changes take effect immediately without clearing the queue or restarting. The app remembers your choice. **System language** follows your desktop language preferences and uses English when a matching translation is unavailable.

В комплекте: русский, английский, немецкий, французский, испанский и украинский. Режим **«Системный язык»** использует язык рабочего стола, а при отсутствии перевода — английский. Уже записанный журнал и сообщения самого FFmpeg сохраняются как есть.

### Add a translation

Copy `converter_locales/en.json` to `$XDG_DATA_HOME/video-converter/locales/<locale>.json` (default: `~/.local/share/video-converter/locales/`). Name it using a language code, for example `it.json`, or a regional code such as `pt_BR.json`. Keep the Russian keys and placeholders such as `{0}` or `{1:.3f}` intact, and translate the values. Restart the app once to discover a new file. Missing entries use English, and a regional catalog can also inherit its base language. The application does not send files or text to translation services.
