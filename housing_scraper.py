from __future__ import annotations

import json
import os
import time
import re
import random
from pathlib import Path
from datetime import datetime, timezone
import sys
import subprocess
from urllib.parse import parse_qs, unquote, urlparse, urljoin

try:
    import winreg
except ImportError:  # Windows-only registry access
    winreg = None

import undetected_chromedriver as uc
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    NoSuchElementException,
    StaleElementReferenceException,
    SessionNotCreatedException,
    TimeoutException,
)
import selenium_stealth

# ========= PATHS =========
BASE_DIR = Path(__file__).resolve().parent

# ========= CONFIG =========
GROUPS_FEED_URL = "https://www.facebook.com/groups/feed"
KAMERNET_BASE_URL = "https://kamernet.nl"
KAMERNET_FEED_URL = os.getenv(
    "KAMERNET_FEED_URL",
    "https://kamernet.nl/en/for-rent/properties-eindhoven?pageNo=1&radius=5&searchView=1&sort=1",
)
VESTIDE_BASE_URL = "https://rooms.vestide.nl"
VESTIDE_FEED_URL = "https://rooms.vestide.nl/en/find-room/"
CHROME_PROFILE_DIR = Path(
    os.getenv("HOUSING_CHROME_PROFILE_DIR", BASE_DIR / ".chrome-profile")
).expanduser()
SCROLL_ROUNDS = 20
SCROLL_PAUSE_SECONDS = 1   # base value, randomness added
MAX_POSTS = 30
KAMERNET_MAX_LISTINGS = 60
NAVIGATION_RETRY_ATTEMPTS = max(
    1,
    int(os.getenv("HOUSING_NAVIGATION_RETRY_ATTEMPTS", "3")),
)
CHALLENGE_WAIT_SECONDS = max(
    5,
    int(os.getenv("HOUSING_CHALLENGE_WAIT_SECONDS", "45")),
)
CHALLENGE_SCREENSHOT_DIR = BASE_DIR / "debug_screenshots"

# Optional proxy format: http://user:pass@host:port or socks5://host:port
PROXY_SERVER = os.getenv("PROXY_SERVER")
KILL_EXISTING_CHROME = os.getenv("HOUSING_KILL_EXISTING_CHROME", "").lower() in {
    "1",
    "true",
    "yes",
}

OUTPUT_ALL = BASE_DIR / "fb_group_feed_posts.json"
OUTPUT_NEW = BASE_DIR / "fb_group_feed_new_posts.json"
SEEN_DB_PATH = BASE_DIR / "fb_seen_posts.json"
KAMERNET_OUTPUT_ALL = BASE_DIR / "kamernet_feed_posts.json"
KAMERNET_OUTPUT_NEW = BASE_DIR / "kamernet_feed_new_posts.json"
KAMERNET_SEEN_DB_PATH = BASE_DIR / "kamernet_seen_posts.json"
VESTIDE_OUTPUT_ALL = BASE_DIR / "vestide_feed_listings.json"
VESTIDE_OUTPUT_NEW = BASE_DIR / "vestide_feed_new_listings.json"
VESTIDE_SEEN_DB_PATH = BASE_DIR / "vestide_seen_listings.json"
# ==========================


def safe_print(*args, **kwargs):
    text = " ".join(str(a) for a in args)
    try:
        print(text, **kwargs)
    except UnicodeEncodeError:
        text_ascii = text.encode("ascii", errors="replace").decode("ascii")
        print(text_ascii, **kwargs)


def human_delay(min_sec: float = 0.5, max_sec: float = 2.5) -> None:
    """Apply a small randomized pacing delay between normal browser actions."""
    lower = max(0.0, min_sec)
    upper = max(lower, max_sec)
    time.sleep(random.uniform(lower, upper))


def kill_chrome_processes():
    if os.name != "nt":
        safe_print("[WARN] Automatic Chrome cleanup is only supported on Windows.")
        return
    commands = [
        ["taskkill", "/IM", "chrome.exe", "/F"],
        ["taskkill", "/IM", "chromedriver.exe", "/F"],
    ]

    for cmd in commands:
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            if res.returncode == 0:
                safe_print(f"[INFO] Terminated {cmd[2]} processes.")
            else:
                stderr = (res.stderr or "").strip()
                if stderr:
                    safe_print(f"[DEBUG] taskkill {cmd[2]} returned {res.returncode}: {stderr}")
        except Exception as e:
            safe_print(f"[WARN] Failed to terminate {cmd[2]}: {e}")


# ---------- Driver ----------
def get_installed_chrome_major_version() -> int | None:
    if winreg is None:
        return None
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, r"Software\Google\Chrome\BLBeacon") as key:
                version, _ = winreg.QueryValueEx(key, "version")
                return int(str(version).split(".", 1)[0])
        except (FileNotFoundError, OSError, TypeError, ValueError):
            continue
    return None


