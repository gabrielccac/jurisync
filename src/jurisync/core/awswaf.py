"""AWS WAF image CAPTCHA ("Vamos confirmar que você é humano") in front of a portal.

Some portals (TJES PJe 1G) answer every request with HTTP 405 and an AWS WAF page that
asks the visitor to pick images in a 3x3 grid. A headless browser opens the page, a
vision model on OpenRouter picks the tiles that match the instruction, and once the
WAF accepts the answer it sets an ``aws-waf-token`` cookie. That cookie is copied into
the HTTP session, which then reaches the portal like any other.

The approach follows gabrielccac/captcha-solver (tiles + instruction -> JSON array of
tile numbers). The OpenRouter key comes from ``JURISYNC_CAPTCHA_API_KEY``, a machine setting shared by every
office on this computer, or else the office's own ``OPENROUTER_API_KEY``; ``JURISYNC_CAPTCHA_MODEL`` overrides the
default model.
"""

import io
import json
import logging
import os
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from curl_cffi.requests import Response, Session

from jurisync.core import browser_worker, captcha, credentials
from jurisync.core.session_pool import LoginFailed

log = logging.getLogger("jurisync.awswaf")

if TYPE_CHECKING:
    from PIL.Image import Image

DEFAULT_MODEL = "meta/muse-spark-1.3"
TOKEN_COOKIE = "aws-waf-token"
MAX_PUZZLES = 6

PROMPT = (
    "You solve an AWS WAF image CAPTCHA. The instruction (Brazilian Portuguese) is: {instruction!r}. "
    "The images below are the 3x3 grid tiles in row-major order (1=top-left, 9=bottom-right). "
    "Decide which tiles match the instruction and reply with ONLY a JSON array of tile numbers "
    "(1-9), e.g. [1,5,6]. No other text."
)

_STATE_JS = """
const root = document.querySelector('#captcha-container');
if (!root) return {state: 'gone'};
const status = [...root.querySelectorAll('[role=status]')].map(e => e.innerText).join(' ');
const alert = [...root.querySelectorAll('[role=alert]')].filter(e => e.offsetParent).map(e => e.innerText).join(' ');
const canvas = root.querySelector('canvas');
const start = root.querySelector('#amzn-captcha-verify-button');
return {
  state: canvas && canvas.offsetParent ? 'grid' : (start && start.offsetParent ? 'start' : 'loading'),
  status: status, alert: alert,
  text: root.innerText.slice(0, 400),
};
"""


def captcha_api_key() -> str:
    """The OpenRouter key that pays for CAPTCHA answers: the shared machine key, else the office's own."""
    return credentials.machine("JURISYNC_CAPTCHA_API_KEY") or credentials.env("OPENROUTER_API_KEY")


def is_challenge(response: Response) -> bool:
    """True when a response is the AWS WAF CAPTCHA page instead of the portal."""
    if response.status_code not in (202, 405):
        return False
    text = response.text[:4000]
    return "awswaf.com" in text and "captcha" in text.lower()


def _instruction(text):
    match = re.search(r"(Escolha[^\n]+|Choose[^\n]+|Select[^\n]+)", text)
    return match.group(1).strip() if match else ""


def _tiles(png):
    from PIL import Image

    image = Image.open(io.BytesIO(png)).convert("RGB")
    width, height = image.size
    tiles = []
    for row in range(3):
        for col in range(3):
            box = (col * width // 3, row * height // 3, (col + 1) * width // 3, (row + 1) * height // 3)
            tiles.append(image.crop(box))
    return tiles


def pick_tiles(
    instruction: str, tiles: Sequence["Image"], *, api_key: str, model: str, timeout: float = 90
) -> list[int]:
    """Ask the vision model which of the 9 tiles match; return 0-based indices."""
    content: list[dict] = [{"type": "text", "text": PROMPT.format(instruction=instruction)}]
    for index, tile in enumerate(tiles, 1):
        jpeg = captcha.picture64(tile, "JPEG", scale=2, quality=90)
        content.append({"type": "text", "text": f"Tile {index}:"})
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + jpeg}})
    reply = captcha.ask(content, api_key=api_key, model=model, timeout=timeout)
    match = re.search(r"\[[\d,\s]*\]", reply)
    if not match:
        raise LoginFailed("CAPTCHA model reply has no tile list", reason="captcha")
    return sorted({int(value) - 1 for value in json.loads(match.group(0)) if 1 <= int(value) <= 9})


