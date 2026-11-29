import json
import re
from collections.abc import Iterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.ai.chain import AIChain
from app.ai.providers import LLMRequest
from app.air.cpcb import CPCB_URL
from app.air.forecast import FORECAST_URL
from app.air.places import GEOCODING_URL
from app.air.weather import WEATHER_URL
from app.config import Settings
from app.domain.readings import IST
from app.main import create_app
from app.services.samples import SAMPLES
from app.web.household_prefill import form_from_household
from app.web.limits import Budget, ClientLimits
from app.web.security import MAX_BODY_BYTES
from app.web.session import saved_haze
from tests.conftest import load_fixture

EVENING = datetime(2026, 11, 23, 18, 30, tzinfo=IST)  # one hour after the recorded reading


class Replies:
    """A model that returns canned JSON, one reply per call."""

    name = "fake:model"

    def __init__(self, *replies: dict[str, Any]) -> None:
        self.replies = [json.dumps(reply) for reply in replies]

    async def generate(self, request: LLMRequest) -> str:
        return self.replies.pop(0)


def make_client(*providers: Any) -> TestClient:
    settings = Settings(_env_file=None, app_env="test", data_gov_api_key=SecretStr("key"))
    app = create_app(settings)
    app.state.services.clock = lambda: EVENING
    app.state.services.ai = AIChain(list(providers))
    return TestClient(app)


def token(client: TestClient, path: str = "/") -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', client.get(path).text)
    assert match is not None
    return match.group(1)


def load_sample(client: TestClient, sample: str = "delhi-family") -> httpx2.Response:
    return client.post(
        "/sample", data={"csrf": token(client), "sample": sample}, follow_redirects=False
    )


@pytest.fixture
def live() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        router.get(CPCB_URL).respond(json=load_fixture("cpcb_talkatora.json"))
        router.get(FORECAST_URL).respond(json=load_fixture("forecast_delhi.json"))
        router.get(WEATHER_URL, name="weather").respond(json=load_fixture("weather_delhi.json"))
        router.get(GEOCODING_URL).respond(json=load_fixture("places_andheri.json"))
        yield router


def test_the_start_page_offers_samples_and_a_form() -> None:
    page = make_client().get("/").text
    assert page.count('name="sample"') == 3
    assert "Bengaluru cyclist" in page
    assert 'name="place_query"' in page
    assert "Continue to today" not in page


def test_posts_without_the_csrf_token_are_refused() -> None:
    client = make_client()
    assert client.post("/sample", data={"sample": "delhi-family"}).status_code == 403
    assert (
        client.post("/sample", data={"sample": "delhi-family", "csrf": "wrong"}).status_code == 403
    )


NETWORK = {"x-vercel-ip-latitude": "19.0900", "x-vercel-ip-longitude": "78.3400"}


