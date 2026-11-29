"""The real pages in a browser: journeys, axe (WCAG 2.2 AA), phone widths, keyboard, console."""

import re
from collections.abc import Callable
from datetime import datetime
from functools import cache
from importlib.resources import files
from typing import Any

import pytest
from playwright.sync_api import ConsoleMessage, Page, expect

from app.domain.readings import IST
from tests.e2e.conftest import LiveApp, NewPage

pytestmark = pytest.mark.e2e

WCAG_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]
MORNING = datetime(2026, 11, 23, 9, 30, tzinfo=IST)


def open_today(page: Page) -> None:
    page.goto("/")
    page.get_by_role("button", name="Delhi family").click()
    expect(page.locator("#how-slot .how")).to_be_attached(timeout=15_000)


def open_today_without_waiting(page: Page) -> None:
    page.goto("/")
    page.get_by_role("button", name="Delhi family").click()
    page.wait_for_url("**/today")


def _start(page: Page) -> None:
    page.goto("/")


def open_form(page: Page) -> None:
    page.goto("/")
    page.get_by_text("Set up your household").click()


def _start_with_errors(page: Page) -> None:
    open_form(page)
    page.get_by_role("button", name="See today's plan").click()
    expect(page.get_by_role("alert")).to_contain_text("Choose a place from the list")


def _today_with_answer(page: Page) -> None:
    open_today(page)
    page.get_by_label("Your question").fill("Can Aarav play at 5 pm?")
    page.get_by_role("button", name="Ask", exact=True).click()
    expect(page.locator("#answer")).to_contain_text("The assistant is not available right now")


def _today_with_a_ticked_step(page: Page) -> None:
    open_today(page)
    button = page.locator("#log-swap-1")
    button.click()
    expect(page.locator("#week-status")).to_have_text("Logged: Asha went by bus.")
    expect(page.locator("#log-swap-1")).to_have_attribute("aria-disabled", "true")
    expect(page.locator("#log-swap-1")).to_have_text("Logged")
    expect(page.locator("#log-swap-1")).to_be_focused()


STATES: dict[str, Callable[[Page], None]] = {
    "start": _start,
    "start with errors": _start_with_errors,
    "today": open_today,
    "today with an answer": _today_with_answer,
    "today with a ticked step": _today_with_a_ticked_step,
}


@cache
def _axe_source() -> str:
    return (files("axe_playwright_python") / "axe.min.js").read_text(encoding="utf-8")


def axe_violations(page: Page) -> list[str]:
    """Run axe-core's WCAG 2.2 A/AA rules, with every collapsed panel opened first."""
    page.evaluate("document.querySelectorAll('details').forEach(d => { d.open = true; })")
    page.evaluate(_axe_source())
    results: dict[str, Any] = page.evaluate(
        "tags => axe.run(document, {runOnly: {type: 'tag', values: tags}})", WCAG_TAGS
    )
    return [
        f"{v['id']} ({v['impact']}): {v['help']} at {[n['target'] for n in v['nodes']][:3]}: "
        f"{v['nodes'][0]['any'][0]['message'] if v['nodes'][0]['any'] else ''}"
        for v in results["violations"]
    ]


@pytest.mark.parametrize("width", [375, 1280])
@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("state", STATES)
def test_no_axe_violations(new_page: NewPage, state: str, scheme: str, width: int) -> None:
    page = new_page(color_scheme=scheme, viewport={"width": width, "height": 900})
    STATES[state](page)
    assert axe_violations(page) == []


def test_no_axe_violations_on_a_morning_sky(new_page: NewPage, live: LiveApp) -> None:
    live.at(MORNING)
    page = new_page(color_scheme="light")
    open_today(page)
    expect(page.locator("html")).to_have_attribute("data-phase", "morning")
    assert axe_violations(page) == []


@pytest.mark.parametrize("state", STATES)
def test_no_horizontal_scrolling_at_320px(new_page: NewPage, state: str) -> None:
    page = new_page(viewport={"width": 320, "height": 800})
    STATES[state](page)
    assert page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0


def test_the_plan_loads_as_steps_with_its_provenance(new_page: NewPage) -> None:
    page = new_page()
    open_today(page)
    expect(page.locator(".step-next")).to_have_count(1)
    expect(page.get_by_text("Standard advice (not AI-generated)")).to_be_visible()
    expect(page.locator("#plan-status")).to_have_text("Today's plan is ready.")
    expect(page.get_by_text("Sample household: Delhi family")).to_be_visible()


def test_skip_link_is_first_and_moves_focus_to_main(new_page: NewPage) -> None:
    page = new_page()
    page.goto("/")
    page.keyboard.press("Tab")
    skip = page.get_by_role("link", name="Skip to content")
    expect(skip).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.locator("#main")).to_be_focused()


def test_console_is_clean_in_every_state(new_page: NewPage) -> None:
    """No script errors or CSP violations; the 422 page may log its status."""
    page = new_page()
    problems: list[str] = []

    def record(message: ConsoleMessage) -> None:
        if message.type in {"error", "warning"} and "Failed to load resource" not in message.text:
            problems.append(message.text)

    page.on("console", record)
    page.on("pageerror", lambda error: problems.append(str(error)))
    for build in STATES.values():
        build(page)
    assert problems == []


