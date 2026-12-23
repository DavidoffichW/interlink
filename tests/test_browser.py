import os
import re
import sqlite3
from contextlib import suppress
from pathlib import Path

import pytest
from icalendar import Calendar
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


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
        expect(jon.get_by_role("button", name="Details, 1 appointment needs your response")).to_be_visible()
        jon.get_by_role("button", name="Back to conversations").click()
        expect(
            jon.get_by_role("button", name=re.compile("Maya Chen,.*1 appointment needs your response"))
        ).to_be_visible()
        jon.get_by_role("button", name=re.compile("^Maya Chen,")).click()
        jon.get_by_role("button", name="Details, 1 appointment needs your response").click()
        details = jon.get_by_role("dialog", name="Conversation details")
        expect(details.get_by_role("heading", name="Design review")).to_be_visible()
        details.get_by_role("button", name="Accept").click()
        expect(maya.get_by_text("Accepted", exact=True)).to_be_visible()
        expect(jon.get_by_role("button", name="Details", exact=True)).to_be_visible()
        with jon.expect_download() as download:
            details.get_by_role("link", name="Download .ics").click()
        path = download.value.path()
        event = Calendar.from_ical(path.read_bytes()).walk("VEVENT")[0]
        assert event.decoded("dtstart").isoformat() == "2027-01-13T14:30:00+00:00"
        jon.keyboard.press("Escape")
        expect(jon.get_by_role("button", name=re.compile("^Details"))).to_be_focused()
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
            jon.get_by_role("button", name=re.compile("^Details")).click()
            jon.screenshot(path=folder / "mobile-appointment.png")
            jon.keyboard.press("Escape")
        send(maya, "<img src=x onerror=alert(1)>")
        expect(
            jon.locator("#messages").get_by_text("<img src=x onerror=alert(1)>", exact=False)
        ).to_be_visible()
        assert jon.locator("#messages img").count() == 0
        jon.get_by_role("button", name="Profile").click()
        jon.get_by_label("Display name").fill("Long" * 20)
        jon.get_by_role("button", name="Save profile").click()
        expect(jon.get_by_role("dialog", name="Your profile")).to_be_hidden()
        send(jon, "long" * 350)
        expect(maya.locator("#messages")).to_contain_text("long" * 350)
        for width, height in [(1440, 900), (1366, 768), (768, 900), (390, 844), (320, 700)]:
            maya.set_viewport_size({"width": width, "height": height})
            assert maya.evaluate("document.documentElement.scrollWidth") == width
            trigger = maya.get_by_role("button", name="Propose appointment")
            trigger.click()
            expect(maya.get_by_role("dialog", name="Propose appointment")).to_be_visible()
            maya.keyboard.press("Escape")
            expect(trigger).to_be_focused()
            if screenshots:
                maya.screenshot(path=folder / f"layout-{width}.png")
        assert not failures and not unexpected
        browser.close()


def test_appointment_draft_does_not_cross_conversations(live_server):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.getenv("INTERLINK_BROWSER_CHANNEL") or None)
        page = browser.new_page()
        page.goto(live_server)
        page.get_by_role("button", name="Continue as Maya Chen").click()

        def open_peer(name):
            page.get_by_role("button", name="New conversation").click()
            page.get_by_role("dialog", name="New conversation").get_by_role("button", name=name).click()

        open_peer("Jon Bell")
        page.get_by_role("button", name="Propose appointment").click()
        page.get_by_label("Title").fill("Jon only")
        page.keyboard.press("Escape")
        open_peer("Riley Park")
        page.get_by_role("button", name="Propose appointment").click()
        expect(page.get_by_label("Title")).to_have_value("")
        browser.close()


