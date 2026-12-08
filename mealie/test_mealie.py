"""Tests for the Mealie plugin (plugin contract 1.0).

Needs a calvin checkout for the `app.*` imports (see AGENTS.md):
    PYTHONPATH="<this repo>:<calvin>/backend" \
        <calvin>/backend/.venv/bin/python -m pytest <this repo>/mealie
"""

import hashlib
import importlib.util
import types
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

try:
    from app.plugins.definitions import PluginMetadata
    from app.plugins.loader import PluginLoader
    from app.plugins.protocols import ServicePlugin
except ImportError as e:  # pragma: no cover
    pytest.skip(f"Backend dependencies not available: {e}", allow_module_level=True)


def _load_plugin_module():
    plugin_path = Path(__file__).parent / "plugin.py"
    spec = importlib.util.spec_from_file_location("mealie_plugin_under_test", plugin_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mealie_module = _load_plugin_module()
MealieServicePlugin = mealie_module.MealieServicePlugin


@pytest.fixture
async def plugin():
    """A configured plugin instance (no HTTP client yet)."""
    instance = MealieServicePlugin(plugin_id="mealie-test", name="Mealie", enabled=True)
    await instance.configure(
        {
            "mealie_url": "http://mealie.local:9000/",
            "api_token": " test-api-token ",
            "days_ahead": "7",
        }
    )
    return instance


class TestContractShape:
    """The plugin conforms to contract 1.0: one class, declarative metadata."""

    def test_discoverable_by_loader(self):
        loader = PluginLoader()
        module = types.ModuleType("installed_plugin_mealie")
        module.MealieServicePlugin = MealieServicePlugin
        assert loader.register_module(module) == ["mealie"]

    def test_no_module_level_hooks(self):
        for hook in (
            "register_plugin_types",
            "create_plugin_instance",
            "handle_plugin_config_update",
        ):
            assert not hasattr(mealie_module, hook), hook

    def test_metadata(self):
        md = MealieServicePlugin.metadata
        assert isinstance(md, PluginMetadata)
        assert md.type_id == "mealie"
        assert md.instance_identity == ["mealie_url", "layout"]
        assert md.default_display_schema()["kind"] == "card-grid"
        required = {
            key
            for key, field in md.instance_config_schema.items()
            if (field.get("ui") or {}).get("validation", {}).get("required")
        }
        assert required == {"mealie_url", "api_token"}

    def test_is_service_plugin(self):
        assert issubclass(MealieServicePlugin, ServicePlugin)


class TestConfig:
    async def test_config_normalization_and_accessors(self, plugin):
        assert plugin.mealie_url == "http://mealie.local:9000"  # trailing slash trimmed
        assert plugin.api_token == "test-api-token"  # whitespace trimmed
        assert plugin.days_ahead == 7  # "7" converted by schema type

    async def test_validate_config(self):
        good = {"mealie_url": "http://mealie.local:9000", "api_token": "tok"}
        assert await MealieServicePlugin.validate_config(good) is True
        assert await MealieServicePlugin.validate_config({**good, "api_token": ""}) is False
        assert await MealieServicePlugin.validate_config({**good, "mealie_url": "ftp://x"}) is False
        assert await MealieServicePlugin.validate_config({**good, "days_ahead": 99}) is False

    def test_instance_identity_stable_per_server(self):
        config = {"mealie_url": "http://mealie.local:9000", "api_token": "a"}
        other = {"mealie_url": "http://other:9000", "api_token": "a"}
        assert MealieServicePlugin.instance_id_for(config) == MealieServicePlugin.instance_id_for(
            {**config, "api_token": "b"}
        )
        assert MealieServicePlugin.instance_id_for(config) != MealieServicePlugin.instance_id_for(
            other
        )

    async def test_initialize_requires_url_and_token(self):
        instance = MealieServicePlugin("mealie-x", "Mealie")
        await instance.configure({"mealie_url": "", "api_token": ""})
        with pytest.raises(ValueError):
            await instance.initialize()


class TestInstanceIdentity:
    """One server can carry a Week and a Tonight-first instance; ids stay put."""

    URL = "http://mealie.local:9000"

    def test_two_layouts_on_one_server_are_two_instances(self):
        week = MealieServicePlugin.instance_id_for({"mealie_url": self.URL, "layout": "week"})
        tonight = MealieServicePlugin.instance_id_for({"mealie_url": self.URL, "layout": "tonight"})
        assert week != tonight

    def test_same_server_and_layout_update_the_one_instance(self):
        config = {"mealie_url": self.URL, "layout": "tonight", "api_token": "a"}
        edited = {**config, "api_token": "b", "days_ahead": 3}
        assert MealieServicePlugin.instance_id_for(config) == (
            MealieServicePlugin.instance_id_for(edited)
        )

    def test_a_saved_week_instance_keeps_its_id(self):
        # Mealie 2.2.0 identified an instance by its server alone. A saved
        # instance has no layout key yet, so it is Week and must keep that id.
        legacy = "mealie-" + hashlib.md5(
            self.URL.encode(), usedforsecurity=False
        ).hexdigest()[:8]
        assert MealieServicePlugin.instance_id_for({"mealie_url": self.URL}) == legacy
        assert (
            MealieServicePlugin.instance_id_for({"mealie_url": self.URL, "layout": "week"}) == legacy
        )


class TestFetchShaping:
    """fetch() output binds to the card-grid display schema."""

    def test_groups_entries_into_day_cards(self):
        instance = MealieServicePlugin("mealie-x", "Mealie")
        instance.config = {"mealie_url": "http://m"}
        today = datetime.now().date()
        tomorrow = today + timedelta(days=1)
        shaped = instance._shape_for_display(
            {
                "items": [
                    {
                        "date": today.isoformat(),
                        "entryType": "dinner",
                        "recipe": {"name": "Pasta", "slug": "pasta"},
                    },
                    {
                        "date": today.isoformat(),
                        "entryType": "lunch",
                        "title": "Leftovers",
                    },
                    {
                        "date": tomorrow.isoformat(),
                        "entryType": "dinner",
                        "recipe": {"name": "Tacos", "slug": "tacos"},
                    },
                ]
            }
        )
        assert [d["title"] for d in shaped["days"]][:2] == ["Today", "Tomorrow"]
        first = shaped["days"][0]["meals"]
        assert {m["name"] for m in first} == {"Pasta", "Leftovers"}
        pasta = next(m for m in first if m["name"] == "Pasta")
        assert pasta["url"] == "http://m/g/home/r/pasta"

    def test_error_passes_through(self):
        instance = MealieServicePlugin("mealie-x", "Mealie")
        shaped = instance._shape_for_display({"items": [], "error": "boom"})
        assert shaped == {"days": [], "error": "boom"}

    async def test_fetch_uses_client(self, plugin, monkeypatch):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"items": []}
        client = AsyncMock()
        client.get.return_value = response
        plugin._client = client
        monkeypatch.setattr(plugin, "_reload_config_from_db", AsyncMock())
        shaped = await plugin.fetch()
        assert [d["meals"] for d in shaped["days"]] == [[]] * 7
        assert client.get.await_count == 1