def get_driver() -> uc.Chrome:
    """
    Create an undetected Chrome WebDriver with stealth patches.
    Prioritizes persistent profile for Facebook login.
    """
    def make_options(use_profile: bool) -> uc.ChromeOptions:
        opts = uc.ChromeOptions()
        opts.add_argument("--disable-notifications")
        opts.add_argument("--disable-infobars")
        opts.add_argument("--window-size=1920,1080")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--remote-allow-origins=*")
        opts.add_argument("--disable-blink-features=AutomationControlled")

        if PROXY_SERVER:
            opts.add_argument(f"--proxy-server={PROXY_SERVER}")

        if use_profile:
            opts.add_argument(f"--user-data-dir={str(CHROME_PROFILE_DIR)}")

        # Headed mode is generally better against Cloudflare
        # opts.headless = False  # explicit (default in UC)

        return opts

    chrome_major = get_installed_chrome_major_version()
    if chrome_major:
        safe_print(f"[INFO] Detected Chrome major version {chrome_major}.")

    # 1) Try with persistent profile
    try:
        chrome_options = make_options(use_profile=True)
        safe_print("[INFO] Starting undetected Chrome with persistent profile...")
        driver = uc.Chrome(
            options=chrome_options,
            use_subprocess=True,
            version_main=chrome_major,
        )

    except Exception as e:  # Broad catch for UC-specific issues
        safe_print(f"[WARN] Failed to start with persistent profile: {e}")
        safe_print("[WARN] Retrying with a fresh temporary profile...")
        chrome_options = make_options(use_profile=False)
        driver = uc.Chrome(
            options=chrome_options,
            use_subprocess=True,
            version_main=chrome_major,
        )

    # Apply selenium-stealth
    try:
        selenium_stealth.stealth(
            driver,
            languages=["en-US", "en"],
            vendor="Google Inc.",
            platform="Win32",
            webgl_vendor="Intel Inc.",
            renderer="Intel Iris OpenGL Engine",
            fix_hairline=True,
            run_on_insecure_origins=False,
        )
        safe_print("[INFO] Applied selenium-stealth patches.")
    except Exception as e:
        safe_print(f"[WARN] selenium-stealth failed: {e}")

    # Additional deep CDP patches
    try:
        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": """
                    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                    Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
                    Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
                    window.chrome = { runtime: {} };
                    Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 });
                """
            },
        )
    except Exception as e:
        safe_print(f"[WARN] Additional CDP patches failed: {e}")

    return driver


# ---------- Helpers ----------
CF_CHALLENGE_MARKERS = (
    "just a moment",
    "attention required",
    "performing security verification",
    "security verification",
    "checking your browser",
    "verify you are human",
    "cloudflare ray id",
)

CF_CHALLENGE_SELECTORS = (
    "iframe[src*='challenges.cloudflare.com']",
    "iframe[title*='challenge' i]",
    ".cf-turnstile",
    "[name='cf-turnstile-response']",
    "#challenge-form",
    "#cf-challenge-running",
)


def page_body_text(driver) -> str:
    try:
        body = driver.find_element(By.TAG_NAME, "body")
        return element_inner_text(body)
    except Exception:
        return ""


def detect_cloudflare_challenge(driver) -> tuple[bool, str]:
    """
    Detect common Cloudflare and Turnstile interstitials.
    """
    title = (getattr(driver, "title", "") or "").strip()
    body_text = page_body_text(driver)
    combined = f"{title}\n{body_text}".lower()

    for marker in CF_CHALLENGE_MARKERS:
        if marker in combined:
            return True, marker

    for selector in CF_CHALLENGE_SELECTORS:
        try:
            if driver.find_elements(By.CSS_SELECTOR, selector):
                return True, selector
        except Exception:
            continue

    return False, ""


def save_challenge_screenshot(driver, source_label: str) -> Path | None:
    CHALLENGE_SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    safe_label = re.sub(r"[^A-Za-z0-9_-]+", "_", source_label).strip("_").lower()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    path = CHALLENGE_SCREENSHOT_DIR / f"cf_challenge_{safe_label}_{timestamp}.png"
    try:
        driver.save_screenshot(str(path))
        safe_print(f"[INFO] Saved challenge screenshot: {path}")
        return path
    except Exception as error:
        safe_print(f"[WARN] Could not save challenge screenshot: {error}")
        return None


def wait_for_manual_challenge_clearance(
    driver,
    source_label: str,
    expected_selector: str | None = None,
    timeout_seconds: int = CHALLENGE_WAIT_SECONDS,
) -> bool:
    safe_print(
        f"[WARN] {source_label} is showing a browser verification page. "
        f"Complete it manually in the open Chrome window within {timeout_seconds}s."
    )

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        challenged, _ = detect_cloudflare_challenge(driver)
        selector_ready = True
        if expected_selector:
            try:
                selector_ready = bool(driver.find_elements(By.CSS_SELECTOR, expected_selector))
            except Exception:
                selector_ready = False

        if not challenged and selector_ready:
            safe_print(f"[INFO] {source_label} browser verification cleared.")
            human_delay(1.0, 2.0)
            return True
        time.sleep(1)

    return False


def navigate_with_challenge_handling(
    driver,
    url: str,
    source_label: str,
    expected_selector: str | None = None,
    attempts: int = NAVIGATION_RETRY_ATTEMPTS,
) -> None:
    """
    Navigate with bounded retries and a manual verification window.
    """
    last_error: Exception | None = None

    for attempt in range(1, attempts + 1):
        safe_print(f"[INFO] Opening {source_label} ({attempt}/{attempts}): {url}")
        try:
            driver.get(url)
            human_delay(3.0, 6.0)  # Increased for Cloudflare JS challenges
        except Exception as error:
            last_error = error
            safe_print(f"[WARN] Navigation attempt {attempt} failed: {error}")
            if attempt < attempts:
                human_delay(2.0, 5.0)
                continue
            raise

        challenged, reason = detect_cloudflare_challenge(driver)
        if not challenged:
            safe_print(f"[INFO] {source_label} loaded successfully.")
            return

        safe_print(f"[WARN] Detected browser verification marker: {reason}")
        if wait_for_manual_challenge_clearance(
            driver,
            source_label,
            expected_selector=expected_selector,
        ):
            return

        save_challenge_screenshot(driver, source_label)
        last_error = RuntimeError(
            f"{source_label} browser verification was not completed within "
            f"{CHALLENGE_WAIT_SECONDS}s."
        )
        if attempt < attempts:
            safe_print(f"[WARN] Retrying {source_label} after verification timeout.")
            human_delay(4.0, 8.0)

    raise last_error or RuntimeError(f"Unable to open {source_label}.")


def extract_text_safe(el):
    try:
        return el.text.strip()
    except:
        return ""


def clean_post_text(text: str) -> str:
    text = text or ""
    noise = [
        "See more",
        "See less",
        "See original",
        "Rate this translation",
        "Write a public",
        "Write a comment",
        "Most relevant",
    ]
    for n in noise:
        text = text.replace(n, "")

    lines = []
    seen = set()
    for raw_line in re.split(r"[\r\n]+", text):
        line = " ".join(raw_line.split()).strip()
        if not line:
            continue
        normalized = line.casefold()
        if normalized in seen:
            continue
        seen.add(normalized)
        lines.append(line)

    return " ".join(lines)


def append_unique_text(texts: list[str], text: str) -> None:
    cleaned = clean_post_text(text)
    if len(cleaned) < 20:
        return

    for existing in texts:
        if cleaned == existing or cleaned in existing:
            return

    texts[:] = [existing for existing in texts if existing not in cleaned]
    texts.append(cleaned)


def element_inner_text(el) -> str:
    try:
        driver = getattr(el, "parent", None) or getattr(el, "_parent", None)
        if driver:
            return (driver.execute_script(
                "return arguments[0].innerText || arguments[0].textContent || '';",
                el,
            ) or "").strip()
    except Exception:
        pass
    return extract_text_safe(el)


def looks_visible(el) -> bool:
    try:
        return el.is_displayed()
    except Exception:
        return True


def expand_post_text(post_el) -> None:
    """Click Facebook's inline post text expansion controls inside one post."""
    driver = getattr(post_el, "parent", None) or getattr(post_el, "_parent", None)
    if not driver:
        return

    xpaths = [
        ".//*[@role='button' and contains(normalize-space(.), 'See more')]",
        ".//*[contains(normalize-space(.), 'See more')]/ancestor::*[@role='button'][1]",
    ]

    for _ in range(3):
        buttons = []
        for xpath in xpaths:
            try:
                buttons.extend(post_el.find_elements(By.XPATH, xpath))
            except Exception:
                pass

        clicked = 0
        seen_ids = set()
        for btn in buttons:
            btn_id = getattr(btn, "id", None)
            if btn_id in seen_ids or not looks_visible(btn):
                continue
            seen_ids.add(btn_id)
            try:
                label = " ".join((btn.text or element_inner_text(btn)).split())
                if "See more" not in label:
                    continue
                driver.execute_script(
                    "arguments[0].scrollIntoView({block: 'center', inline: 'nearest'});",
                    btn,
                )
                human_delay(0.05, 0.15)
                try:
                    btn.click()
                except Exception:
                    driver.execute_script("arguments[0].click();", btn)
                clicked += 1
                human_delay(0.15, 0.35)
            except Exception:
                pass

        if clicked == 0:
            break