@pytest.mark.parametrize("change", ["replace", "logout", "expire"])
def test_shared_browser_invalidates_private_view(live_server, tmp_path, change):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.getenv("INTERLINK_BROWSER_CHANNEL") or None)
        shared = browser.new_context()
        old, other = shared.new_page(), shared.new_page()
        for page in (old, other):
            page.goto(live_server)
            expect(page.get_by_role("button", name="Continue as Riley Park")).to_be_visible()
        old.get_by_role("button", name="Continue as Maya Chen").click()
        old.get_by_role("button", name="New conversation").click()
        old.get_by_role("button", name="Jon Bell").click()
        old.locator("#message").fill("Maya's private history")
        old.get_by_role("button", name="Send", exact=True).click()
        expect(old.locator("#messages")).to_contain_text("Maya's private history")
        old.get_by_role("button", name="Propose appointment").click()
        old.get_by_label("Title").fill("Maya's appointment")
        old.get_by_label("Date and time").fill("2027-01-13T14:30")
        old.get_by_role("button", name="Send proposal").click()
        expect(old.get_by_text("Maya's appointment", exact=True)).to_be_visible()
        old.locator("#message").fill("Maya's unsent draft")
        old.get_by_role("button", name="Profile").click()
        old.get_by_label("Bio").fill("Maya's unsaved bio")
        profile = old.request.get(f"{live_server}/api/me")
        old_context = profile.headers.get("x-interlink-context", "baseline")
        channel = old.request.get(f"{live_server}/api/conversations").json()[0]["id"]
        history_path = f"/api/conversations/{channel}/messages"

        if change == "replace":
            expect(other.get_by_role("heading", name="Messages")).to_be_visible()
            assert other.request.post(
                f"{live_server}/auth/local", headers={"Origin": live_server}, data={"name": "Riley Park"}
            ).ok
            assert old.request.get(f"{live_server}/api/me").json()["name"] == "Riley Park"
            assert old.request.get(f"{live_server}{history_path}").status == 404
            assert (
                old.request.patch(
                    f"{live_server}/api/me?callback=true",
                    headers={"Origin": live_server, "X-Interlink-Context": old_context},
                    data={"name": "Wrong account", "bio": "", "timezone": "UTC"},
                ).status
                == 409
            )
        elif change == "logout":
            other.reload()
            other.get_by_role("button", name="Sign out").click()
            expect(old.get_by_role("heading", name="Sign in")).to_be_visible()
        else:
            with sqlite3.connect(tmp_path / "browser.sqlite3") as database:
                database.execute("UPDATE sessions SET expires=0")
            # Model a page restored by the browser after its server session expires.
            old.evaluate(
                "dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}));"
                "dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}));"
            )
            expect(old.get_by_role("heading", name="Sign in")).to_be_visible()

        expect(old.get_by_role("dialog", name="Your profile")).to_be_hidden()
        expect(old.locator("#messages")).to_be_empty()
        expect(old.locator("#sidebar-details")).to_be_empty()
        expect(old.locator("#dialog-details")).to_be_empty()
        expect(old.locator("#message")).to_have_value("")
        expect(old.locator("#bio")).to_have_value("")
        expect(old.locator("#name")).to_have_value("")
        expect(old.locator("#details")).to_have_text("Details")
        assert old.evaluate("sessionStorage.getItem('interlink-conversation')") is None
        browser.close()


def test_delayed_history_cannot_repopulate_replaced_session(live_server):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.getenv("INTERLINK_BROWSER_CHANNEL") or None)
        shared = browser.new_context()
        old, other = shared.new_page(), shared.new_page()
        old.add_init_script("""{
          const NativeWebSocket = WebSocket;
          window.testSockets = [];
          window.WebSocket = class extends NativeWebSocket {
            constructor(...args) { super(...args); window.testSockets.push(this); }
          };
        }""")
        for page in (old, other):
            page.goto(live_server)
        old.get_by_role("button", name="Continue as Maya Chen").click()
        old.get_by_role("button", name="New conversation").click()
        old.get_by_role("button", name="Jon Bell").click()
        old.locator("#message").fill("Late private evidence")
        old.get_by_role("button", name="Send", exact=True).click()
        expect(old.locator("#messages")).to_contain_text("Late private evidence")
        held = []

        def hold(route):
            if route.request.method == "GET":
                held.append((route, route.fetch()))
            else:
                route.continue_()

        old.route("**/api/conversations/*/messages", hold)
        old.get_by_role("button", name=re.compile("^Jon Bell,")).click()
        old.wait_for_function("!document.querySelector('#messages').textContent")
        assert held and "Late private evidence" in held[0][1].text()
        old_message = held[0][1].json()["messages"][0]

        assert other.request.post(
            f"{live_server}/auth/local", headers={"Origin": live_server}, data={"name": "Riley Park"}
        ).ok
        expect(old.locator("#empty")).to_be_visible()
        route, old_response = held[0]
        with suppress(PlaywrightError):
            route.fulfill(response=old_response)
        old.wait_for_function("window.testSockets[0].readyState === WebSocket.CLOSED")
        old.evaluate(
            """message => window.testSockets[0].dispatchEvent(
          new MessageEvent('message', {data: JSON.stringify({type: 'message', message})}))""",
            old_message,
        )
        assert "Late private evidence" not in old.locator("body").inner_text()
        expect(old.locator("#messages")).to_be_empty()
        browser.close()
