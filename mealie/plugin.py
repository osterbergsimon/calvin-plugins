"""Mealie meal planning service plugin.

Reference plugin for the Calvin plugin contract 1.0: one declarative class,
config declared once in `metadata.instance_config_schema`, a kind-based
`display_schema`, and `fetch()` as the single data verb. There are no
module-level hooks — the host discovers this class and derives everything
else from `metadata`.
"""

from datetime import date, datetime, timedelta
from typing import Any

import httpx
from loguru import logger

from app.plugins.definitions import PluginMetadata
from app.plugins.protocols import ServicePlugin

# Mealie 1.x and later; the second path is the name it had before households.
MEALPLAN_PATHS = ("/api/households/mealplans", "/api/groups/mealplans")
# Mealie's order of meal types, for servers that don't send a position.
MEAL_ORDER = ("breakfast", "lunch", "dinner", "side", "snack", "drink", "dessert")
# The group slug of a default Mealie install, used when the user's can't be read.
DEFAULT_GROUP_SLUG = "home"


class MealieError(Exception):
    """A failed Mealie request, worded for the wall and the settings form."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _clean_url(value: Any) -> str:
    return str(value or "").strip().rstrip("/")


async def _get_json(client: httpx.AsyncClient, path: str, **kwargs: Any) -> Any:
    """GET a Mealie API path (relative to the client's base URL) as JSON."""
    try:
        response = await client.get(path, **kwargs)
    except httpx.TimeoutException as e:
        raise MealieError("Mealie took too long to answer — check the server.") from e
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        logger.warning(f"[Mealie] Request to {path} failed: {type(e).__name__}: {e}")
        raise MealieError("Can't connect to Mealie — check the server address.") from e

    status = response.status_code
    if status != 200:
        logger.warning(f"[Mealie] {path} answered {status}")
        if status == 401:
            message = "Authentication failed — check the API token."
        elif status == 403:
            message = "The API token doesn't have permission to read this."
        elif 300 <= status < 400:
            message = "The server address redirects — use the address Mealie opens at."
        elif status == 404:
            message = "Mealie wasn't found there — check the server address."
        else:
            message = f"Mealie answered with HTTP {status}."
        raise MealieError(message, status)
    try:
        return response.json()
    except ValueError as e:
        raise MealieError(
            "That address didn't answer like Mealie — check the server address."
        ) from e


async def _get_meal_plan(client: httpx.AsyncClient, start: date, end: date) -> list[Any]:
    """Every meal plan entry from start to end, both included."""
    params = {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        # Mealie pages at 50 entries by default; -1 asks for all of them.
        "perPage": -1,
    }
    for path in MEALPLAN_PATHS:
        try:
            data = await _get_json(client, path, params=params)
        except MealieError as e:
            if e.status == 404:
                continue
            raise
        entries = data.get("items") if isinstance(data, dict) else data
        if not isinstance(entries, list):
            raise MealieError("That address didn't answer like Mealie — check the server address.")
        return entries
    raise MealieError("Meal plan not found — check the server address and Mealie version.", 404)


def _meal_rank(entry: dict[str, Any]) -> int:
    meal = entry.get("entryType") or entry.get("type")
    return MEAL_ORDER.index(meal) if meal in MEAL_ORDER else len(MEAL_ORDER)



class MealieServicePlugin(ServicePlugin):
    """Mealie service plugin for displaying meal plans."""

    metadata = PluginMetadata(
        type_id="mealie",
        name="Mealie",
        description="This week's meal plan from your Mealie server.",
        icon="mdi:silverware-fork-knife",
        default_instance_name="Mealie",
        instance_label="Mealie server",
        # Same Mealie server -> same instance
        instance_identity=["mealie_url"],
        instance_config_schema={
            "mealie_url": {
                "type": "string",
                "label": "Server address",
                "description": "For example http://mealie.local:9000.",
                "required": True,
                "default": "",
                "ui": {
                    "component": "input",
                    "placeholder": "http://mealie.local:9000",
                    "validation": {
                        "required": True,
                        "type": "url",
                    },
                },
            },
            "api_token": {
                "type": "password",
                "label": "API token",
                "description": "In Mealie: your profile → API tokens.",
                "required": True,
                "default": "",
                "ui": {
                    "component": "password",
                    "placeholder": "Enter your Mealie API token",
                    "validation": {
                        "required": True,
                    },
                },
            },
            # Unused: Mealie scopes the plan by the token's user and ignores a
            # group parameter. Kept so saved instances stay valid.
            "group_id": {
                "type": "string",
                "label": "Group",
                "description": "Leave empty for your own group.",
                "hidden": True,
                "default": "",
                "ui": {
                    "component": "input",
                    "placeholder": "Leave empty for default group",
                },
            },
            "days_ahead": {
                "type": "integer",
                "label": "Days to show",
                "description": "How many days of the meal plan, from today.",
                "default": 7,
                "ui": {
                    "component": "number",
                    "placeholder": "7",
                    "validation": {
                        "min": 1,
                        "max": 30,
                    },
                },
            },
            "fullscreen": {
                "type": "boolean",
                "label": "Open full screen",
                "description": "Shows the meal plan full screen when chosen.",
                "default": False,
                "ui": {
                    "component": "checkbox",
                },
            },
        },
        ui_actions=[
            {
                "id": "save",
                "type": "save",
                "label": "Save Settings",
                "style": "primary",
                "scope": "instance",
            },
            {
                "id": "test",
                "type": "test",
                "label": "Test Connection",
                "style": "secondary",
                "scope": "instance",
            },
        ],
        # The payload from fetch() feeds the built-in card-grid renderer:
        # one card per day, one row per meal.
        display_schema={
            "kind": "card-grid",
            "data_path": "$.days",
            "layout": {"columns": "auto-fit-220"},
            "card": {
                "title_path": "$.title",
                "items_path": "$.meals",
                "item": {
                    "label_path": "$.type",
                    "value_path": "$.name",
                    "click_url_path": "$.url",
                },
            },
            "empty_text": "Nothing planned.",
            "poll_interval_ms": 900000,
        },
    )

    def __init__(self, plugin_id: str, name: str, enabled: bool = True):
        super().__init__(plugin_id, name, enabled)
        self._client: httpx.AsyncClient | None = None
        self._group_slug: str | None = None

    # Config accessors — values live in self.config (schema-normalized);
    # these apply the trims the wire format doesn't guarantee.

    @property
    def mealie_url(self) -> str:
        return _clean_url(self.config.get("mealie_url"))

    @property
    def api_token(self) -> str:
        return str(self.config.get("api_token") or "").strip()

    @property
    def days_ahead(self) -> int:
        return int(self.config.get("days_ahead") or 7)

    async def initialize(self) -> None:
        """Validate config and create the authenticated HTTP client."""
        if not self.mealie_url.startswith(("http://", "https://")):
            raise ValueError(f"Invalid Mealie URL: {self.mealie_url}")
        if not self.api_token:
            raise ValueError("Mealie API token is required but not set")

        headers = {"Authorization": f"Bearer {self.api_token}"}
        self._client = httpx.AsyncClient(
            base_url=self.mealie_url,
            headers=headers,
            timeout=30.0,
        )

    async def cleanup(self) -> None:
        """Cleanup plugin resources."""
        self._group_slug = None
        if self._client:
            await self._client.aclose()
            self._client = None

    async def configure(self, config: dict[str, Any]) -> None:
        """Apply configuration; drop the client so it's rebuilt with new auth."""
        await super().configure(config)
        self._group_slug = None
        if self._client:
            await self._client.aclose()
            self._client = None

    @classmethod
    async def validate_config(cls, config: dict[str, Any]) -> bool:
        """Require a valid URL and an API token; bound days_ahead."""
        normalized = cls.normalize_config(config)
        url = str(normalized.get("mealie_url") or "").strip()
        token = str(normalized.get("api_token") or "").strip()
        if not url.startswith(("http://", "https://")) or not token:
            return False
        days_ahead = normalized.get("days_ahead")
        if days_ahead is not None and not (1 <= int(days_ahead) <= 30):
            return False
        return True

    async def fetch(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, Any]:
        """
        Fetch the meal plan and shape it for the card-grid display schema.

        Args:
            start_date: Optional start date (YYYY-MM-DD), defaults to today
            end_date: Optional last date (YYYY-MM-DD), defaults to the last of
                days_ahead days counted from the start date

        Returns:
            {"days": [{"title", "date", "meals": [{"type", "name", "url"}]}], ...}
            plus "error" when the plan could not be read.
        """
        # Reload config from the database in case the API token was updated
        # after this instance was created.
        await self._reload_config_from_db()

        raw = await self._fetch_meal_plan(start_date=start_date, end_date=end_date)
        return self._shape_for_display(raw)

    def _shape_for_display(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Group raw Mealie meal-plan entries into per-day cards.

        The card-grid renderer draws only `days`, so an error and an empty plan
        each become a card of their own.
        """
        by_date: dict[str, list[dict[str, Any]]] = {}
        for entry in raw.get("items") or []:
            if isinstance(entry, dict) and entry.get("date"):
                by_date.setdefault(str(entry["date"]), []).append(entry)

        group = self._group_slug or DEFAULT_GROUP_SLUG
        days = []
        for day in sorted(by_date):
            entries = by_date[day]
            # Mealie sends its entries in the user's own order (`position`);
            # older servers send none, so fall back to the order of the meals.
            if not all("position" in entry for entry in entries):
                entries = sorted(entries, key=_meal_rank)
            meals = []
            for entry in entries:
                recipe = entry.get("recipe") or {}
                name = recipe.get("name") or entry.get("title") or entry.get("name")
                if not name:
                    continue
                slug = recipe.get("slug")
                meals.append(
                    {
                        "type": str(entry.get("entryType") or entry.get("type") or "meal"),
                        "name": name,
                        "url": f"{self.mealie_url}/g/{group}/r/{slug}" if slug else None,
                    }
                )
            if meals:
                days.append({"date": day, "title": self._day_title(day), "meals": meals})

        shaped: dict[str, Any] = {"days": days}
        error = raw.get("error")
        if error:
            shaped["error"] = error
            shaped["days"] = [
                {
                    "date": "",
                    "title": "Meal plan unavailable",
                    "meals": [{"type": "", "name": error, "url": None}],
                }
            ]
        elif not days:
            start = raw.get("start_date") or datetime.now().date().isoformat()
            shaped["days"] = [{"date": start, "title": self._range_title(raw), "meals": []}]
        if "start_date" in raw:
            shaped["start_date"] = raw["start_date"]
            shaped["end_date"] = raw.get("end_date")
        return shaped

    def _range_title(self, raw: dict[str, Any]) -> str:
        """Title for the card that stands in for a range with nothing planned."""
        try:
            start = date.fromisoformat(raw["start_date"])
            length = (date.fromisoformat(raw["end_date"]) - start).days + 1
        except (KeyError, ValueError, TypeError):
            start, length = datetime.now().date(), self.days_ahead
        if length == 1:
            return self._day_title(start.isoformat())
        if start == datetime.now().date():
            return f"Next {length} days"
        return "Meal plan"

    @staticmethod
    def _day_title(date_string: str) -> str:
        """Human title for a day card: Today / Tomorrow / weekday (and date)."""
        try:
            day = datetime.fromisoformat(date_string).date()
        except (ValueError, TypeError):
            return date_string
        ahead = (day - datetime.now().date()).days
        if ahead == 0:
            return "Today"
        if ahead == 1:
            return "Tomorrow"
        if 1 < ahead < 7:
            return day.strftime("%A")
        # A bare weekday would name two different cards.
        return f"{day:%A} {day.day} {day:%b}"

    async def _fetch_meal_plan(
        self, start_date: str | None = None, end_date: str | None = None
    ) -> dict[str, Any]:
        """
        Read the meal plan for the requested range.

        Returns:
            {"items", "start_date", "end_date"}, with "error" if it failed.
        """

        def parse(value: str | None, default: date) -> date:
            try:
                return datetime.fromisoformat(value).date() if value else default
            except (ValueError, TypeError):
                return default

        start = parse(start_date, datetime.now().date())
        end = parse(end_date, start + timedelta(days=self.days_ahead - 1))
        result: dict[str, Any] = {
            "items": [],
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
        }
        try:
            if not self._client:
                await self.initialize()
            result["items"] = await _get_meal_plan(self._client, start, end)
            if any(isinstance(e, dict) and e.get("recipe") for e in result["items"]):
                await self._load_group_slug()
            logger.info(f"[Mealie] Fetched {len(result['items'])} meal plan entries")
        except MealieError as e:
            result["error"] = str(e)
        except Exception:
            logger.exception("[Mealie] Unexpected error fetching the meal plan")
            result["error"] = "Something went wrong reading the meal plan — see the server log."
        return result

    async def _load_group_slug(self) -> None:
        """Look up the user's group once: recipe page addresses contain it."""
        if self._group_slug:
            return
        try:
            user = await _get_json(self._client, "/api/users/self")
            self._group_slug = str(user.get("groupSlug") or "") or None
        except (MealieError, AttributeError):
            # Links fall back to the default group; the plan itself still shows.
            logger.warning("[Mealie] Could not read the user's group for recipe links")

    async def _reload_config_from_db(self) -> None:
        """
        Reload plugin config from database to ensure we have the latest values,
        especially the API token which might have been updated.
        """
        from app.models.db_models import PluginDB

        try:
            db_plugin = await PluginDB.objects.get_or_none(id=self.plugin_id)
            if not db_plugin or not db_plugin.config:
                return

            new_api_token = str(db_plugin.config.get("api_token") or "").strip()
            if new_api_token and new_api_token != self.api_token:
                logger.info("[Mealie] API token changed, reloading config from database")
                await self.configure(db_plugin.config)
        except Exception:
            logger.exception("[Mealie] Error reloading config from database")
            # Don't fail the request — the existing config might still work.

    @classmethod
    async def test_connection(cls, config: dict[str, Any]) -> dict[str, Any] | None:
        """Check the address, the token and that the meal plan can be read."""
        normalized = cls.normalize_config(config)
        url = _clean_url(normalized.get("mealie_url"))
        token = str(normalized.get("api_token") or "").strip()

        if not url or not token:
            return {"success": False, "message": "Enter the server address and the API token."}
        if not url.startswith(("http://", "https://")):
            return {
                "success": False,
                "message": "The server address must start with http:// or https://.",
            }

        days = int(normalized.get("days_ahead") or 7)
        today = datetime.now().date()
        try:
            async with httpx.AsyncClient(
                base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=10.0
            ) as client:
                user = await _get_json(client, "/api/users/self")
                if not isinstance(user, dict):
                    raise MealieError(
                        "That address didn't answer like Mealie — check the server address."
                    )
                entries = await _get_meal_plan(client, today, today + timedelta(days=days - 1))
        except MealieError as e:
            return {"success": False, "message": str(e)}
        except Exception:
            logger.exception("[Mealie Test] Unexpected error")
            return {"success": False, "message": "The test failed — see the server log."}

        noun = "entry" if len(entries) == 1 else "entries"
        span = "day" if days == 1 else f"{days} days"
        return {
            "success": True,
            "message": (
                f"Connected as {user.get('username') or 'unknown user'}. "
                f"{len(entries)} meal plan {noun} in the next {span}."
            ),
        }
