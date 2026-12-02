# CSV-driven Browser Automation Video Recorder

Records a video of automated browser actions for every row of an input CSV file, using Python and Playwright (sync API, Chromium). While recording, **zoom events** can be marked (F5 or `window.__zoomAt(x, y)`). The video service then renders them into a copy with a Camtasia-style zoom: a smooth zoom-in → hold → zoom-out around the mouse position.

For each row the script:
1. opens DuckDuckGo;
2. glides a visible cursor to the search box and zooms in on it;
3. types `Magento developer in <City>` character by character, then zooms out;
4. clicks the search button;
5. zooms in on the first result, zooms out and clicks it.

The recording is saved as `video/<Company Name>.webm`, and the zoom events as `video/<Company Name>.zoom.json`.

The video service (upload, storage, zoom post-processing in Docker) is in [BrowserTesterTaskServerDocker](https://github.com/Vu1ture1/BrowserTesterTaskServerDocker).

The repository also contains [magento_cart_agent.py](#ai-cart-agent-magento_cart_agentpy), an AI browser agent that adds a product to a shop's cart and captures the checkout form (Internship Task 4).

## Requirements

- Python 3.9 or newer (tested on 3.9.13 and 3.14.7)
- Chromium installed by Playwright

## Setup

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
python -m playwright install chromium
```

Run the scripts with the virtual environment active (the prompt shows `(.venv)`). Otherwise Python fails with `No module named 'playwright'`.

## Usage

```bash
python capture_video.py
```

The script processes every row of `input.csv` and prints the path of each saved video, or `FAILED: <Company Name>` if a row could not be recorded:

```
C:\BrowserTesterTask\video\Acme GmbH.webm
C:\BrowserTesterTask\video\Beta Ltd.webm
```

### Upload and preview

With `--server`, each recorded video is also uploaded to the video service and opened in Chromium's built-in player. Start the service first with `docker compose up -d --build` (see the [server's README](https://github.com/Vu1ture1/BrowserTesterTaskServerDocker)).

```bash
python capture_video.py --server http://127.0.0.1:8000 --view-seconds 10
```

```
C:\BrowserTesterTask\video\Acme GmbH.webm
Uploaded: http://127.0.0.1:8000/media/Acme_GmbH.webm
Zoomed: http://127.0.0.1:8000/media/zoomed/Acme_GmbH.webm
```

If the recording has zoom events, its `.zoom.json` is uploaded with it. The script then waits until the server has rendered the zoomed copy and previews that copy instead of the original.

| Option | Meaning |
|---|---|
| `--server URL` | Upload each recorded video to this service and preview it. Without it, videos are only recorded. |
| `--view-seconds N` | How long each preview stays open: `N > 0` closes the browser after N seconds, `0` waits until you press Enter. Default: `10`. |

If an upload, zoom processing or preview fails, the script prints `UPLOAD FAILED: ...`, `ZOOM FAILED: ...` or `PREVIEW FAILED: ...` and continues with the next row. `requests` is imported only when `--server` is used, so plain recording works without it.

## Zoom events

Zoom is a **post effect**. The browser records the normal full-size video, and only the zoom points are written down; the server (or `apply_zoom.py`) renders the zoom afterwards.

### Marking a zoom

- **F5** in the recorded browser window toggles the zoom at the current mouse position: the first press marks the start of the zoom-in, the second the start of the zoom-out. The page is **not** reloaded.
- **`window.__zoomAt(x, y)`** does the same toggle from the automation scenario (automation does not press F5). In Python: `zoom_at_cursor(page)` calls it at the scripted cursor position.
- An on-screen indicator shows the state:
  - zoom-in: a green ring closes in on the point, and the cursor keeps a green outline while zoomed;
  - zoom-out: a red ring expands.

The zoom state is kept in Python (`context.expose_binding`), so it survives navigation. For example, the first F5 on the results page and the second on the opened site form one pair.

### Sidecar file

When at least one event was marked, `video/<Company Name>.zoom.json` is written next to the video. Without events no file is written, and a stale one from a previous recording is removed.

```json
{
  "viewport": {"width": 1280, "height": 720},
  "fps": 25,
  "zoom_factor": 2.0,
  "ramp_sec": 0.5,
  "events": [
    {"t": 2.32, "x": 538.5, "y": 59.0, "type": "in"},
    {"t": 6.96, "x": 538.5, "y": 59.0, "type": "out"}
  ]
}
```

- **`x`, `y`**: mouse position in viewport pixels. The recording uses `record_video_size == viewport` (1280×720), so they are also video pixels.
- **`t`**: seconds since the video start. Playwright starts a page's video at its first painted frame, which comes 0.1–0.5 s after the context is created (longer with a visible window). The clock therefore starts right after `new_page()`, once the browser has painted a frame (`requestAnimationFrame`). Measured offset between an event and the video: ≤ 3 frames (0.12 s).
- **`zoom_factor`, `ramp_sec`**: set in `ZOOM_SETTINGS` in `qscript.py`.

### Rendering locally

`apply_zoom.py` is in the server repository. It can render a sidecar without Docker if ffmpeg is installed:

```bash
python path/to/apply_zoom.py --video "video/Acme GmbH.webm"            # -> video/Acme GmbH.zoomed.webm
python path/to/apply_zoom.py --video "video/Acme GmbH.webm" --dry-run  # print the ffmpeg command only
```

## Input format

UTF-8 (with or without BOM), delimiter `;`, field qualifier `"`, with this header row:

```
URL;Company Name;Language;Country;Postcode;City;Street;HouseNo
```

`URL` is the page to open, `City` is used in the search query and `Company Name` becomes the video file name. The other columns are passed to the function as required by its signature but are not used by the sample scenario.

## AI cart agent (magento_cart_agent.py)

For every URL in `urls.txt`, an LLM agent drives a real browser. On each site the agent:
1. finds out what kind of shop and page it landed on;
2. closes cookie banners;
3. adds a product to the cart and verifies it;
4. goes to the checkout's delivery-address form.

The script then checks the cart itself and saves a screenshot of the form. Nothing in the code depends on the site's layout; the agent decides every click.

### Setup

Python **3.11+** is required (browser-use 1.0). The project `.venv` must be created with 3.11 or newer.

```bash
pip install -r requirements.txt          # browser-use==1.0.6, playwright, python-dotenv
python -m playwright install chromium    # or use the installed Chrome/Edge with --channel chrome|msedge
copy .env.example .env                   # then put the DeepSeek key into .env (macOS/Linux: cp)
```

`.env` holds `DEEPSEEK_API_KEY=...`. It is listed in `.gitignore`, so it is never committed.

### Run

```bash
python magento_cart_agent.py --urls urls.txt
python magento_cart_agent.py --preflight-only          # Cloudflare / platform check only, no agent, no tokens
python magento_cart_agent.py --stop-on-success         # stop after the first verified cart
python magento_cart_agent.py --channel msedge --headless
```

`urls.txt` has one URL per line. A bare domain gets `https://`; blank lines and `#` comments are skipped.

### How it works

```
urls.txt ──► for each URL:
  1. Launcher     Playwright launch_persistent_context(temp profile, --remote-debugging-port, --remote-allow-origins=*)
                  + stealth init script, optional proxy / user agent / cookies; waits for /json/version
  2. Preflight    open the URL, record Cloudflare markers (challenge title/elements, 403 from Cloudflare,
                  __cf_bm cookie) and platform markers (Magento, Shopify, Shopware, WooCommerce, JTL).
                  A Cloudflare challenge → status blocked_cloudflare, the agent is not started (no tokens spent)
  3. Agent        Browser-Use Browser(cdp_url=..., keep_alive=True) on the SAME browser,
                  Agent(task, llm='deepseek:deepseek-flash', tools=[verify_magento_cart]):
                  inspect → close overlays → add a product → verify with the tool → checkout form (not filled)
  4. Ground truth the script reads mage-cache-storage itself (never trusts the agent's verdict)
  5. Screenshot   the page whose URL contains checkout/onepage/kasse/cassa → checkout_screenshots/NN_domain.png
  6. results.json one record per URL, rewritten after every URL
```

**Two drivers, one browser.** Playwright starts Chromium with one persistent context and opens a CDP port. Browser-Use attaches to that port, so cookies and `localStorage` are shared between Playwright's pages and the agent's tabs.

**`verify_magento_cart`**
- In Browser-Use 1.0 a custom tool only gets the arguments the model passes; it has no page handle. The tool therefore connects to the browser on its own with `connect_over_cdp` and evaluates `localStorage['mage-cache-storage'].cart` there. Closing that connection only disconnects; the shared browser stays open.
- It returns `{"in_cart", "summary_count", "items_count", "items", "subtotal", "mage_cache_storage"}`. `in_cart` is true when `summary_count > 0` or there are items.
- Only pages on the current site's host (including `www.` and subdomains) are read. Otherwise a cart left in a tab of the previous shop would leak into this result.
- On shops that are not Magento there is no `mage-cache-storage`, and the tool honestly says so.

**LLM.**
- **Model string.** The default is the Pydantic AI model string `deepseek:deepseek-flash`. Its DeepSeek provider turns thinking mode off when a forced tool choice is needed. A generic OpenAI client pointed at DeepSeek's base URL would fail with `400 Thinking mode does not support this tool_choice`.
- **Other providers.** `--llm openai|anthropic|google` together with `--model` uses another provider.
- **API key.** `.env` is loaded before the arguments are parsed (`--env-file` is read first), so environment-variable defaults see it.

**The agent's task** is in `TASK` in the script. It lists the five steps from the assignment:
1. detect the platform, Cloudflare and the page type;
2. close every overlay, preferring "Alle akzeptieren";
3. add a product, selecting required options;
4. call `verify_magento_cart` as a tool, not as Python code;
5. open the checkout and stop on the delivery form without filling it.

The agent returns a structured report: platform, page type, product, whether it verified the cart and reached the checkout form, the checkout URL and notes. The built-in Browser-Use "judge" is switched off (`judge=False`): it would cost one more LLM request per URL, and the script checks the result itself anyway.

**Telemetry.** browser-use sends anonymized telemetry, including the visited URLs, by default. The script sets `ANONYMIZED_TELEMETRY=false` unless you set it yourself.

### Result statuses

| `status` | Meaning |
|---|---|
| `checkout_captured` | The cart is verified by the script, and the checkout form is screenshotted |
| `in_cart_no_checkout` | The cart is verified, but no checkout page was reached |
| `not_added` | A Magento shop, but the cart is empty after the run |
| `not_magento` | Another platform (Shopify, ...): there is no `mage-cache-storage`, which is a platform mismatch, not a failed add |
| `blocked_cloudflare` | A Cloudflare challenge was detected; the markers are recorded and the agent is not started |
| `unreachable` / `error` | The site could not be loaded / the agent run failed |

Each record contains:
- `url`, `final_url`, `status`;
- `platform` with `platform_markers`;
- `cloudflare` with `cloudflare_markers`;
- `agent_success`, `agent_report`, `final_result`, `error`;
- `cart` (the script's own read), `screenshot`, `checkout_url`;
- `steps`, `usage` (tokens), `cost_usd`, `duration_s`.

Results of a run on the six test shops (about 5 minutes and $0.02 in total; DeepSeek caches the repeated prompt):

| URL | Status | Platform | Steps | Cost |
|---|---|---|---|---|
| rupp-onlineshop.de | `checkout_captured` | magento | 14 | $0.0045 |
| samenfest.de | `checkout_captured` | magento | 14 | $0.0033 |
| schmuckshopping.de | `checkout_captured` | magento | 17 | $0.0042 |
| senso-care.de | `checkout_captured` | magento | 16 | $0.0040 |
| schoen-und-wieder.de | `not_magento` | shopify | 13 | $0.0037 |
| semilac.de | `blocked_cloudflare` (HTTP 403, title "Nur einen Moment…") | — | 0 | $0 |

### Options

Each option can also be set in the environment or `.env` as `MAGENTO_<OPTION>`, for example `MAGENTO_CHANNEL=chrome`.

| Option | Default | Meaning |
|---|---|---|
| `--urls` | `urls.txt` | Input file |
| `--llm` | `auto` | `auto` (the first key found, DeepSeek first) / `deepseek` / `openai` / `anthropic` / `google` |
| `--model` | `deepseek-flash` | Model name (required for providers other than DeepSeek) |
| `--api-key` | env | LLM key; default `<PROVIDER>_API_KEY` |
| `--cdp-port` | free port | CDP port of the launched browser |
| `--profile-dir` | temp dir | Persistent profile; a temp profile is deleted at the end |
| `--channel`, `--executable-path` | — | Use the installed Chrome / Edge instead of Playwright's Chromium |
| `--headless` | off | Headless mode (more likely to be detected as a bot) |
| `--proxy` | — | `scheme://[user:pass@]host[:port]` |
| `--user-agent`, `--cookies`, `--stealth-js`, `--no-stealth` | — | User agent, a cookies JSON file (a list or a storage-state file), your own init script, or no stealth |
| `--max-steps`, `--timeout` | `40`, `600` | Limits of one agent run (model requests, seconds) |
| `--stop-on-success` | off | Stop after the first verified cart |
| `--screenshot-dir`, `--output` | `checkout_screenshots/`, `results.json` | Output locations |
| `--preflight-only` | off | Only the Cloudflare / platform check, no LLM |
| `--env-file` | `.env` | Dotenv file loaded before everything else |

## Upload client

`video_client.py` talks to the video upload web service.

```python
from video_client import UploadVideo, GetVideoURL, WaitForZoomedVideo

UploadVideo("http://127.0.0.1:8000", r"video\Acme GmbH.webm", "ACME GmbH")
# 'http://127.0.0.1:8000/media/ACME_GmbH.webm'

GetVideoURL("http://127.0.0.1:8000", "ACME GmbH")
# 'http://127.0.0.1:8000/media/ACME_GmbH.webm'

WaitForZoomedVideo("http://127.0.0.1:8000", "ACME GmbH")
# 'http://127.0.0.1:8000/media/zoomed/ACME_GmbH.webm'
```

- **`UploadVideo`** returns the URL of the original video. If `<video>.zoom.json` exists next to the video, it is uploaded too, and the server renders a zoomed copy in the background.
- **`GetVideoURL`** returns the URL of the original video.
- **`WaitForZoomedVideo`** polls the server until the zoomed copy is ready and returns its URL. It returns `None` if the video was uploaded without zoom events. It raises `VideoServiceError` if processing failed or did not finish within `timeout` seconds (default 300).

If the server answers with an error, the functions raise `VideoServiceError` with the HTTP status and the server's message, for example `HTTP 404 ... Company 'Nope' not found.` If the server cannot be reached, `requests` raises `ConnectionError`.

The same calls are available from the command line for a quick manual check:

```bash
python video_client.py upload http://127.0.0.1:8000 "video/Acme GmbH.webm" "ACME GmbH"
python video_client.py get    http://127.0.0.1:8000 "ACME GmbH"
```