def test_a_sample_near_the_visitor_comes_from_their_network() -> None:
    client = make_client()
    assert "Family near you" not in client.get("/").text  # off Vercel: no location headers
    page = client.get("/", headers=NETWORK).text
    assert page.count('name="sample"') == 4
    assert "Family near you" in page and "roughly, from your network" in page
    form = {"csrf": token(client), "sample": "near-you"}
    response = client.post("/sample", data=form, headers=NETWORK, follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (303, "/today")
    assert re.search(r"Continue to today in Near \w", client.get("/").text)


def test_the_near_you_sample_needs_a_location_in_india() -> None:
    client = make_client()
    abroad = {"x-vercel-ip-latitude": "51.5", "x-vercel-ip-longitude": "-0.12"}
    assert "Family near you" not in client.get("/", headers=abroad).text
    form = {"csrf": token(client), "sample": "near-you"}
    response = client.post("/sample", data=form, headers=abroad, follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (303, "/")
    assert "Continue to today" not in client.get("/").text


def test_a_sample_loads_and_unknown_samples_are_404() -> None:
    client = make_client()
    response = load_sample(client)
    assert (response.status_code, response.headers["location"]) == (303, "/today")
    assert "Continue to today in ITO, New Delhi" in client.get("/").text
    assert load_sample(client, "nope").status_code == 404


def test_today_needs_a_household_first() -> None:
    client = make_client()
    assert client.get("/today", follow_redirects=False).headers["location"] == "/"
    assert client.get("/today/plan").status_code == 204


def test_today_shows_the_measured_air_its_source_and_the_estimates(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    page = client.get("/today").text
    assert "AQI 324" in page and "Very Poor" in page
    assert "Measured 23 Nov, 5 pm IST at" in page and "CPCB via data.gov.in" in page
    assert 'data-phase="dusk"' in page and 'data-haze="4"' in page
    assert page.count('class="hr ') == 24
    assert '<i class="key key-clean" aria-hidden="true"></i>Cleanest ' in page
    assert " the cleanest</li>" in page
    assert "With windows shut, the main room" in page
    assert "If Asha went by bus instead" in page
    assert 'hx-get="/today/plan?lang=en"' in page
    assert "Sample household: Delhi family" in page
    assert live.calls.last.request.headers["user-agent"] == "NirmalAir/0.1"


def test_without_a_station_or_forecast_the_page_says_so() -> None:
    client = make_client()
    load_sample(client)
    with respx.mock:
        respx.get(CPCB_URL).respond(json={"records": []})
        respx.get(FORECAST_URL).respond(503)
        respx.get(WEATHER_URL).respond(503)
        page = client.get("/today").text
    assert "No CPCB station near ITO, New Delhi has reported" in page
    assert "The forecast is not available right now" in page
    assert 'data-haze="0"' in page


def test_the_plan_falls_back_to_labelled_standard_advice(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    fragment = client.get("/today/plan").text
    assert "Standard advice (not AI-generated)" in fragment
    assert "Keep today&#39;s walk indoors." in fragment
    assert "How this was generated" in fragment
    assert 'hx-swap-oob="true"' in fragment


def test_an_ai_plan_is_drawn_as_steps_with_its_provenance(live: respx.MockRouter) -> None:
    plan = {
        "items": [
            {
                "slot": "evening",
                "member": "Aarav",
                "action": "Play indoors.",
                "why": "हवा बहुत खराब है।",
                "fact_ids": ["routine_1"],
            },
            {
                "slot": "morning",
                "member": "Dadi",
                "action": "Walk indoors.",
                "why": "दमा है।",
                "fact_ids": ["routine_2"],
            },
            {
                "slot": "morning",
                "member": "Asha",
                "action": "Try the bus.",
                "why": "कम CO₂।",
                "fact_ids": ["swap_1_1"],
            },
            {
                "slot": "evening",
                "member": "Everyone",
                "action": "Keep windows shut.",
                "why": "सबसे खराब समय।",
                "fact_ids": ["windows"],
            },
        ],
    }
    client = make_client(Replies(plan))
    load_sample(client)
    fragment = client.get("/today/plan?lang=hi").text
    assert "Standard advice" not in fragment
    assert fragment.index("Play indoors.") < fragment.index("Earlier today (2)")
    assert "step-next" in fragment and "fake:model" in fragment and "plan-v7" in fragment
    assert "Nothing more is planned" not in fragment


def test_a_hindi_plan_written_in_english_is_sent_back(live: respx.MockRouter) -> None:
    english = {
        "items": [
            {
                "slot": "evening",
                "member": "Aarav",
                "action": "Play indoors.",
                "why": "Very Poor.",
                "fact_ids": ["routine_1"],
            },
            {
                "slot": "morning",
                "member": "Dadi",
                "action": "Walk indoors.",
                "why": "Asthma.",
                "fact_ids": ["routine_2"],
            },
            {
                "slot": "morning",
                "member": "Asha",
                "action": "Try the bus.",
                "why": "Less CO₂.",
                "fact_ids": ["swap_1_1"],
            },
        ],
    }
    client = make_client(Replies(english, english))
    load_sample(client)
    fragment = client.get("/today/plan?lang=hi").text
    assert "Standard advice (not AI-generated)" in fragment
    assert "write in Hindi, in Devanagari script" in fragment
    assert "Hindi (Devanagari script)" not in fragment  # the payload is not echoed raw


def test_ask_answers_from_the_facts_and_checks_the_token(live: respx.MockRouter) -> None:
    answer = {"kind": "answer", "text": "Not today: the air is Very Poor.", "fact_ids": ["air_now"]}
    client = make_client(Replies(answer))
    load_sample(client)
    csrf = token(client, "/today")
    assert client.post("/ask", data={"question": "Can Aarav play?"}).status_code == 403
    fragment = client.post("/ask", data={"question": "Can Aarav play?", "csrf": csrf}).text
    assert "Not today: the air is Very Poor." in fragment and "Can Aarav play?" in fragment
    assert client.post("/ask", data={"question": "x", "csrf": csrf}).status_code == 422


def test_ask_without_a_household_is_empty() -> None:
    client = make_client()
    assert (
        client.post("/ask", data={"question": "Hello there", "csrf": token(client)}).status_code
        == 204
    )


def test_the_ask_fallback_repeats_the_measured_air(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    fragment = client.post("/ask", data={"question": "Can Aarav play?", "csrf": token(client)}).text
    assert "The assistant is not available right now. AQI 324" in fragment


def test_place_suggestions(live: respx.MockRouter) -> None:
    client = make_client()
    assert client.get("/places?place_query=a").text.strip() == ""
    assert 'name="place_index" value="0" checked' in client.get("/places?place_query=Andheri").text
    live.get(GEOCODING_URL).respond(json={"results": []})
    assert "No place in India matches" in client.get("/places?place_query=Zzz").text
    live.get(GEOCODING_URL).respond(500)
    assert "Place search is not answering" in client.get("/places?place_query=Powai").text
    assert 'value="0" checked' in client.get("/places?place_query=Andheri").text  # cached earlier
    second = client.get("/places?place_query=Andheri&chosen=1").text
    assert 'value="1" checked' in second and 'value="0" checked' not in second


def test_a_form_shown_again_keeps_the_place_picked(live: respx.MockRouter) -> None:
    client = make_client()
    page = client.post(
        "/household", data={"csrf": token(client), "place_query": "Andheri", "place_index": "2"}
    )
    assert """hx-vals='{"chosen": "2", "place_query": "Andheri"}'""" in page.text


def household_form(csrf: str, **extra: str) -> dict[str, str]:
    return {
        "csrf": csrf,
        "m0_name": "Meera",
        "m0_role": "senior",
        "m0_lung": "on",
        "r0_member": "Meera",
        "r0_activity": "walk",
        "r0_hour": "6",
        "r0_minutes": "30",
        "home_sqft": "120",
        "home_fuel": "LPG",
        **extra,
    }


def test_a_household_form_saves_with_a_searched_place(live: respx.MockRouter) -> None:
    client = make_client()
    form = household_form(token(client), place_query="Andheri", place_index="1")
    response = client.post("/household", data=form, follow_redirects=False)
    assert response.status_code == 303
    assert "Continue to today in Andheri" in client.get("/").text
    assert "Sample household" not in client.get("/today").text


def test_a_household_form_saves_with_the_browsers_location() -> None:
    client = make_client()
    form = household_form(token(client), geo_lat="28.61", geo_lon="77.21")
    assert client.post("/household", data=form, follow_redirects=False).status_code == 303
    assert "Your location, near Delhi" in client.get("/").text


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"geo_lat": "51.5", "geo_lon": "-0.1"}, "Choose a place from the list"),
        ({"geo_lat": "north", "geo_lon": "77"}, "Choose a place from the list"),
        ({}, "Choose a place from the list"),
        ({"place_query": "Andheri", "place_index": "9"}, "Choose a place from the list"),
        (
            {"geo_lat": "28.6", "geo_lon": "77.2", "m0_name": "M3era"},
            "Person 1 name: use letters, with one space between words",
        ),
    ],
)
def test_household_form_problems_are_shown(
    live: respx.MockRouter, extra: dict[str, str], message: str
) -> None:
    client = make_client()
    response = client.post("/household", data=household_form(token(client), **extra))
    assert response.status_code == 422
    assert message in response.text
    assert 'role="alert"' in response.text


def test_place_search_failure_on_save_asks_for_a_place(live: respx.MockRouter) -> None:
    live.get(GEOCODING_URL).respond(500)
    client = make_client()
    form = household_form(token(client), place_query="Andheri")
    assert client.post("/household", data=form).status_code == 422


def test_the_theme_choice_is_remembered(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    client.post("/theme", data={"csrf": token(client), "theme": "light"})
    page = client.get("/today").text
    assert 'data-theme="light"' in page and 'data-phase="morning"' in page
    client.post("/theme", data={"csrf": token(client), "theme": "dark"})
    # The test clock is at dusk, already a dark sky, so dark keeps it.
    assert 'data-phase="dusk"' in client.get("/today").text


def test_a_colour_that_matches_the_sky_leaves_the_band_alone(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)

    def choose(theme: str) -> httpx2.Response:
        data = {"csrf": token(client, "/today"), "theme": theme}
        return client.post("/theme", data=data, headers={"HX-Request": "true"})

    dark = choose("dark")  # following a dusk sky, so dark changes nothing on screen
    assert dark.headers["HX-Reswap"] == "none" and 'id="sky-note"' in dark.text
    light = choose("light")
    assert "HX-Reswap" not in light.headers
    assert json.loads(light.headers["HX-Trigger"])["theme-change"]["phase"] == "morning"
    assert "HX-Reswap" not in choose("auto").headers


def test_ticking_a_step_updates_this_week(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    page = client.get("/today").text
    assert "This week" in page and 'name="step" value="swap-1"' in page
    csrf = token(client, "/today")
    fragment = client.post("/log", data={"csrf": csrf, "step": "swap-1"}).text
    assert 'aria-disabled="true" aria-label="Logged today: Asha went by bus"' in fragment
    assert "Logged: Asha went by bus." in fragment and 'hx-swap-oob="true"' in fragment
    assert 'aria-label="I did this: Asha went by bus"' not in fragment
    assert "3 kg</span> CO₂ avoided" in fragment
    client.post("/log", data={"csrf": csrf, "step": "swap-1"})
    assert "1 step logged in the last 7 days" in client.get("/today").text


def test_logging_needs_a_real_step_a_token_and_a_household(live: respx.MockRouter) -> None:
    client = make_client()
    assert client.post("/log", data={"csrf": token(client), "step": "swap-1"}).status_code == 204
    load_sample(client)
    csrf = token(client, "/today")
    assert client.post("/log", data={"step": "swap-1"}).status_code == 403
    assert client.post("/log", data={"csrf": csrf, "step": "fly-1"}).status_code == 404


def test_a_new_household_starts_a_new_week(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    client.post("/log", data={"csrf": token(client, "/today"), "step": "swap-1"})
    load_sample(client, "mumbai-commuter")
    assert "0 steps logged" in client.get("/today").text


def test_the_browsers_location_is_named_with_its_station() -> None:
    client = make_client()
    found = client.get("/near?lat=28.6139&lon=77.2090").text
    assert found.startswith("Found: Your location, near Delhi. Nearest CPCB station:")
    assert "outside India" in client.get("/near?lat=51.5&lon=-0.12").text
    assert "could not be read" in client.get("/near").text


JOINT_FAMILY = {
    **{
        f"m{row}_name": name
        for row, name in enumerate(
            ["Dada", "Dadi", "Ravi", "Meena", "Kabir", "Ishita", "Anya", "Chachi"]
        )
    },
    "m0_role": "senior",
    "m0_heart": "on",
    "m1_role": "senior",
    "m1_lung": "on",
    "m4_role": "child",
    "m5_role": "child",
    "m6_role": "child",
    "m7_pregnant": "on",
    **{
        f"r{row}_member": name
        for row, name in enumerate(["dada", " DADI ", "kabir", "Ishita", "Anya", "Ravi"])
    },
    **{f"r{row}_activity": "walk" for row in range(6)},
    **{f"r{row}_hour": "7" for row in range(6)},
    **{f"r{row}_minutes": "30" for row in range(6)},
    **{f"c{row}_member": name for row, name in enumerate(["ravi", "Meena", "Chachi", "Ravi"])},
    **{f"c{row}_mode": "car" for row in range(4)},
    **{f"c{row}_km": "8" for row in range(4)},
    **{f"c{row}_days": "5" for row in range(4)},
    **{f"c{row}_hour": "9" for row in range(4)},
    "home_sqft": "300",
    "home_fuel": "LPG",
    "place_query": "Andheri",
}


def test_an_eight_person_joint_family_with_loose_name_typing_is_saved(
    live: respx.MockRouter,
) -> None:
    client = make_client()
    response = client.post(
        "/household", data={"csrf": token(client), **JOINT_FAMILY}, follow_redirects=False
    )
    assert response.status_code == 303
    page = client.get("/today").text
    assert page.count("I did this") >= 4  # trips and routines moved indoors
    fragment = client.get("/today/plan").text
    assert "Standard advice" in fragment
    assert fragment.count('class="step ') <= 12


def test_names_that_match_nobody_are_named_and_extra_rows_reopen() -> None:
    client = make_client()
    form = {**JOINT_FAMILY, "r5_member": "Ravindra", "geo_lat": "28.6", "geo_lon": "77.2"}
    response = client.post("/household", data={"csrf": token(client), **form})
    assert response.status_code == 422
    assert "Routine 6: &#34;Ravindra&#34; is not one of the people above." in response.text
    assert response.text.count('class="more-rows" open') == 3


def test_a_household_of_just_people_works(live: respx.MockRouter) -> None:
    client = make_client()
    form = {"csrf": token(client), "m0_name": "Asha", "geo_lat": "28.6", "geo_lon": "77.2"}
    assert client.post("/household", data=form, follow_redirects=False).status_code == 303
    page = client.get("/today").text
    assert "Getting around" not in page
    assert "Nothing to tick today" in page
    assert "Standard advice" in client.get("/today/plan").text


def test_errors_are_readable_pages_and_htmx_fragments() -> None:
    client = make_client()
    missing = client.get("/nowhere")
    assert (
        missing.status_code == 404 and "Page not found" in missing.text and "<html" in missing.text
    )
    invalid = client.get("/places?place_query=" + "x" * 61)
    assert invalid.status_code == 422 and "Some of that could not be read" in invalid.text
    expired = client.post(
        "/sample", data={"sample": "delhi-family"}, headers={"HX-Request": "true"}
    )
    assert expired.status_code == 403 and expired.text.startswith(
        '<p class="note" role="alert">The form expired'
    )


def test_today_draws_the_sky_from_the_weather(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    page = client.get("/today").text
    assert '<div class="sky" id="sky" aria-hidden="true">' in page
    assert page.count('class="cloud cloud-') == 2 * 4  # 64% cover: two each side, two drawings
    live.get(WEATHER_URL).respond(json={"current": {"cloud_cover": 95, "precipitation": 3}})
    rainy = make_client()
    load_sample(rainy)
    assert '<div class="sky sky-rain" id="sky" aria-hidden="true">' in rainy.get("/today").text


def test_only_the_today_page_asks_for_the_weather(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    weather = live.routes["weather"]
    client.get("/today/plan")
    assert weather.call_count == 0
    client.get("/today")
    assert weather.call_count == 1


def test_a_too_short_question_says_how_long_to_make_it(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    fragment = client.post(
        "/ask",
        data={"question": "x", "csrf": token(client, "/today")},
        headers={"HX-Request": "true"},
    )
    assert fragment.status_code == 422 and "Please ask in 3 to 200 characters." in fragment.text


def test_a_chosen_theme_is_named_instead_of_the_sky(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    client.post("/theme", data={"csrf": token(client), "theme": "dark"})
    assert "You chose dark colours" in client.get("/today").text


def test_changing_colours_keeps_the_plan_language(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    data = {"csrf": token(client), "theme": "dark", "lang": "hi"}
    response = client.post("/theme", data=data, follow_redirects=False)
    assert response.headers["location"] == "/today?lang=hi"
    english = client.post("/theme", data=data | {"lang": "en"}, follow_redirects=False)
    assert english.headers["location"] == "/today"


def test_colours_change_in_place_with_htmx(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    data = {"csrf": token(client, "/today"), "theme": "dark"}
    response = client.post("/theme", data=data, headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert 'id="sky"' in response.text and 'id="sky-note" hx-swap-oob="true"' in response.text
    assert (
        'id="theme-form"' in response.text
        and 'class="cycle" name="theme" value="auto"' in response.text
    )
    change = json.loads(response.headers["HX-Trigger"])["theme-change"]
    assert change == {"phase": "dusk", "haze": change["haze"], "theme": "dark"}  # dusk stays
    assert 'aria-pressed="true"' in client.get("/today").text.split('value="dark"')[1][:60]


def test_colours_without_a_household_go_back_to_today(live: respx.MockRouter) -> None:
    client = make_client()
    data = {"csrf": token(client), "theme": "light"}
    response = client.post(
        "/theme", data=data, headers={"HX-Request": "true"}, follow_redirects=False
    )
    assert response.status_code == 303


def test_the_colour_change_keeps_the_haze_the_page_was_shown_with(
    live: respx.MockRouter,
) -> None:
    client = make_client()
    load_sample(client)
    data = {"csrf": token(client, "/today"), "theme": "light", "haze": "0"}  # "haze" is ignored
    response = client.post("/theme", data=data, headers={"HX-Request": "true"})
    assert "You chose light colours, dulled by today's Very Poor air." in response.text


def test_a_tampered_haze_in_the_session_is_ignored() -> None:
    assert saved_haze(SimpleNamespace(session={"haze": 9})) == 0  # type: ignore[arg-type]
    assert saved_haze(SimpleNamespace(session={"haze": "4"})) == 0  # type: ignore[arg-type]
    assert saved_haze(SimpleNamespace(session={"haze": 3})) == 3  # type: ignore[arg-type]


def test_a_client_over_the_page_budget_gets_a_readable_429(live: respx.MockRouter) -> None:
    client = make_client()
    client.app.state.services.page_limits = ClientLimits(Budget(2, 60))  # type: ignore[attr-defined]
    assert client.get("/").status_code == 200
    assert client.get("/").status_code == 200
    page = client.get("/")
    assert page.status_code == 429 and "Too many requests" in page.text
    assert "Please wait a minute" in page.text
    fragment = client.get("/places?place_query=Andheri", headers={"HX-Request": "true"})
    assert fragment.status_code == 429 and "<html" not in fragment.text


def test_health_checks_are_not_rate_limited(live: respx.MockRouter) -> None:
    client = make_client()
    client.app.state.services.page_limits = ClientLimits(Budget(1, 60))  # type: ignore[attr-defined]
    assert [client.get("/healthz").status_code for _ in range(3)] == [200, 200, 200]


def test_an_oversized_body_is_refused(live: respx.MockRouter) -> None:
    client = make_client()
    big = {"csrf": token(client), "place_query": "x" * (MAX_BODY_BYTES + 1)}
    response = client.post("/household", data=big)
    assert response.status_code == 413
    assert response.headers["x-content-type-options"] == "nosniff"


def test_a_non_ascii_digit_place_choice_is_refused(
    live: respx.MockRouter,
) -> None:
    client = make_client()
    data = {"csrf": token(client), "place_query": "Andheri", "place_index": "²", "m0_name": "Asha"}
    response = client.post("/household", data=data)
    assert response.status_code == 422 and "Choose a place" in response.text


def test_an_unknown_language_code_falls_back_to_english(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    for code in ("xx", "HI"):
        page = client.get(f"/today?lang={code}")
        assert page.status_code == 200 and 'href="/today?lang=hi"' in page.text


def test_a_saved_household_can_be_edited_and_keeps_its_place(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    page = client.get("/?edit=1").text
    assert '<details class="own-form" open>' in page and "Edit your household" in page
    assert 'value="Asha"' in page and "Saved place: ITO, New Delhi" in page
    form = form_from_household(SAMPLES["delhi-family"].household) | {"home_sqft": "220"}
    saved = client.post("/household", data=form | {"csrf": token(client)}, follow_redirects=False)
    assert saved.status_code == 303
    assert "ITO, New Delhi" in client.get("/today").text
    assert 'name="home_sqft" type="number" min="50" max="1000" value="220"' in client.get("/").text


def test_forgetting_the_household_clears_this_browser(live: respx.MockRouter) -> None:
    client = make_client()
    load_sample(client)
    assert "Forget this household" in client.get("/").text
    client.post("/forget", data={"csrf": token(client)})
    assert client.get("/today", follow_redirects=False).status_code == 303
    assert "Forget this household" not in client.get("/").text


def test_a_trip_with_a_distance_but_nobody_named_is_an_error(live: respx.MockRouter) -> None:
    client = make_client()
    data = {"csrf": token(client), "place_query": "Andheri", "m0_name": "Asha", "c0_km": "10"}
    response = client.post("/household", data=data)
    assert response.status_code == 422 and "Trip 1: who makes this trip?" in response.text