POST_MESSAGE_SELECTORS = [
    "div[data-ad-rendering-role='story_message']",
    "div[data-ad-preview='message']",
    "div[data-ad-comet-preview='message']",
    "[data-ad-rendering-role='story_message'] [dir='auto']",
    "[data-ad-preview='message'] [dir='auto']",
    "[data-ad-comet-preview='message'] [dir='auto']",
]


def trim_facebook_chrome(text: str) -> str:
    stop_markers = {
        "All reactions:",
        "Like",
        "Comment",
        "Share",
        "Send",
        "Most relevant",
        "Write a comment",
        "View more comments",
    }

    lines = []
    for raw_line in re.split(r"[\r\n]+", text or ""):
        line = " ".join(raw_line.split()).strip()
        if not line:
            continue
        if line in stop_markers and lines:
            break
        if line in stop_markers:
            continue
        if re.fullmatch(r"(?:\d+\s*)?(?:m|h|d|w|y)", line, re.IGNORECASE):
            continue
        if line in {"Top contributor", "Group expert", "Admin"}:
            continue
        lines.append(line)

    return clean_post_text("\n".join(lines))


def extract_post_text(post_el) -> str:
    texts: list[str] = []

    for sel in POST_MESSAGE_SELECTORS:
        try:
            for el in post_el.find_elements(By.CSS_SELECTOR, sel):
                if looks_visible(el):
                    append_unique_text(texts, element_inner_text(el))
        except Exception:
            pass

    if texts:
        return clean_post_text("\n".join(texts))

    fallback = trim_facebook_chrome(element_inner_text(post_el))
    return fallback if len(fallback) >= 20 else ""


def normalize_facebook_post_url(href: str) -> str:
    if not href:
        return ""

    href = href.strip()
    if href.startswith("/"):
        href = f"https://www.facebook.com{href}"
    href = href.replace("https://m.facebook.com/", "https://www.facebook.com/")

    parsed = urlparse(href)
    query = parse_qs(parsed.query)
    path = parsed.path or ""

    if "u" in query and "l.facebook.com" in parsed.netloc:
        return normalize_facebook_post_url(unquote(query["u"][0]))

    multi = query.get("multi_permalinks")
    if multi:
        post_id = multi[0].split(",")[0].strip()
        group_match = re.search(r"/groups/([^/?#]+)", path)
        if post_id and group_match and group_match.group(1) != "feed":
            group_id = group_match.group(1)
            return f"https://www.facebook.com/groups/{group_id}/permalink/{post_id}/"
        return href

    if re.search(r"/groups/[^/?#]+/(?:permalink|posts)/[^/?#]+", path):
        return f"{parsed.scheme}://{parsed.netloc}{path}".rstrip("/")

    if path == "/permalink.php" and query.get("story_fbid") and query.get("id"):
        return (
            "https://www.facebook.com/permalink.php?"
            f"story_fbid={query['story_fbid'][0]}&id={query['id'][0]}"
        )

    if re.search(r"/posts/[^/?#]+", path):
        return f"{parsed.scheme}://{parsed.netloc}{path}".rstrip("/")

    return ""


def extract_permalink(post_el) -> str:
    hrefs = []
    try:
        anchors = post_el.find_elements(By.TAG_NAME, "a")
        for a in anchors:
            for attr in ("href", "ajaxify"):
                try:
                    href = a.get_attribute(attr) or ""
                except Exception:
                    href = ""
                if href and href not in hrefs:
                    hrefs.append(href)
    except Exception:
        pass

    for href in hrefs:
        normalized = normalize_facebook_post_url(href)
        if normalized and "/groups/" in normalized and (
            "/permalink/" in normalized or "/posts/" in normalized
        ):
            return normalized

    for href in hrefs:
        normalized = normalize_facebook_post_url(href)
        if normalized:
            return normalized

    return ""


def get_candidate_post_blocks(feed):
    blocks = []
    seen_ids = set()
    xpaths = [
        ".//div[@aria-posinset]",
        ".//div[@role='article' and not(.//*[@data-visualcompletion='loading-state'])]",
    ]

    for xpath in xpaths:
        try:
            found = feed.find_elements(By.XPATH, xpath)
        except Exception:
            continue
        for block in found:
            block_id = getattr(block, "id", None)
            if block_id in seen_ids:
                continue
            seen_ids.add(block_id)
            blocks.append(block)

    return blocks


