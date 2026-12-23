import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import psutil
import pytest
from icalendar import Calendar
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def live_server(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    environment = os.environ | {
        "INTERLINK_ORIGIN": origin,
        "INTERLINK_IDENTITY": "local",
        "INTERLINK_CALENDAR": "ics",
        "INTERLINK_DATABASE": str(tmp_path / "browser.sqlite3"),
    }
    with (tmp_path / "server.log").open("w+", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "app.py")], env=environment, stdout=log, stderr=log
        )
        try:
            for _ in range(100):
                try:
                    if httpx.get(origin + "/health", timeout=1, trust_env=False).status_code == 200:
                        break
                except httpx.TransportError:
                    time.sleep(0.1)
            else:
                log.seek(0)
                pytest.fail(log.read())
            yield origin
        finally:
            children = psutil.Process(proc.pid).children(recursive=True)
            for child in reversed(children):
                child.terminate()
            psutil.wait_procs(children, timeout=5)
            proc.terminate()
            proc.wait(timeout=10)


@pytest.mark.skipif(
    not (ROOT / "web/client.js").is_file(), reason="Run npm run build for browser verification."
)
def test_two_browser_contexts(live_server):
    with sync_playwright() as playwright:
        channel = os.getenv("INTERLINK_BROWSER_CHANNEL") or None
        browser = playwright.chromium.launch(channel=channel)
        desktop = browser.new_context(viewport={"width": 1440, "height": 900}, timezone_id="UTC")
        mobile = browser.new_context(
            viewport={"width": 390, "height": 844}, timezone_id="UTC", is_mobile=True
        )
        maya, jon = desktop.new_page(), mobile.new_page()
        failures = []
        unexpected = []
        for page, name in ((maya, "Maya Chen"), (jon, "Jon Bell")):
            page.on("pageerror", lambda error: failures.append(str(error)))
            page.on(
                "request",
                lambda request: (
                    unexpected.append(request.url) if not request.url.startswith(live_server + "/") else None
                ),
            )
            page.goto(live_server)
            page.get_by_role("button", name=f"Continue as {name}").click()
            expect(page.get_by_role("heading", name="Messages")).to_be_visible()

        maya.get_by_role("button", name="New conversation").click()
        expect(maya.get_by_role("dialog", name="New conversation")).to_be_visible()
        maya.keyboard.press("Escape")
        expect(maya.get_by_role("button", name="New conversation")).to_be_focused()
        maya.get_by_role("button", name="New conversation").click()
        maya.get_by_role("button", name="Jon Bell").click()

        def send(page, text):
            page.get_by_role("textbox", name="Message", exact=True).fill(text)
            page.get_by_role("button", name="Send", exact=True).click()

        expect(jon.get_by_role("button", name=re.compile("Maya Chen,"))).to_be_visible()
        send(maya, "I’ve put together the notes for the design review.")
        jon.get_by_role("button", name=re.compile("Maya Chen,")).click()
        expect(
            jon.locator("#messages").get_by_text("I’ve put together the notes", exact=False)
        ).to_be_visible()
        send(jon, "Thanks. Let’s go over the calendar flow while we’re there.")
        expect(maya.locator("#messages").get_by_text("Thanks. Let’s go over", exact=False)).to_be_visible()
        send(maya, "Wednesday afternoon works for me. I’ll send an appointment here.")
        expect(jon.locator("#messages").get_by_text("Wednesday afternoon works", exact=False)).to_be_visible()

        maya.get_by_role("button", name="Propose appointment").click()
        editor = maya.get_by_role("dialog", name="Propose appointment")
        editor.get_by_label("Title").fill("Design review")
        editor.get_by_label("Date and time").fill("2027-01-13T14:30")
        editor.get_by_label("Duration in minutes").fill("45")
        editor.get_by_role("button", name="Send proposal").click()
        jon.get_by_role("button", name="Details", exact=True).click()
        details = jon.get_by_role("dialog", name="Conversation details")
        expect(details.get_by_role("heading", name="Design review")).to_be_visible()
        details.get_by_role("button", name="Accept").click()
        expect(maya.get_by_text("Accepted", exact=True)).to_be_visible()
        with jon.expect_download() as download:
            details.get_by_role("link", name="Download .ics").click()
        path = download.value.path()
        event = Calendar.from_ical(path.read_bytes()).walk("VEVENT")[0]
        assert event.decoded("dtstart").isoformat() == "2027-01-13T14:30:00+00:00"
        jon.keyboard.press("Escape")
        expect(jon.get_by_role("button", name="Details", exact=True)).to_be_focused()
        jon.reload()
        expect(jon.locator("#messages").get_by_text("Thanks. Let’s go over", exact=False)).to_be_visible()
        expect(jon.get_by_role("textbox", name="Message", exact=True)).to_be_focused()
        maya.get_by_role("button", name="Profile").click()
        maya.get_by_role("textbox", name="Bio").fill("Working on the next design review.")
        maya.get_by_role("button", name="Save profile").click()
        expect(maya.get_by_role("dialog", name="Your profile")).to_be_hidden()
        assert maya.evaluate("document.documentElement.scrollWidth") == 1440
        assert jon.evaluate("document.documentElement.scrollWidth") == 390
        screenshots = os.getenv("INTERLINK_SCREENSHOTS")
        if screenshots:
            folder = Path(screenshots)
            folder.mkdir(parents=True, exist_ok=True)
            maya.screenshot(path=folder / "desktop.png")
            jon.screenshot(path=folder / "mobile.png")
            jon.get_by_role("button", name="Details", exact=True).click()
            jon.screenshot(path=folder / "mobile-appointment.png")
            jon.keyboard.press("Escape")
        send(maya, "<img src=x onerror=alert(1)>")
        expect(
            jon.locator("#messages").get_by_text("<img src=x onerror=alert(1)>", exact=False)
        ).to_be_visible()
        assert jon.locator("#messages img").count() == 0
        assert not failures and not unexpected
        browser.close()