@pytest.fixture
def server(monkeypatch):
    """A fake Mealie: routes requests through httpx.MockTransport, records them."""

    class Server:
        def __init__(self):
            self.requests: list[httpx.Request] = []
            self.routes = {
                "/api/users/self": (200, {"username": "cook", "groupSlug": "family"}),
                "/api/households/mealplans": (200, {"items": []}),
            }

        def __call__(self, request):
            self.requests.append(request)
            route = self.routes.get(request.url.path, (404, {"detail": "Not Found"}))
            if isinstance(route, Exception):
                raise route
            if isinstance(route, httpx.Response):
                return route
            status, body = route
            if isinstance(body, bytes):
                return httpx.Response(status, content=body)
            if isinstance(body, str):
                return httpx.Response(status, text=body, headers={"content-type": "text/html"})
            return httpx.Response(status, json=body)

        def paths(self):
            return [r.url.path for r in self.requests]

    fake = Server()
    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(fake))

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return fake


@pytest.fixture
def live(plugin, server, monkeypatch):
    """A configured plugin talking to the fake server."""
    monkeypatch.setattr(plugin, "_reload_config_from_db", AsyncMock())
    return plugin


def _entry(offset=0, entry_type="dinner", name="Pasta", slug="pasta", **extra):
    day = datetime.now().date() + timedelta(days=offset)
    return {
        "date": day.isoformat(),
        "entryType": entry_type,
        "recipe": {"name": name, "slug": slug},
        **extra,
    }


def _plan(*entries):
    return (200, {"items": list(entries)})