def good_image_src(src: str) -> bool:
    if not src:
        return False
    if "emoji.php" in src:
        return False
    if "static.xx.fbcdn.net" in src:
        return False
    return True


# ---------- ID + seen DB ----------
def now_iso():
    return datetime.now(timezone.utc).isoformat()


def load_seen_db(path: Path = SEEN_DB_PATH):
    if path.exists():
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_seen_db(db, path: Path = SEEN_DB_PATH):
    with path.open("w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=2)


def normalize_text_id(text: str) -> str:
    text = text.lower()
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def make_post_id(post: dict) -> str:
    permalink = (post.get("permalink") or "").strip()
    if permalink:
        return f"permalink:{permalink}"

    author = (post.get("author_name") or "").strip().lower()
    text = normalize_text_id(post.get("text", ""))

    base = f"{author}|{text}"
    digest = re.sub(r"[^0-9a-f]", "", __import__("hashlib").sha256(base.encode("utf-8")).hexdigest()[:16])
    return f"hash:{digest}"


def build_seen_record(post: dict) -> dict:
    return {
        "first_seen": now_iso(),
        "last_seen": now_iso(),
        "source": post.get("source", "facebook"),
        "group": post.get("group_name", ""),
        "author": post.get("author_name", ""),
        "title": post.get("title", ""),
        "text": post.get("text", ""),
        "permalink": post.get("permalink", ""),
        "images": post.get("image_urls", []),
    }


def split_new_posts(scraped_posts, seen_db_path: Path = SEEN_DB_PATH):
    seen = load_seen_db(seen_db_path)
    new_posts = []

    for post in scraped_posts:
        pid = make_post_id(post)
        post["post_id"] = pid

        if pid not in seen:
            post["is_new"] = True
            new_posts.append(post)
        else:
            post["is_new"] = False
            seen[pid]["last_seen"] = now_iso()

    return seen, scraped_posts, new_posts


def remember_new_posts(seen: dict, new_posts: list[dict]) -> None:
    for post in new_posts:
        pid = post.get("post_id") or make_post_id(post)
        post["post_id"] = pid
        seen[pid] = build_seen_record(post)


# ---------- Parse one post ----------
def parse_post_element(post_el):
    """Extract data from a single post container, expanding any 'See more' first."""
    human_delay(0.2, 0.5)
    expand_post_text(post_el)

    data = {
        "source": "facebook",
        "platform": "Facebook",
        "index_in_feed": None,
        "group_name": "",
        "author_name": "",
        "text": "",
        "image_urls": [],
        "permalink": "",
    }

    # ---------- index ----------
    try:
        pos = post_el.get_attribute("aria-posinset")
        if pos:
            data["index_in_feed"] = int(pos)
    except:
        pass

    # ---------- group name ----------
    group_xpaths = [
        ".//h2//a[contains(@href, '/groups/')]",
        ".//h3//a[contains(@href, '/groups/')]",
        ".//a[contains(@href, '/groups/') and normalize-space()]",
        ".//h3",
    ]
    for xpath in group_xpaths:
        try:
            for el in post_el.find_elements(By.XPATH, xpath):
                t = extract_text_safe(el)
                if t and t.lower() != "facebook":
                    data["group_name"] = t
                    raise StopIteration
        except StopIteration:
            break
        except Exception:
            pass

    # ---------- author ----------
    author_xpaths = [
        ".//h2//a[not(contains(@href, '/groups/'))]",
        ".//h3//a[not(contains(@href, '/groups/'))]",
        ".//a[contains(@href, '/user/') or contains(@href, 'profile.php') or contains(@href, '/people/')]",
    ]
    for xpath in author_xpaths:
        try:
            for a in post_el.find_elements(By.XPATH, xpath):
                t = extract_text_safe(a)
                if t and t.lower() != "facebook" and t != data["group_name"]:
                    data["author_name"] = t
                    raise StopIteration
        except StopIteration:
            break
        except Exception:
            pass

    # ---------- text extraction ----------
    data["text"] = extract_post_text(post_el)

    # ---------- images ----------
    imgs = []
    try:
        for img in post_el.find_elements(By.TAG_NAME, "img"):
            src = img.get_attribute("src")
            if good_image_src(src) and src not in imgs:
                imgs.append(src)
    except:
        pass

    data["image_urls"] = imgs

    # ---------- permalink ----------
    data["permalink"] = extract_permalink(post_el)

    return data


# ---------- Incremental extraction ----------
def extract_posts_incremental(driver, max_posts=MAX_POSTS):
    wait = WebDriverWait(driver, 30)
    safe_print("[INFO] Waiting for feed...")

    feed = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "div[role='feed']")))
    safe_print("[INFO] Feed found.")

    posts = []
    seen_keys = set()

    for round_idx in range(1, SCROLL_ROUNDS + 1):
        safe_print(f"\n========== SCROLL ROUND {round_idx} ==========")

        if random.random() < 0.12:
            pause = random.uniform(1, 3)
            safe_print(f"[INFO] Human-like pause {pause:.2f}s ...")
            time.sleep(pause)

        try:
            feed = driver.find_element(By.CSS_SELECTOR, "div[role='feed']")
        except NoSuchElementException:
            safe_print("[WARN] Feed disappeared; retrying...")
            time.sleep(random.uniform(1.5, 3))
            continue

        try:
            blocks = get_candidate_post_blocks(feed)
        except:
            safe_print("[WARN] Could not read blocks this round")
            continue

        safe_print(f"[DEBUG] Found {len(blocks)} candidate blocks")

        for block in blocks:
            try:
                post = parse_post_element(block)
            except StaleElementReferenceException:
                continue

            if not post["text"] and len(post["image_urls"]) == 0:
                continue

            key = post["permalink"] or f"{post['group_name']}|{post['author_name']}|{post['text'][:80]}"

            if key in seen_keys:
                continue

            seen_keys.add(key)
            posts.append(post)

            safe_print(
                f"[NEW POST] total={len(posts)} group='{post['group_name']}' "
                f"author='{post['author_name']}'"
            )

            if len(posts) >= max_posts:
                safe_print("[INFO] Reached MAX_POSTS.")
                return posts

        # Randomized human-like scrolling
        scroll_amount = random.randint(450, 950)
        driver.execute_script(f"window.scrollBy(0, {scroll_amount});")
        human_delay(SCROLL_PAUSE_SECONDS - 0.3, SCROLL_PAUSE_SECONDS + 1.8)

    return posts