def _wait_state(driver, wanted, timeout=20):
    deadline = time.monotonic() + timeout
    state = {}
    while time.monotonic() < deadline:
        try:
            state = driver.execute_script(_STATE_JS)
        except Exception:  # noqa: BLE001 - the page is reloading after the voucher was accepted
            state = {"state": "loading"}  # the page is reloading after the voucher was accepted
        if state.get("state") in wanted:
            return state
        time.sleep(0.5)
    return state


def solve(
    url: str,
    *,
    api_key: str | None = None,
    model: str | None = None,
    max_puzzles: int = MAX_PUZZLES,
    debug_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Pass the WAF CAPTCHA at ``url`` in a headless browser; return its cookies."""
    api_key = api_key or captcha_api_key()
    if not api_key:
        raise LoginFailed(
            "The portal shows an AWS WAF CAPTCHA: set JURISYNC_CAPTCHA_API_KEY (or OPENROUTER_API_KEY) to solve it",
            reason="captcha",
        )
    model = model or credentials.machine("JURISYNC_CAPTCHA_MODEL") or DEFAULT_MODEL
    return browser_worker.run(
        _solve,
        url,
        api_key,
        model,
        max_puzzles,
        os.path.abspath(debug_dir) if debug_dir else None,
        timeout=90 + 120 * max(0, max_puzzles),
        failure=TimeoutError("Timed out waiting for the AWS WAF browser worker"),
    )


def _solve(url, api_key, model, max_puzzles, debug_dir):
    from seleniumbase import Driver

    driver = Driver(uc=True, headless=True, locale="pt-BR")
    try:
        driver.set_window_size(1280, 900)
        driver.get(url)
        state = _wait_state(driver, {"start", "grid", "gone"})
        if state.get("state") == "start":
            driver.execute_script("document.querySelector('#amzn-captcha-verify-button').click()")
            state = _wait_state(driver, {"grid", "gone"})
        for puzzle in range(1, max_puzzles + 1):
            if state.get("state") == "gone":
                break
            if state.get("state") != "grid":
                raise LoginFailed("AWS WAF CAPTCHA grid did not load", reason="captcha")
            time.sleep(1)  # the canvas paints after the element appears
            instruction = _instruction(driver.execute_script(_STATE_JS).get("text", ""))
            canvas = driver.find_element("css selector", "#captcha-container canvas")
            picks = pick_tiles(instruction, _tiles(canvas.screenshot_as_png), api_key=api_key, model=model)
            log.info("AWS WAF puzzle %d: %r -> tiles %s", puzzle, instruction, [index + 1 for index in picks])
            buttons = driver.find_elements("css selector", "#captcha-container button[role=checkbox]")
            for index in picks:
                buttons[index].click()
                time.sleep(0.3)
            confirm = next(
                button
                for button in driver.find_elements("css selector", "#captcha-container button")
                if button.text.strip() in ("Confirmar", "Confirm")
            )
            if debug_dir:
                driver.save_screenshot(f"{debug_dir}/waf-{puzzle}-picked.png")
            confirm.click()
            time.sleep(3)
            state = _wait_state(driver, {"grid", "gone"}, timeout=20)
            if debug_dir:
                driver.save_screenshot(f"{debug_dir}/waf-{puzzle}-after.png")
                log.info("AWS WAF after puzzle %d: %s", puzzle, {k: state.get(k) for k in ("state", "status", "alert")})
        # The accepted voucher reloads the page into the portal; the challenge's own token alone is not enough.
        final = _wait_state(driver, {"gone"}, timeout=15)
        if debug_dir:
            driver.save_screenshot(f"{debug_dir}/waf-final.png")
            log.info("AWS WAF final: %s; token=%s", final.get("state"), _token(driver))
        if final.get("state") != "gone" or not _token(driver):
            raise LoginFailed("AWS WAF CAPTCHA was not accepted", reason="captcha")
        return _all_cookies(driver)
    finally:
        driver.quit()


def _all_cookies(driver):
    # get_cookies() only covers the current page's domain, and the solved page has moved on to the SSO.
    return driver.execute_cdp_cmd("Network.getAllCookies", {})["cookies"]


def _token(driver):
    return any(cookie.get("name") == TOKEN_COOKIE for cookie in _all_cookies(driver))


def apply[S: Session](session: S, cookies: Iterable[Mapping[str, Any]]) -> S:
    """Copy the WAF token cookie(s) from the browser into a curl_cffi session."""
    return captcha.copy_cookies(session, (cookie for cookie in cookies if cookie.get("name") == TOKEN_COOKIE))