class TestRequest:
    async def test_range_covers_exactly_days_ahead(self, live, server):
        await live.fetch()
        params = server.requests[0].url.params
        today = datetime.now().date()
        assert params["start_date"] == today.isoformat()
        assert params["end_date"] == (today + timedelta(days=6)).isoformat()

    async def test_asks_for_every_entry_not_the_first_page(self, live, server):
        await live.fetch()
        assert server.requests[0].url.params["perPage"] == "-1"

    async def test_sends_bearer_token_and_keeps_a_subpath(self, server, monkeypatch):
        instance = MealieServicePlugin("mealie-x", "Mealie")
        await instance.configure({"mealie_url": " http://h.local/mealie/ ", "api_token": "tok"})
        monkeypatch.setattr(instance, "_reload_config_from_db", AsyncMock())
        await instance.fetch()
        request = server.requests[0]
        assert str(request.url).startswith("http://h.local/mealie/api/households/mealplans?")
        assert request.headers["authorization"] == "Bearer tok"

    async def test_saved_group_id_is_accepted_but_not_sent(self, live, server):
        await live.configure({**live.config, "group_id": "abc"})
        await live.fetch()
        assert "group_id" not in server.requests[0].url.params

    async def test_falls_back_to_the_mealie_1x_endpoint(self, live, server):
        del server.routes["/api/households/mealplans"]
        server.routes["/api/groups/mealplans"] = _plan(_entry())
        shaped = await live.fetch()
        assert shaped["days"][0]["meals"][0]["name"] == "Pasta"