# ---------- Kamernet ----------
def xpath_literal(value: str) -> str:
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    parts = value.split("'")
    return "concat(" + ", \"'\", ".join(f"'{part}'" for part in parts) + ")"
def normalize_kamernet_url(href: str) -> str:
    if not href:
        return ""
    parsed = urlparse(href)
    if parsed.scheme == "file" and "/en/" in parsed.path:
        href = parsed.path[parsed.path.index("/en/"):]
    return urljoin(KAMERNET_BASE_URL, href.split("#", 1)[0]).split("?", 1)[0]
def make_kamernet_listing_id(url: str) -> str:
    match = re.search(r"/(?:room|studio|apartment)-(\d+)(?:$|[/?#])", url or "")
    if match:
        return match.group(1)
    parsed = urlparse(url or "")
    return (parsed.path or "").strip("/").split("/")[-1]
def text_lines(text: str) -> list[str]:
    lines = []
    seen = set()
    for raw_line in re.split(r"[\r\n]+", text or ""):
        line = " ".join(raw_line.split()).strip()
        if not line:
            continue
        if line.casefold() in seen:
            continue
        seen.add(line.casefold())
        lines.append(line)
    return lines
def parse_eur_amount(text: str) -> int | None:
    match = re.search(
        r"(?:\u20ac|eur|euro)\s*([0-9][0-9.,]*)|([0-9][0-9.,]*)\s*(?:\u20ac|eur|euro)(?!\s*\d)",
        text or "",
        re.IGNORECASE,
    )
    if not match:
        return None
    raw = match.group(1) or match.group(2) or ""
    if "," in raw and "." in raw:
        raw = raw.replace(".", "").replace(",", ".")
    elif "," in raw:
        before, after = raw.rsplit(",", 1)
        raw = before + after if len(after) == 3 else before + "." + after
    elif "." in raw:
        before, after = raw.rsplit(".", 1)
        raw = before + after if len(after) == 3 else before + "." + after
    try:
        return int(float(raw))
    except ValueError:
        return None
def parse_eur_decimal(text: str) -> float | None:
    normalized = (text or "").replace("\u00e2\u201a\u00ac", "\u20ac")
    match = re.search(
        r"(?:\u20ac|eur|euro)\s*([0-9][0-9.,]*)|"
        r"([0-9][0-9.,]*)\s*(?:\u20ac|eur|euro)(?!\s*\d)",
        normalized,
        re.IGNORECASE,
    )
    if not match:
        return None
    raw = match.group(1) or match.group(2) or ""
    if "," in raw and "." in raw:
        decimal_separator = "," if raw.rfind(",") > raw.rfind(".") else "."
        thousands_separator = "." if decimal_separator == "," else ","
        raw = raw.replace(thousands_separator, "").replace(decimal_separator, ".")
    elif "," in raw:
        before, after = raw.rsplit(",", 1)
        raw = before + after if len(after) == 3 else before + "." + after
    elif "." in raw:
        before, after = raw.rsplit(".", 1)
        raw = before + after if len(after) == 3 else before + "." + after
    try:
        return round(float(raw), 2)
    except ValueError:
        return None
def first_element_text(parent, selector: str) -> str:
    try:
        return element_inner_text(parent.find_element(By.CSS_SELECTOR, selector)).strip()
    except Exception:
        return ""
def first_element_attribute(parent, selector: str, attribute: str) -> str:
    try:
        return (parent.find_element(By.CSS_SELECTOR, selector).get_attribute(attribute) or "").strip()
    except Exception:
        return ""
def selector_texts(parent, selector: str) -> list[str]:
    values = []
    try:
        elements = parent.find_elements(By.CSS_SELECTOR, selector)
    except Exception:
        elements = []
    for element in elements:
        value = clean_post_text(element_inner_text(element))
        if value and value not in values:
            values.append(value)
    return values
def find_section_by_heading(driver, heading: str):
    heading_value = xpath_literal(heading)
    heading_xpath = (
        ".//*[self::h1 or self::h2 or self::h3 or self::h4 or self::h5 or self::h6]"
        f"[normalize-space(.)={heading_value}]"
    )
    xpaths = [
        f"//section[{heading_xpath}]",
        f"//*[self::section or self::div][{heading_xpath}]",
    ]
    for xpath in xpaths:
        try:
            matches = driver.find_elements(By.XPATH, xpath)
        except Exception:
            continue
        for el in matches:
            if looks_visible(el):
                return el
    return None
def section_text(driver, heading: str) -> str:
    section = find_section_by_heading(driver, heading)
    if not section:
        return ""
    lines = [
        line
        for line in text_lines(element_inner_text(section))
        if line.lower() not in {heading.lower(), "show more", "show less"}
    ]
    return "\n".join(lines)
def extract_row_pairs(section, row_selector: str) -> dict[str, str]:
    values: dict[str, str] = {}
    if not section:
        return values
    try:
        rows = section.find_elements(By.CSS_SELECTOR, row_selector)
    except Exception:
        rows = []
    for row in rows:
        try:
            cells = row.find_elements(By.XPATH, ".//*[self::p or self::h6 or self::span]")
        except Exception:
            continue
        row_lines = text_lines("\n".join(extract_text_safe(cell) for cell in cells))
        if len(row_lines) >= 2:
            values[row_lines[0]] = row_lines[1]
    return values
