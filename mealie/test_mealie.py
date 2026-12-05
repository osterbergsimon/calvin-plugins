"""Tests for the Mealie plugin (plugin contract 1.0).

Needs a calvin checkout for the `app.*` imports (see AGENTS.md):
    PYTHONPATH="<this repo>:<calvin>/backend" \
        <calvin>/backend/.venv/bin/python -m pytest <this repo>/mealie
"""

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
        assert md.instance_identity == ["mealie_url"]
        assert md.display_schema["kind"] == "card-grid"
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
        assert [d["title"] for d in shaped["days"]] == ["Today", "Tomorrow"]
        first = shaped["days"][0]["meals"]
        assert {m["name"] for m in first} == {"Pasta", "Leftovers"}
        pasta = next(m for m in first if m["name"] == "Pasta")
        assert pasta["url"] == "http://m/g/home/r/pasta"

    def test_error_passes_through(self):
        instance = MealieServicePlugin("mealie-x", "Mealie")
        shaped = instance._shape_for_display({"items": [], "error": "boom"})
        assert shaped["days"][0]["meals"][0]["name"] == "boom"
        assert shaped["error"] == "boom"

    async def test_fetch_uses_client(self, plugin, monkeypatch):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"items": []}
        client = AsyncMock()
        client.get.return_value = response
        plugin._client = client
        monkeypatch.setattr(plugin, "_reload_config_from_db", AsyncMock())
        shaped = await plugin.fetch()
        assert shaped["days"][0]["meals"] == []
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
            status, body = route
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
    """card-grid draws only `days`, so problems and empty plans must be cards."""

    async def test_empty_plan_shows_a_card(self, live):
        shaped = await live.fetch()
        assert shaped["days"] == [
            {"date": datetime.now().date().isoformat(), "title": "Next 7 days", "meals": []}
        ]
        assert "error" not in shaped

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
    async def test_failure_is_shown_as_a_card(self, live, server, route, expected):
        server.routes["/api/households/mealplans"] = route
        shaped = await live.fetch()
        assert expected in shaped["error"]
        assert shaped["days"][0]["meals"] == [{"type": "", "name": shaped["error"], "url": None}]
        assert "boom" not in shaped["error"] and "secret" not in shaped["error"]

    async def test_meals_without_position_are_in_meal_order(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(
            _entry(entry_type="dinner", name="C"),
            _entry(entry_type="breakfast", name="A"),
            _entry(entry_type="lunch", name="B"),
        )
        shaped = await live.fetch()
        assert [m["name"] for m in shaped["days"][0]["meals"]] == ["A", "B", "C"]

    async def test_mealie_manual_order_is_kept(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(
            _entry(entry_type="dinner", name="first", position=0),
            _entry(entry_type="breakfast", name="second", position=1),
        )
        shaped = await live.fetch()
        assert [m["name"] for m in shaped["days"][0]["meals"]] == ["first", "second"]

    async def test_days_a_week_or_more_out_carry_the_date(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(_entry(2), _entry(9))
        shaped = await live.fetch()
        near, far = (datetime.now().date() + timedelta(days=n) for n in (2, 9))
        assert [d["title"] for d in shaped["days"]] == [
            f"{near:%A}",
            f"{far:%A} {far.day} {far:%b}",
        ]

    async def test_incomplete_entries_do_not_break_the_panel(self, live, server):
        server.routes["/api/households/mealplans"] = _plan(
            None,
            {"title": "no date"},
            _entry(recipe=None, title="Leftovers"),
            _entry(recipe={"name": "No slug", "image": None}),
        )
        shaped = await live.fetch()
        assert len(shaped["days"]) == 1
        assert [(m["name"], m["url"]) for m in shaped["days"][0]["meals"]] == [
            ("Leftovers", None),
            ("No slug", None),
        ]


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
