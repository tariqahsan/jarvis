# Jarvis

A talking assistant with a dry British butler's manners. It answers from your markdown notes and shows them as a 3D galaxy. The brain runs on your own computer with Ollama, so there is no API key and nothing to pay.

Built and tested on Windows 11.

## Requirements

- Python 3.13 (the version it was tested with). No extra Python packages are needed.
- [Ollama](https://ollama.com/download), for the free local model
- Google Chrome
- An internet connection, to download the model and to load the 3D library each time the page opens

## Set up

1. Download or clone this repository and open PowerShell in its folder.
2. Download the local model (about 1.9 GB):

   ```powershell
   ollama pull qwen3.5:2b-q4_K_M
   ```

3. Build the galaxy from the notes:

   ```powershell
   python build.py
   ```

4. Start Jarvis:

   ```powershell
   python server.py
   ```

5. Open http://127.0.0.1:4700 in Chrome and click once to turn on the sound.

The page opens straight away. The model loads in the background, and the window says `The brain is warm` when it is ready. Press Ctrl+C in PowerShell to stop Jarvis.

Jarvis asks Ollama to keep the model in memory for 30 minutes after the last question, which uses about 1.6 GB. To change that, edit `KEEP_LOADED` near the top of `server.py` and restart Jarvis.

## Use it

- Type a question, or click the microphone and speak.
- Turn on Hands-free and start with "Jarvis".
- Say "Jarvis, remember that..." to save a new note. It goes in `notes/captures`.
- Press Escape or click Stop to cut an answer short.
- Add `?mute=1` to the address for a tab that never speaks.

Chrome downloads an offline speech pack the first time you use the microphone. Hands-free only works with that pack. Without it, the microphone button still works, but Chrome sends the audio to Google; the status line tells you when that is the case.

If your notes do not cover a general question, Jarvis answers from the model's own knowledge and starts with "Not from your notes, sir". He has no internet access, so he cannot tell you the weather or the news.

## Use your own notes

The included notes describe a made-up coffee business. Replace the `.md` files in `notes`, run `python build.py`, then refresh the page.

Notes you save by voice and the built galaxy are listed in `.gitignore`, so git leaves them out. Your other notes in `notes` are not, so check them before you publish a copy.

## Change his jokes

The butler's remarks and small talk are in `remarks.txt`. Save your changes and they apply from the next answer.

## British voice (optional)

Jarvis uses a British voice if Windows has one, and another English voice if not. To add one, run this in PowerShell as administrator, then restart the computer:

```powershell
Add-WindowsCapability -Online -Name "Language.TextToSpeech~~~en-GB~0.0.1.0"
```

## Check that it works

With Jarvis running, open a second PowerShell window in this folder:

```powershell
python preflight.py
```

It asks one question, and adds a test note that it removes again. The last line should say `0 fail`.

## If something goes wrong

| What you see | What to do |
|---|---|
| `viewer/graph-data.js is missing` | Run `python build.py`, then start Jarvis again. |
| `Cannot use port 4700` | Jarvis is probably already running in another window. If another program uses the port, change `PORT` in `server.py` and use that number in the address. For the check, run `python preflight.py http://127.0.0.1:` followed by the number. |
| `Cannot reach the brain` | Start the Ollama app, then ask again. |
| `The brain refused the request`, with "not found" | Run `ollama pull qwen3.5:2b-q4_K_M`. |
| `The Jarvis server is not responding` | Run `python server.py` again. |
| No stars, and a message about the 3D library | Check the internet connection and reload the page. Questions still work. |
| No sound | Click the page once. Check that the address does not contain `?mute=1` and that Windows has an English voice installed. |
| `microphone blocked` | Allow the microphone in Chrome's address bar. |

## Good to know

- Small local models make mistakes. Check important answers against the note he opens.
- Answers from the notes took about 7 to 8 seconds on an i7-8650U laptop with 16 GB RAM and no graphics card.
- `config.json` needs no real key. Its `api_key` is only a placeholder, because Ollama ignores it.