def extract_kamernet_feed_cards(driver):
    selectors = [
        "a[class*='SearchResultCard_root'][href*='/en/for-rent/']",
        "a[href*='/en/for-rent/room-'], a[href*='/en/for-rent/studio-'], a[href*='/en/for-rent/apartment-']",
    ]
    cards = []
    seen_urls = set()
    for selector in selectors:
        try:
            found = driver.find_elements(By.CSS_SELECTOR, selector)
        except Exception:
            continue
        for card in found:
            try:
                permalink = normalize_kamernet_url(card.get_attribute("href") or "")
            except Exception:
                permalink = ""
            if not permalink or permalink in seen_urls:
                continue
            if not re.search(r"/(?:room|studio|apartment)-\d+$", permalink):
                continue
            seen_urls.add(permalink)
            cards.append(card)
    return cards
def parse_kamernet_feed_card(card_el, index: int) -> dict:
    permalink = normalize_kamernet_url(card_el.get_attribute("href") or "")
    raw_text = element_inner_text(card_el)
    lines = [line for line in text_lines(raw_text) if line.lower() != "add to favorites"]
    title = ""
    image_urls = []
    try:
        for img in card_el.find_elements(By.TAG_NAME, "img"):
            title = title or (img.get_attribute("alt") or "").strip()
            src = img.get_attribute("src") or ""
            if src and src not in image_urls:
                image_urls.append(src)
    except Exception:
        pass
    location_text = ""
    if title:
        match = re.search(r"\beuro\s+(.+)$", title, re.IGNORECASE)
        if match:
            location_text = match.group(1).strip()
    if not location_text and lines:
        location_text = lines[0].strip().rstrip(",")
    property_type = ""
    for candidate in ["Room", "Studio", "Apartment"]:
        if re.search(rf"\b{candidate}\b", raw_text + " " + title, re.IGNORECASE):
            property_type = candidate
            break
    availability_text = ""
    for line in lines:
        if re.search(r"\bfrom\b|\bavailable\b|\d{4}", line, re.IGNORECASE):
            if not parse_eur_amount(line):
                availability_text = line
                break
    return {
        "source": "kamernet",
        "platform": "Kamernet",
        "index_in_feed": index,
        "listing_id": make_kamernet_listing_id(permalink),
        "title": title,
        "group_name": "Kamernet",
        "author_name": "",
        "text": clean_post_text(raw_text),
        "feed_text": clean_post_text(raw_text),
        "image_urls": image_urls,
        "permalink": permalink,
        "location_text": location_text,
        "property_type": property_type,
        "availability_text": availability_text,
        "monthly_rent_eur": parse_eur_amount(raw_text),
        "rent_includes_utilities": "incl. utilities" in raw_text.lower()
        or "including utilities" in raw_text.lower(),
    }
def extract_kamernet_feed_posts(driver, max_listings: int = KAMERNET_MAX_LISTINGS):
    navigate_with_challenge_handling(
        driver,
        KAMERNET_FEED_URL,
        "Kamernet feed",
        expected_selector="a[href*='/en/for-rent/']",
    )
    human_delay(1.0, 2.0)
    wait = WebDriverWait(driver, 30)
    wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "a[href*='/en/for-rent/']")))
    for _ in range(3):
        cards = extract_kamernet_feed_cards(driver)
        if len(cards) >= min(10, max_listings):
            break
        driver.execute_script("window.scrollBy(0, 900);")
        time.sleep(random.uniform(0.8, 1.6))
    cards = extract_kamernet_feed_cards(driver)[:max_listings]
    safe_print(f"[INFO] Found {len(cards)} Kamernet listing cards.")
    posts = []
    for idx, card in enumerate(cards, start=1):
        try:
            post = parse_kamernet_feed_card(card, idx)
        except StaleElementReferenceException:
            continue
        if post.get("permalink"):
            posts.append(post)
    return posts
def click_kamernet_show_more(driver) -> None:
    for label in ("Show more", "Read more"):
        label_value = xpath_literal(label)
        try:
            buttons = driver.find_elements(
                By.XPATH,
                f"//button[contains(normalize-space(.), {label_value})]",
            )
        except Exception:
            buttons = []
        for button in buttons:
            if not looks_visible(button):
                continue
            try:
                driver.execute_script(
                    "arguments[0].scrollIntoView({block: 'center', inline: 'nearest'});",
                    button,
                )
                time.sleep(random.uniform(0.05, 0.15))
                try:
                    button.click()
                except Exception:
                    driver.execute_script("arguments[0].click();", button)
                time.sleep(random.uniform(0.2, 0.4))
            except Exception:
                pass
def extract_kamernet_details(driver) -> list[str]:
    section = find_section_by_heading(driver, "What you'll get")
    if not section:
        return []
    try:
        items = section.find_elements(By.CSS_SELECTOR, "[class*='Details_gridItem'] p")
    except Exception:
        items = []
    details = []
    for item in items:
        text = extract_text_safe(item)
        if text and text not in details:
            details.append(text)
    return details
def extract_kamernet_overview(driver) -> dict[str, str]:
    section = find_section_by_heading(driver, "Overview")
    overview: dict[str, str] = {}
    if not section:
        return overview
    try:
        rows = section.find_elements(By.CSS_SELECTOR, "[class*='PropertyDetails_row']")
    except Exception:
        rows = []
    for row in rows:
        row_lines = text_lines(element_inner_text(row))
        if len(row_lines) >= 2:
            overview[row_lines[0]] = row_lines[1]
    return overview
def extract_kamernet_landlord(driver) -> dict[str, str]:
    section = find_section_by_heading(driver, "About the landlord")
    if not section:
        return {}
    landlord_text = element_inner_text(section)
    lines = text_lines(landlord_text)
    name = ""
    try:
        heading = section.find_element(By.TAG_NAME, "h6")
        name = extract_text_safe(heading)
    except Exception:
        pass
    return {
        "name": name,
        "text": "\n".join(line for line in lines if line.lower() != "about the landlord"),
    }
def extract_kamernet_contact_link(driver) -> str:
    try:
        links = driver.find_elements(By.CSS_SELECTOR, "a[href*='/en/react-to-listing/']")
    except Exception:
        links = []
    for link in links:
        href = normalize_kamernet_url(link.get_attribute("href") or "")
        if href:
            return href
    return ""
