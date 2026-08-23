# Housing scraper (Facebook, Kamernet and Vestide)

Collects new listings from Facebook Groups, Kamernet and
Vestide. It can screen Facebook/Kamernet posts with OpenAI
and send matching listings to Telegram.

## Setup

Install Python 3.10+ and Google Chrome, then run:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item config.example.json config.json
```

Edit `config.json` with your own profile and housing preferences. Keep this
file private. For AI screening, set `OPENAI_API_KEY`; for notifications, also
set `TELEGRAM_TOKEN` and `TELEGRAM_CHAT_ID` in your shell environment.

## Run

```powershell
python housing_scraper.py
python process_new_posts.py
```

On the first run, sign in to Facebook in the Chrome window. The session is
kept in the ignored `.chrome-profile` directory. Some sites may ask you to
complete browser verification manually. You can also use
`run_housing_bot.bat` after setup. You can use Windows Tasks to automate triggering.

Run the checks with `python -m unittest discover -v`. Generated listings,
logs, browser profiles, screenshots, secrets and `config.json` are ignored by
Git; confirm with `git status` before sharing.