class TestRecipeLinks:
    async def test_link_uses_the_users_group(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(_entry())
        first = await live.fetch()
        await live.fetch()
        url = first["days"][0]["meals"][0]["url"]
        assert url == "http://mealie.local:9000/g/family/r/pasta"
        assert server.paths().count("/api/users/self") == 1

    async def test_link_falls_back_to_home_when_group_unknown(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(_entry())
        server.routes["/api/users/self"] = (500, {})
        shaped = await live.fetch()
        assert shaped["days"][0]["meals"][0]["url"].endswith("/g/home/r/pasta")


class TestWhatTheWallShows:
    """The week layout: every day of the range, and states the host words itself."""

    async def test_every_day_is_listed_and_empty_days_keep_their_place(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(_entry(0), _entry(2))
        days = (await live.fetch())["days"]
        assert [bool(d["meals"]) for d in days] == [True, False, True] + [False] * 4
        assert [d["title"] for d in days][:2] == ["Today", "Tomorrow"]

    async def test_each_day_has_a_date_and_only_today_is_marked(self, live):
        days = (await live.fetch())["days"]
        today = datetime.now().date()
        assert days[0]["date"] == today.isoformat()
        assert days[0]["date_label"] == f"{today.day} {today:%b}"
        assert [d["today"] for d in days] == [True] + [False] * 6

    async def test_empty_plan_has_no_rows_and_no_error(self, live):
        shaped = await live.fetch()
        assert len(shaped["days"]) == 7 and not any(d["meals"] for d in shaped["days"])
        assert "error" not in shaped

    async def test_meal_types_are_sentence_case(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(_entry(entry_type="breakfast"))
        assert (await live.fetch())["days"][0]["meals"][0]["type"] == "Breakfast"

    @pytest.mark.parametrize(
        ("route", "expected"),
        [
            ((401, {}), "check the API token"),
            ((403, {}), "permission"),
            ((500, {}), "HTTP 500"),
            ((301, {}), "redirects"),
            ((404, {}), "Mealie version"),
            ((200, "<html>login</html>"), "didn't answer like Mealie"),
            ((200, {"unexpected": True}), "didn't answer like Mealie"),
            (httpx.ConnectError("boom"), "Can't connect"),
            (httpx.ReadTimeout(""), "too long"),
            (RuntimeError("secret internals"), "Something went wrong"),
        ],
    )
    async def test_failure_with_no_earlier_week_is_only_an_error(self, live, server, route, expected):
        server.routes["/api/households/mealplans"] = route
        shaped = await live.fetch()
        assert expected in shaped["error"]
        assert shaped["days"] == [] and "as_of" not in shaped
        assert "boom" not in shaped["error"] and "secret" not in shaped["error"]

    async def test_meals_are_in_meal_order(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(
            _entry(entry_type="snack", name="E"),
            _entry(entry_type="side", name="D"),
            _entry(entry_type="dinner", name="C"),
            _entry(entry_type="breakfast", name="A"),
            _entry(entry_type="lunch", name="B"),
        )
        meals = (await live.fetch())["days"][0]["meals"]
        assert [m["name"] for m in meals] == ["A", "B", "C", "D", "E"]

    async def test_mealie_manual_order_is_kept_within_a_meal(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(
            _entry(name="second", position=1), _entry(name="first", position=0)
        )
        meals = (await live.fetch())["days"][0]["meals"]
        assert [m["name"] for m in meals] == ["first", "second"]

    async def test_mealie_positions_win_over_the_meal_order(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(
            _entry(entry_type="breakfast", name="Breakfast second", position=1),
            _entry(entry_type="dinner", name="Dinner first", position=0),
        )
        meals = (await live.fetch())["days"][0]["meals"]
        assert [m["name"] for m in meals] == ["Dinner first", "Breakfast second"]

    async def test_a_day_with_a_missing_position_uses_the_meal_order(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(
            _entry(entry_type="dinner", name="C", position=0),
            _entry(entry_type="breakfast", name="A"),
        )
        meals = (await live.fetch())["days"][0]["meals"]
        assert [m["name"] for m in meals] == ["A", "C"]

    async def test_days_are_named_and_dated(self, live, server):
        await live.configure({**live.config, "days_ahead": 10})
        days = (await live.fetch())["days"]
        near, far = (datetime.now().date() + timedelta(days=n) for n in (2, 9))
        assert (days[2]["title"], days[9]["title"]) == (f"{near:%A}", f"{far:%A}")
        assert days[9]["date_label"] == f"{far.day} {far:%b}"

    async def test_incomplete_entries_do_not_break_the_panel(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(
            None,
            {"title": "no date"},
            _entry(recipe=None, title="Leftovers"),
            _entry(recipe={"name": "No slug", "image": None}),
        )
        shaped = await live.fetch()
        assert [(m["name"], m["url"]) for m in shaped["days"][0]["meals"]] == [
            ("Leftovers", None),
            ("No slug", None),
        ]


class TestStale:
    async def test_a_failure_keeps_the_last_good_week(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(_entry())
        good = await live.fetch()
        server.routes["/api/households/mealplans"] = (500, {})
        stale = await live.fetch()
        assert "HTTP 500" in stale["error"]
        assert stale["days"] == good["days"]
        as_of = datetime.fromisoformat(stale["as_of"])
        assert as_of.tzinfo is not None
        assert abs((datetime.now().astimezone() - as_of).total_seconds()) < 60

    async def test_the_next_day_drops_yesterday(self, live, server, monkeypatch):
        server.routes["/api/households/mealplans"] = _plan(_entry(0, name="Old"), _entry(1))
        await live.fetch()
        later = datetime.now() + timedelta(days=1)
        monkeypatch.setattr(mealie_module, "_now", lambda: later)
        server.routes["/api/households/mealplans"] = (500, {})
        stale = await live.fetch()
        assert stale["days"][0]["date"] == later.date().isoformat()
        assert stale["days"][0]["today"] is True
        # Only the days the good answer covered: the new last day is unknown.
        assert len(stale["days"]) == 6

    async def test_success_clears_the_error(self, live, server):
        server.routes["/api/households/mealplans"] = (500, {})
        await live.fetch()
        server.routes["/api/households/mealplans"] = _plan(_entry())
        assert not {"error", "as_of"} & set(await live.fetch())

    async def test_a_changed_server_forgets_the_week(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(_entry())
        await live.fetch()
        await live.configure({**live.config, "mealie_url": "http://other.local"})
        server.routes["/api/households/mealplans"] = (500, {})
        assert (await live.fetch())["days"] == []


def _at(hour):
    return lambda: datetime.now().replace(hour=hour, minute=0)


@pytest.fixture
async def tonight(live, monkeypatch):
    await live.configure({**live.config, "layout": "tonight"})
    monkeypatch.setattr(mealie_module, "_now", _at(12))
    return live


def _recipe(name="Salmon", **extra):
    return {"id": "abc-123", "name": name, "slug": name.lower(), "image": "k1", **extra}


class TestLayoutSetting:
    def test_variants(self):
        md = MealieServicePlugin.metadata
        field = md.instance_config_schema["layout"]
        assert field["default"] == "week"
        assert [(o["value"], o["label"]) for o in field["ui"]["options"]] == [
            ("week", "Week"),
            ("tonight", "Tonight first"),
        ]
        assert md.display_schema_for({"layout": "week"})["kind"] == "card-grid"
        assert md.display_schema_for({"layout": "tonight"})["kind"] == "spotlight"

    def test_a_saved_instance_without_the_key_is_week(self):
        saved = {"mealie_url": "http://m", "api_token": "t"}
        assert MealieServicePlugin.metadata.display_schema_for(saved)["kind"] == "card-grid"

    async def test_payload_follows_the_setting(self, live):
        assert "hero" not in await live.fetch()
        await live.configure({**live.config, "layout": "tonight"})
        assert "hero" in await live.fetch()

    def test_week_schema_binds_the_host_states(self):
        schema = MealieServicePlugin.metadata.display_schema_for({})
        assert schema["card"]["highlight_path"] == "$.today"
        assert schema["card"]["date_path"] == "$.date_label"
        assert schema["error_path"] == "$.error"
        assert schema["layout"] == {"columns": "auto-fit-220"}
        for key in ("error_text", "stale_text", "empty_text", "empty_help"):
            assert schema[key]


class TestTonightFirst:
    async def test_hero_is_tonights_dinner_and_the_rest_is_the_list(self, tonight, server):
        server.routes["/api/households/mealplans"] = _plan(
            _entry(entry_type="lunch", name="Soup"),
            _entry(recipe=_recipe(totalTime="35 minutes", recipeServings=4)),
            _entry(1, name="Stew"),
            _entry(1, entry_type="lunch", name="Salad"),
        )
        shaped = await tonight.fetch()
        assert shaped["hero"] == {
            "kicker": "Tonight",
            "name": "Salmon",
            "meta": "Ready in 35 minutes, serves 4",
            "image_id": "abc-123",
            "url": "http://mealie.local:9000/g/family/r/salmon",
        }
        assert shaped["list_title"] == "This week"
        today, tomorrow, third = shaped["days"][:3]
        assert (today["day"], today["main"], today["more"]) == ("Today", "Lunch: Soup", None)
        assert (tomorrow["day"], tomorrow["main"], tomorrow["more"]) == (
            "Tomorrow",
            "Stew",
            "Lunch: Salad",
        )
        assert third["main"] is None and len(shaped["days"]) == 7

    async def test_a_day_with_only_the_hero_is_not_listed_twice(self, tonight, server):
        server.routes["/api/households/mealplans"] = _plan(_entry())
        assert (await tonight.fetch())["days"][0]["day"] == "Tomorrow"

    @pytest.mark.parametrize(
        ("hour", "main", "more"),
        [
            (8, "Breakfast: Oats", "Lunch: Soup. Dessert: Pie"),
            (12, "Lunch: Soup", "Dessert: Pie"),
            (19, "Dessert: Pie", None),
        ],
    )
    async def test_today_lists_only_meals_still_to_come(
        self, tonight, server, monkeypatch, hour, main, more
    ):
        monkeypatch.setattr(mealie_module, "_now", _at(hour))
        server.routes["/api/households/mealplans"] = _plan(
            _entry(entry_type="breakfast", name="Oats"),
            _entry(entry_type="lunch", name="Soup"),
            _entry(name="Salmon"),
            _entry(entry_type="dessert", name="Pie"),
        )
        shaped = await tonight.fetch()
        assert shaped["hero"]["name"] == "Salmon"
        row = shaped["days"][0]
        assert (row["day"], row["main"], row["more"]) == ("Today", main, more)

    @pytest.mark.parametrize("dinner_tonight", [True, False])
    async def test_a_day_whose_meals_are_past_is_left_out(
        self, tonight, server, monkeypatch, dinner_tonight
    ):
        monkeypatch.setattr(mealie_module, "_now", _at(19))
        server.routes["/api/households/mealplans"] = _plan(
            _entry(entry_type="breakfast", name="Oats"),
            _entry(0 if dinner_tonight else 1, name="Salmon"),
        )
        shaped = await tonight.fetch()
        assert "Today" not in [d["day"] for d in shaped["days"]]

    async def test_a_row_without_a_dinner_names_the_meal_in_its_main_line(self, tonight, server):
        server.routes["/api/households/mealplans"] = _plan(
            _entry(), _entry(2, entry_type="snack", name="Apple slices")
        )
        row = (await tonight.fetch())["days"][1]
        assert (row["main"], row["more"]) == ("Snack: Apple slices", None)

    @pytest.mark.parametrize(
        ("hour", "entries", "kicker"),
        [
            (12, [(0, "lunch"), (1, "dinner")], "Today's lunch"),
            (15, [(0, "lunch"), (1, "lunch")], "Tomorrow's lunch"),
            (8, [(0, "breakfast")], "Today's breakfast"),
            (11, [(0, "breakfast"), (1, "dinner")], "Tomorrow's dinner"),
            (23, [(0, "dinner")], "Tonight"),
        ],
    )
    async def test_without_a_dinner_tonight_the_next_meal_leads(
        self, tonight, server, monkeypatch, hour, entries, kicker
    ):
        monkeypatch.setattr(mealie_module, "_now", _at(hour))
        server.routes["/api/households/mealplans"] = _plan(
            *[_entry(day, entry_type=kind) for day, kind in entries]
        )
        assert (await tonight.fetch())["hero"]["kicker"] == kicker

    @pytest.mark.parametrize(
        ("extra", "meta"),
        [
            ({"totalTime": "1 hour 30 minutes", "recipeYield": "6 servings"}, "Ready in 90 minutes, serves 6"),
            ({"totalTime": "PT1H5M"}, "Ready in 65 minutes"),
            ({"totalTime": "45", "recipeServings": 2.0}, "Ready in 45 minutes, serves 2"),
            ({"recipeServings": 0, "recipeYield": "4"}, "Serves 4"),
            ({"totalTime": "a while", "recipeYield": "12 cookies"}, None),
            ({}, None),
        ],
    )
    async def test_time_and_yield(self, tonight, server, extra, meta):
        server.routes["/api/households/mealplans"] = _plan(_entry(recipe=_recipe(**extra)))
        assert (await tonight.fetch())["hero"]["meta"] == meta

    async def test_no_photo_is_a_type_only_hero(self, tonight, server):
        server.routes["/api/households/mealplans"] = _plan(_entry(recipe=_recipe(image=None)))
        assert (await tonight.fetch())["hero"]["image_id"] is None

    async def test_nothing_planned(self, tonight):
        shaped = await tonight.fetch()
        assert shaped["hero"] is None and shaped["days"] == []

    async def test_failure_is_only_an_error(self, tonight, server):
        server.routes["/api/households/mealplans"] = _plan(_entry())
        await tonight.fetch()
        server.routes["/api/households/mealplans"] = (500, {})
        shaped = await tonight.fetch()
        assert "HTTP 500" in shaped["error"]
        assert shaped["hero"] is None and shaped["days"] == []


IMAGE_PATH = "/api/media/recipes/abc-123/images/min-original.webp"


class TestFetchImage:
    @pytest.fixture
    async def planned(self, tonight, server):
        server.routes["/api/households/mealplans"] = _plan(_entry(recipe=_recipe()))
        server.routes[IMAGE_PATH] = (200, b"RIFFxxxxWEBP")
        await tonight.fetch()
        return tonight

    async def test_returns_the_photo_using_the_instance_token(self, planned, server):
        assert await planned.fetch_image("abc-123") == b"RIFFxxxxWEBP"
        request = server.requests[-1]
        assert request.url.path == IMAGE_PATH
        assert request.headers["authorization"] == "Bearer test-api-token"

    @pytest.mark.parametrize("image_id", ["other", "..", "abc-123/../x", ""])
    async def test_only_ids_from_the_plan_are_requested(self, planned, server, image_id):
        before = len(server.requests)
        assert await planned.fetch_image(image_id) is None
        assert len(server.requests) == before

    @pytest.mark.parametrize(
        "route", [(404, {}), (401, {}), (302, {}), httpx.ConnectError("x"), httpx.ReadTimeout("")]
    )
    async def test_a_failure_is_none(self, planned, server, route):
        server.routes[IMAGE_PATH] = route
        assert await planned.fetch_image("abc-123") is None


LIMIT = 10 * 1024 * 1024


class _Body(httpx.AsyncByteStream):
    """A photo sent in pieces, counting how many were read."""

    def __init__(self, size):
        self.size, self.read = size, 0

    async def __aiter__(self):
        left = self.size
        while left:
            piece = min(left, 1024 * 1024)
            left -= piece
            self.read += piece
            yield b"x" * piece


class TestFetchImageLimits:
    @pytest.fixture
    async def planned(self, tonight, server):
        server.routes["/api/households/mealplans"] = _plan(
            _entry(recipe=_recipe()),
            _entry(1, recipe=_recipe("Stew", id="def-456")),
        )
        server.routes[IMAGE_PATH] = (200, b"RIFFxxxxWEBP")
        server.routes[IMAGE_PATH.replace("abc-123", "def-456")] = (200, b"RIFFxxxxWEBP")
        await tonight.fetch()
        return tonight

    async def test_a_photo_at_the_hosts_limit_is_returned(self, planned, server):
        server.routes[IMAGE_PATH] = httpx.Response(200, stream=_Body(LIMIT))
        assert len(await planned.fetch_image("abc-123")) == LIMIT

    async def test_reading_stops_once_over_the_limit(self, planned, server):
        body = _Body(50 * 1024 * 1024)
        server.routes[IMAGE_PATH] = httpx.Response(200, stream=body)
        assert await planned.fetch_image("abc-123") is None
        assert body.read <= LIMIT + 1024 * 1024

    async def test_a_declared_oversize_is_not_read(self, planned, server):
        body = _Body(LIMIT + 1)
        server.routes[IMAGE_PATH] = httpx.Response(
            200, headers={"content-length": str(LIMIT + 1)}, stream=body
        )
        assert await planned.fetch_image("abc-123") is None
        assert body.read == 0

    async def test_a_compressed_answer_is_not_unpacked(self, planned, server):
        body = _Body(10)
        server.routes[IMAGE_PATH] = httpx.Response(
            200, headers={"content-encoding": "gzip"}, stream=body
        )
        assert await planned.fetch_image("abc-123") is None
        assert body.read == 0
        assert server.requests[-1].headers["accept-encoding"] == "identity"

    async def test_only_the_heros_photo_is_served(self, planned, server):
        before = len(server.requests)
        assert await planned.fetch_image("def-456") is None
        assert len(server.requests) == before

    async def test_the_week_layout_serves_no_photo(self, planned, server):
        await planned.configure({**planned.config, "layout": "week"})
        await planned.fetch()
        before = len(server.requests)
        assert await planned.fetch_image("abc-123") is None
        assert len(server.requests) == before


class TestConnectionTest:
    async def test_missing_config_fails_fast(self):
        result = await MealieServicePlugin.test_connection({})
        assert result["success"] is False

    async def test_connect_error_reported(self, monkeypatch):
        async def raise_connect(*args, **kwargs):
            raise httpx.ConnectError("no route")

        monkeypatch.setattr(httpx.AsyncClient, "get", raise_connect)
        result = await MealieServicePlugin.test_connection(
            {"mealie_url": "http://mealie.local:9000", "api_token": "tok"}
        )
        assert result["success"] is False
        assert "connect" in result["message"].lower()

    async def test_success(self, server):
        server.routes["/api/households/mealplans"] = _plan(_entry())
        result = await MealieServicePlugin.test_connection(
            {"mealie_url": " http://mealie.local:9000/ ", "api_token": "tok", "days_ahead": 3}
        )
        assert result == {
            "success": True,
            "message": "Connected as cook. 1 meal plan entry in the next 3 days.",
        }

    @pytest.mark.parametrize(
        ("path", "route", "expected"),
        [
            ("/api/users/self", (401, {}), "check the API token"),
            ("/api/users/self", (404, {}), "check the server address"),
            ("/api/users/self", (200, "<html></html>"), "didn't answer like Mealie"),
            ("/api/households/mealplans", (500, {}), "HTTP 500"),
            ("/api/households/mealplans", (403, {}), "permission"),
        ],
    )
    async def test_failure_says_what_to_do(self, server, path, route, expected):
        server.routes[path] = route
        result = await MealieServicePlugin.test_connection(
            {"mealie_url": "http://mealie.local:9000", "api_token": "tok"}
        )
        assert result["success"] is False
        assert expected in result["message"]

    async def test_address_without_scheme(self, server):
        result = await MealieServicePlugin.test_connection(
            {"mealie_url": "mealie.local:9000", "api_token": "tok"}
        )
        assert result["success"] is False
        assert "http://" in result["message"]
        assert server.requests == []