def format_kamernet_details_text(post: dict) -> str:
    ideal = post.get("ideal_tenant") or {}
    rental_costs = post.get("rental_costs") or {}
    overview = post.get("overview") or {}
    landlord = post.get("landlord") or {}
    parts = [
        f"Title: {post.get('title', '')}",
        f"Listing URL: {post.get('permalink', '')}",
        f"Feed summary: {post.get('feed_text', '')}",
        "Overview: " + "; ".join(f"{key}: {value}" for key, value in overview.items()),
        f"About the place: {post.get('about_text', '')}",
        "What you'll get: " + "; ".join(post.get("details", [])),
        "What you'll pay: " + "; ".join(f"{key}: {value}" for key, value in rental_costs.items()),
        f"Where you'll stay: {post.get('location_text', '')}",
        "Landlord's ideal tenant: " + "; ".join(f"{key}: {value}" for key, value in ideal.items()),
        f"About the landlord: {landlord.get('text', '')}",
    ]
    return clean_post_text("\n".join(part for part in parts if part and not part.endswith(": ")))
def extract_kamernet_listing_detail(driver, post: dict) -> dict:
    permalink = post.get("permalink") or ""
    safe_print(f"[INFO] Opening Kamernet listing: {permalink}")
    navigate_with_challenge_handling(driver, permalink, "Kamernet listing")
    human_delay(1.0, 2.0)
    wait = WebDriverWait(driver, 30)
    wait.until(
        EC.presence_of_element_located(
            (By.XPATH, "//*[contains(normalize-space(.), 'Overview') or contains(normalize-space(.), 'About the place')]")
        )
    )
    click_kamernet_show_more(driver)
    about_text = section_text(driver, "About the place")
    ideal_section = find_section_by_heading(driver, "Landlord's ideal tenant")
    costs_section = find_section_by_heading(driver, "What you'll pay")
    location_text = section_text(driver, "Where you'll stay") or post.get("location_text", "")
    location_lines = text_lines(location_text)
    if location_lines:
        location_text = location_lines[0]
    ideal_tenant = extract_row_pairs(ideal_section, "[class*='IdealTenant_row']")
    rental_costs = extract_row_pairs(costs_section, "[class*='RentalCosts_cardRow']")
    overview = extract_kamernet_overview(driver)
    details = extract_kamernet_details(driver)
    landlord = extract_kamernet_landlord(driver)
    contact_link = extract_kamernet_contact_link(driver)
    rent_text = rental_costs.get("Rent (including utilities)") or rental_costs.get("Rent") or ""
    monthly_rent = parse_eur_amount(rent_text) or post.get("monthly_rent_eur")
    post.update(
        {
            "about_text": about_text,
            "details": details,
            "rental_costs": rental_costs,
            "overview": overview,
            "ideal_tenant": ideal_tenant,
            "landlord": landlord,
            "author_name": landlord.get("name", "") or post.get("author_name", ""),
            "contact_link": contact_link,
            "location_text": location_text,
            "monthly_rent_eur": monthly_rent,
            "rent_includes_utilities": bool(
                post.get("rent_includes_utilities")
                or "Rent (including utilities)" in rental_costs
                or "including utilities" in rent_text.lower()
            ),
        }
    )
    post["text"] = format_kamernet_details_text(post)
    return post
def enrich_new_kamernet_posts(driver, new_posts: list[dict]) -> list[dict]:
    detailed_posts = []
    for idx, post in enumerate(new_posts, start=1):
        safe_print(f"[INFO] Reading Kamernet detail page {idx}/{len(new_posts)}...")
        try:
            detailed_posts.append(extract_kamernet_listing_detail(driver, post))
        except Exception as e:
            safe_print(f"[ERROR] Failed to read Kamernet listing {post.get('permalink', '')}: {e}")
            post["scrape_error"] = str(e)
            detailed_posts.append(post)
    return detailed_posts
def scrape_kamernet(driver):
    feed_posts = extract_kamernet_feed_posts(driver)
    seen, all_posts, new_posts = split_new_posts(feed_posts, KAMERNET_SEEN_DB_PATH)
    detailed_new_posts = enrich_new_kamernet_posts(driver, new_posts)
    detailed_by_id = {post.get("post_id"): post for post in detailed_new_posts}
    for idx, post in enumerate(all_posts):
        if post.get("post_id") in detailed_by_id:
            all_posts[idx] = detailed_by_id[post["post_id"]]
    remember_new_posts(seen, detailed_new_posts)
    save_seen_db(seen, KAMERNET_SEEN_DB_PATH)
    KAMERNET_OUTPUT_ALL.write_text(json.dumps(all_posts, ensure_ascii=False, indent=2), "utf-8")
    KAMERNET_OUTPUT_NEW.write_text(json.dumps(detailed_new_posts, ensure_ascii=False, indent=2), "utf-8")
    safe_print(f"[INFO] Saved Kamernet all listings to {KAMERNET_OUTPUT_ALL}")
    safe_print(f"[INFO] Saved Kamernet new listings to {KAMERNET_OUTPUT_NEW}")
    safe_print(f"[INFO] Kamernet extracted {len(all_posts)} listings ({len(detailed_new_posts)} NEW).")
    return all_posts, detailed_new_posts
# ---------- Vestide ----------
def normalize_listing_url(base_url: str, href: str) -> str:
    if not href:
        return ""
    parsed = urlparse(href)
    if parsed.scheme == "file":
        local_path = parsed.path
        for marker in ("/residences/", "/en/"):
            if marker in local_path:
                local_path = local_path[local_path.index(marker):]
                break
        href = local_path
        if parsed.query:
            href += f"?{parsed.query}"
    return urljoin(base_url, href.split("#", 1)[0])
def vestide_background_image(card_el) -> str:
    style = first_element_attribute(card_el, ".house-thumb-meta", "style")
    match = re.search(r"background-image\s*:\s*url\(['\"]?([^'\")]+)", style, re.IGNORECASE)
    if not match:
        return ""
    image_url = match.group(1).strip()
    if image_url.startswith("//"):
        return f"https:{image_url}"
    return normalize_listing_url(VESTIDE_BASE_URL, image_url)