def test_typing_a_place_offers_matches_and_the_pick_is_kept(new_page: NewPage) -> None:
    page = new_page()
    open_form(page)
    page.get_by_label("Town, city or locality").press_sequentially("Andheri", delay=20)
    choices = page.get_by_role("group", name="Which Andheri?")
    expect(choices.get_by_role("radio")).to_have_count(4)  # the duplicate village is listed once
    choices.get_by_label("Andheri, Sirmaur, Himachal Pradesh").first.check()
    page.get_by_role("button", name="See today's plan").click()  # no people yet: an error
    expect(page.locator(".errors")).to_be_visible()
    expect(page.get_by_label("Andheri, Sirmaur, Himachal Pradesh").first).to_be_checked()
    page.get_by_label("Name").first.fill("Asha")
    page.get_by_role("button", name="See today's plan").click()
    expect(page.locator(".place-line")).to_contain_text("Andheri, Sirmaur, Himachal Pradesh")


def test_use_my_location_names_the_place_found(new_page: NewPage) -> None:
    page = new_page(
        geolocation={"latitude": 28.6139, "longitude": 77.2090}, permissions=["geolocation"]
    )
    open_form(page)
    page.get_by_label("Town, city or locality").fill("Andheri")
    page.get_by_role("button", name="Use my location").click()
    expect(page.locator("#locate-status")).to_contain_text("Found: Your location, near Delhi")
    expect(page.get_by_label("Town, city or locality")).to_have_value("")
    page.get_by_label("Town, city or locality").fill("Lucknow")
    expect(page.locator("#locate-status")).to_contain_text("Using the place you type")


def test_a_refused_location_says_what_to_do(new_page: NewPage) -> None:
    page = new_page()
    open_form(page)
    page.get_by_role("button", name="Use my location").click()
    expect(page.locator("#locate-status")).to_contain_text("Location permission was not given")
    expect(page.get_by_role("button", name="Use my location")).to_be_enabled()


def test_colours_change_without_reloading_the_page(new_page: NewPage) -> None:
    page = new_page()
    open_today(page)
    page.evaluate("window.notReloaded = true; document.getElementById('sky').dataset.kept = '1'")
    # The clock is at dusk, already a dark sky: choosing dark keeps the band as it is.
    page.get_by_role("button", name="Dark", exact=True).click()
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    expect(page.get_by_role("button", name="Dark", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(page.locator("#sky-note")).to_contain_text("You chose dark colours")
    expect(page.locator("html")).to_have_attribute("data-phase", "dusk")
    expect(page.locator("#sky")).to_have_attribute("data-kept", "1")
    # Light is a different sky, so the band is drawn again.
    page.get_by_role("button", name="Light", exact=True).click()
    expect(page.locator("html")).to_have_attribute("data-phase", "morning")
    expect(page.locator("#sky")).not_to_have_attribute("data-kept", "1")
    assert page.evaluate("window.notReloaded") is True


def test_on_a_phone_one_button_moves_through_the_colours(new_page: NewPage) -> None:
    page = new_page(viewport={"width": 390, "height": 844})
    open_today(page)
    page.evaluate("window.notReloaded = true")
    cycle = page.locator("button.cycle")
    expect(cycle).to_contain_text("Change to Light")
    cycle.click()
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    expect(page.locator("button.cycle")).to_contain_text("Change to Dark")
    page.locator("button.cycle").click()
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    expect(page.locator("html")).to_have_attribute("data-phase", "dusk")
    assert page.evaluate("window.notReloaded") is True


def test_todays_air_can_be_shared_with_a_group(new_page: NewPage) -> None:
    page = new_page(permissions=["clipboard-read", "clipboard-write"])
    open_today(page)
    share = page.get_by_role("button", name="Share today's air")
    expect(share).to_be_visible()
    share.click()
    expect(page.locator("#share-status")).to_contain_text("Copied")
    copied = page.evaluate("navigator.clipboard.readText()")
    assert copied.startswith("Air today in") and "CPCB, measured" in copied


def test_a_failed_plan_says_so_instead_of_waiting_for_ever(new_page: NewPage) -> None:
    page = new_page()
    page.route("**/today/plan*", lambda route: route.fulfill(status=500, body="down"))
    open_today_without_waiting(page)
    expect(page.locator("#plan [role=alert]")).to_contain_text(
        "Today's plan could not be written just now"
    )
    expect(page.locator("#plan .steps")).to_have_count(0)


def test_the_colour_switch_keeps_keyboard_focus(new_page: NewPage) -> None:
    page = new_page()
    open_today(page)
    dark = page.get_by_role("button", name="Dark", exact=True)
    dark.focus()
    page.keyboard.press("Enter")
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    expect(page.get_by_role("button", name="Dark", exact=True)).to_be_focused()


def test_form_errors_take_focus_and_point_at_their_fields(new_page: NewPage) -> None:
    page = new_page()
    open_form(page)
    page.get_by_role("button", name="See today's plan").click()
    summary = page.get_by_role("alert")
    expect(summary).to_be_focused()
    place, name = page.locator("#place_query"), page.locator("#m0_name")
    expect(place).to_have_attribute("aria-invalid", "true")
    expect(place).to_have_attribute("aria-describedby", "error-1")
    expect(name).to_have_attribute("aria-invalid", "true")
    expect(page.locator("#m1_name")).not_to_have_attribute("aria-invalid", "true")
    summary.get_by_role("link", name="Add at least one person, with a name.").click()
    expect(page).to_have_url(re.compile(r"#m0_name$"))
