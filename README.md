# klypr

A small local tool for cutting soundboard clips from YouTube links or audio files. It is one Python file and one HTML page, with no packages to install.

## Run it

You need Python 3.9 or newer, with [ffmpeg](https://ffmpeg.org/) and [yt-dlp](https://github.com/yt-dlp/yt-dlp) on your PATH. Built for Windows 11.

```
python klypr.py
```

Your browser opens the page. Press Ctrl+C in the terminal to quit.

## Use it

1. Paste a YouTube link, or drop in an audio file.
2. Drag the handles to pick the start and end. Scroll to zoom, Shift+scroll to move.
3. Press Space to preview, then save the mp3.

Clips go to `Music\Soundboard` unless you change the folder on the page. Existing files are never overwritten.

By default, klypr trims silence from both ends, evens out the volume between clips (-16 LUFS), and adds a 10 ms fade in and 50 ms fade out. You can change all of these on the page.

## Safety

- Listens on 127.0.0.1 only, and rejects requests from other websites.
- The page can only trigger a fixed list of actions.
- Programs are run with argument lists, never through a shell.

## License

[MIT](LICENSE)