def parse_vestide_card(card_el, index: int) -> dict:
    permalink = normalize_listing_url(
        VESTIDE_BASE_URL,
        first_element_attribute(card_el, "a.house-thumb-click-area", "href"),
    )
    title = first_element_text(card_el, ".house-thumb-title")
    address = first_element_text(card_el, ".house-thumb-content > p")
    price_text = first_element_text(card_el, ".house-thumb-meta-price")
    area_text = first_element_text(card_el, ".house-thumb-meta-surface")
    monthly_rent = parse_eur_decimal(price_text)
    image_url = vestide_background_image(card_el)
    query = parse_qs(urlparse(permalink).query)
    listing_id = (query.get("detailId") or [""])[0]
    return {
        "source": "vestide",
        "platform": "Vestide",
        "group_name": "Vestide",
        "index_in_feed": index,
        "listing_id": listing_id,
        "title": title,
        "address": address,
        "text": clean_post_text(
            "\n".join(
                value
                for value in [
                    title,
                    address,
                    price_text,
                    f"Area: {area_text}" if area_text else "",
                ]
                if value
            )
        ),
        "permalink": permalink,
        "image_urls": [image_url] if image_url else [],
        "monthly_rent_eur": monthly_rent,
        "rent_text": price_text,
        "total_monthly_cost_eur": monthly_rent,
        "area_text": area_text,
    }
def extract_simple_listing_feed(
    driver,
    source_label: str,
    feed_url: str,
    card_selector: str,
    card_parser,
) -> list[dict]:
    navigate_with_challenge_handling(
        driver,
        feed_url,
        f"{source_label} feed",
        expected_selector=card_selector,
    )
    wait = WebDriverWait(driver, 30)
    try:
        wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, card_selector)))
    except TimeoutException as error:
        challenged, _ = detect_cloudflare_challenge(driver)
        if challenged:
            save_challenge_screenshot(driver, source_label)
            raise RuntimeError(
                f"{source_label} blocked the automated browser with a security verification page."
            ) from error
        raise
    previous_count = 0
    for _ in range(4):
        cards = driver.find_elements(By.CSS_SELECTOR, card_selector)
        if len(cards) == previous_count and cards:
            break
        previous_count = len(cards)
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        time.sleep(random.uniform(0.8, 1.5))
    cards = driver.find_elements(By.CSS_SELECTOR, card_selector)
    safe_print(f"[INFO] Found {len(cards)} {source_label} listing cards.")
    posts = []
    seen_urls = set()
    for index, card in enumerate(cards, start=1):
        try:
            post = card_parser(card, index)
        except StaleElementReferenceException:
            continue
        except Exception as error:
            safe_print(f"[WARN] Could not parse {source_label} card {index}: {error}")
            continue
        permalink = post.get("permalink") or ""
        if not permalink or permalink in seen_urls:
            continue
        seen_urls.add(permalink)
        posts.append(post)
    return posts
def save_simple_listing_source(
    posts: list[dict],
    source_label: str,
    seen_db_path: Path,
    output_all: Path,
    output_new: Path,
) -> tuple[list[dict], list[dict]]:
    seen, all_posts, new_posts = split_new_posts(posts, seen_db_path)
    remember_new_posts(seen, new_posts)
    save_seen_db(seen, seen_db_path)
    output_all.write_text(json.dumps(all_posts, ensure_ascii=False, indent=2), "utf-8")
    output_new.write_text(json.dumps(new_posts, ensure_ascii=False, indent=2), "utf-8")
    safe_print(f"[INFO] Saved {source_label} all listings to {output_all}")
    safe_print(f"[INFO] Saved {source_label} new listings to {output_new}")
    safe_print(f"[INFO] {source_label} extracted {len(all_posts)} listings ({len(new_posts)} NEW).")
    return all_posts, new_posts
def scrape_vestide(driver):
    posts = extract_simple_listing_feed(
        driver,
        "Vestide",
        VESTIDE_FEED_URL,
        "article.house-thumb",
        parse_vestide_card,
    )
    return save_simple_listing_source(
        posts,
        "Vestide",
        VESTIDE_SEEN_DB_PATH,
        VESTIDE_OUTPUT_ALL,
        VESTIDE_OUTPUT_NEW,
    )

# ---------- Label new posts ----------
def label_new_posts(scraped_posts, seen_db_path: Path = SEEN_DB_PATH):
    seen, scraped_posts, new_posts = split_new_posts(scraped_posts, seen_db_path)
    remember_new_posts(seen, new_posts)
    save_seen_db(seen, seen_db_path)
    return scraped_posts, new_posts


# ---------- Main ----------
def scrape_facebook(driver):
    navigate_with_challenge_handling(
        driver,
        GROUPS_FEED_URL,
        "Facebook groups feed",
    )
    human_delay(3.0, 6.0)

    scraped_posts = extract_posts_incremental(driver)
    all_posts, new_posts = label_new_posts(scraped_posts)

    safe_print(f"\nExtracted {len(all_posts)} Facebook posts ({len(new_posts)} NEW).")

    OUTPUT_ALL.write_text(json.dumps(all_posts, ensure_ascii=False, indent=2), "utf-8")
    OUTPUT_NEW.write_text(json.dumps(new_posts, ensure_ascii=False, indent=2), "utf-8")

    safe_print(f"Saved all posts to {OUTPUT_ALL}")
    safe_print(f"Saved new posts to {OUTPUT_NEW}")

    return all_posts, new_posts


def main():
    delay = random.uniform(0, 3)
    safe_print(f"[INFO] Humanized startup delay: {delay:.2f}s")
    time.sleep(delay)

    if KILL_EXISTING_CHROME:
        kill_chrome_processes()

    driver = get_driver()
    try:
        try:
            scrape_facebook(driver)
        except Exception as e:
            safe_print(f"[ERROR] Facebook scraping failed: {e}")

        try:
            scrape_kamernet(driver)
        except Exception as e:
            safe_print(f"[ERROR] Kamernet scraping failed: {e}")

        try:
            scrape_vestide(driver)
        except Exception as e:
            safe_print(f"[ERROR] Vestide scraping failed: {e}")
            VESTIDE_OUTPUT_NEW.write_text("[]", encoding="utf-8")

    finally:
        try:
            driver.quit()
        except Exception:
            pass


if __name__ == "__main__":
    main()
