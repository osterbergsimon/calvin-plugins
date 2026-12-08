"""Mealie meal planning service plugin.

Reference plugin for the Calvin plugin contract 1.0: one declarative class,
config declared once in `metadata.instance_config_schema`, kind-based display
variants that the `layout` setting picks from, `fetch()` as the single data
verb and `fetch_image()` for the recipe photo. There are no module-level
hooks — the host discovers this class and derives everything else from
`metadata`.
"""

import hashlib
import re
from datetime import date, datetime, timedelta
from typing import Any

import httpx
from loguru import logger

from app.plugins.definitions import PluginMetadata
from app.plugins.protocols import ServicePlugin

# Mealie 1.x and later; the second path is the name it had before households.
MEALPLAN_PATHS = ("/api/households/mealplans", "/api/groups/mealplans")
# The order of a day's meals when Mealie gives no positions; other types last.
MEAL_ORDER = ("breakfast", "lunch", "dinner", "side")
# Tonight first: until what hour today's earlier meals can still lead.
STILL_TO_COME_UNTIL = {"breakfast": 10, "lunch": 14}
# The longest range listed day by day (the setting allows 30).
MAX_DAYS = 31
# The largest photo Calvin takes; reading stops here.
MAX_IMAGE_BYTES = 10 * 1024 * 1024
# Mealie recipe ids are UUIDs; nothing else is ever put in a media path.
IMAGE_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
TOTAL_TIME = re.compile(
    r"(?:pt)?(?:(\d+)\s*(?:hours?|hrs?|h)[\s,]*(?:and\s+)?)?(?:(\d+)\s*(?:minutes?|mins?|m)?)?"
)
SERVINGS = re.compile(r"(?:serves\s+)?(\d+)(?:\s*(?:servings?|portions?|people|persons?))?")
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


def _now() -> datetime:
    """The host's local time: what "today" and "tonight" mean."""
    return datetime.now()


def _meal_type(entry: dict[str, Any]) -> str:
    return str(entry.get("entryType") or entry.get("type") or "meal").lower()


def _meal_rank(entry: dict[str, Any]) -> int:
    meal = _meal_type(entry)
    return MEAL_ORDER.index(meal) if meal in MEAL_ORDER else len(MEAL_ORDER)


def _in_meal_order(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One day's entries: the user's own order, else the order of the meals."""
    if all(isinstance(e.get("position"), int) for e in entries):
        return sorted(entries, key=lambda e: (e["position"], _meal_rank(e)))
    return sorted(entries, key=_meal_rank)


def _is_past(meal: str, now: datetime) -> bool:
    """Whether today's breakfast or lunch is over; other meals have no set time."""
    return meal in STILL_TO_COME_UNTIL and now.hour >= STILL_TO_COME_UNTIL[meal]


def _day_title(day: date) -> str:
    """Today / Tomorrow / weekday. The date is shown beside it."""
    ahead = (day - _now().date()).days
    return {0: "Today", 1: "Tomorrow"}.get(ahead, f"{day:%A}")


def _list_day(day: date) -> str:
    """A row's day; a week or more out, a bare weekday would name two rows."""
    if (day - _now().date()).days < 7:
        return _day_title(day)
    return f"{day:%a} {day.day} {day:%b}"


def _kicker(day: date, meal: str) -> str:
    """"Tonight", "Tomorrow's lunch", "Thursday's dinner"."""
    ahead = (day - _now().date()).days
    if ahead == 0 and meal == "dinner":
        return "Tonight"
    if ahead < 7:
        return f"{_day_title(day)}'s {meal}"
    return f"{meal.capitalize()} on {day.day} {day:%b}"


def _total_minutes(value: Any) -> int | None:
    """Mealie's total time is free text; None when it isn't plainly a duration."""
    match = TOTAL_TIME.fullmatch(str(value or "").strip().lower())
    if not match:
        return None
    return int(match[1] or 0) * 60 + int(match[2] or 0) or None


def _servings(recipe: dict[str, Any]) -> int | None:
    count = recipe.get("recipeServings")
    if isinstance(count, int | float) and count >= 1:
        return int(count)
    match = SERVINGS.fullmatch(str(recipe.get("recipeYield") or "").strip().lower())
    return int(match[1]) or None if match else None


def _recipe_meta(recipe: dict[str, Any]) -> str | None:
    """"Ready in 35 minutes, serves 4", with whichever parts Mealie has."""
    parts = []
    minutes = _total_minutes(recipe.get("totalTime"))
    if minutes:
        parts.append(f"ready in {minutes} minute{'' if minutes == 1 else 's'}")
    servings = _servings(recipe)
    if servings:
        parts.append(f"serves {servings}")
    text = ", ".join(parts)
    return text[0].upper() + text[1:] if text else None


def _image_id(recipe: dict[str, Any]) -> str | None:
    """The recipe's id, when it has a photo."""
    recipe_id = str(recipe.get("id") or "")
    return recipe_id if recipe.get("image") and IMAGE_ID.fullmatch(recipe_id) else None


# Both layouts read the same state keys, so one payload rule serves both. The
# host words the failure; the plugin's message is never drawn on the wall.
SHARED_STATES = {
    "error_path": "$.error",
    "error_text": "Couldn't get the meal plan",
    "empty_text": "Nothing planned yet",
    "empty_help": "Meals you plan in Mealie show up here.",
    "poll_interval_ms": 900000,
}


class MealieServicePlugin(ServicePlugin):
    """Mealie service plugin for displaying meal plans."""

    metadata = PluginMetadata(
        type_id="mealie",
        name="Mealie",
        description="This week's meal plan from your Mealie server.",
        icon="mdi:silverware-fork-knife",
        default_instance_name="Mealie",
        instance_label="Mealie server",
        # The server and the layout tell instances apart: Week and Tonight
        # first on one server are two, and the same pair updates one.
        # instance_id_for keeps a saved Week instance's earlier id.
        instance_identity=["mealie_url", "layout"],
        instance_config_schema={
            "layout": {
                "type": "string",
                "label": "Layout",
                "description": "A card for each day, or tonight's dinner first.",
                "default": "week",
                "ui": {
                    "component": "select",
                    "options": [
                        {"value": "week", "label": "Week"},
                        {"value": "tonight", "label": "Tonight first"},
                    ],
                },
            },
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
        # The payload from fetch() feeds the built-in renderer the `layout`
        # setting picks. An instance saved without the setting gets "week".
        display_schema={
            "variant_key": "layout",
            "default_variant": "week",
            "variants": {
                # One card per day, one row per meal.
                "week": {
                    "kind": "card-grid",
                    "data_path": "$.days",
                    "layout": {"columns": "auto-fit-220"},
                    "card": {
                        "title_path": "$.title",
                        "date_path": "$.date_label",
                        "highlight_path": "$.today",
                        "items_path": "$.meals",
                        "item": {
                            "label_path": "$.type",
                            "value_path": "$.name",
                            "click_url_path": "$.url",
                        },
                    },
                    # Shown over the last good week while Mealie fails.
                    "stale_text": "Couldn't update the meal plan",
                    **SHARED_STATES,
                },
                # The next meal with its photo, then the rest of the days.
                "tonight": {
                    "kind": "spotlight",
                    "hero": {
                        "path": "$.hero",
                        "kicker_path": "$.kicker",
                        "title_path": "$.name",
                        "meta_path": "$.meta",
                        "image_id_path": "$.image_id",
                        "click_url_path": "$.url",
                    },
                    "list": {
                        "title_path": "$.list_title",
                        "items_path": "$.days",
                        "item": {
                            "day_path": "$.day",
                            "main_path": "$.main",
                            "more_path": "$.more",
                            "click_url_path": "$.url",
                        },
                        "none_text": "Nothing planned",
                    },
                    **SHARED_STATES,
                },
            },
        },
    )

    @classmethod
    def instance_id_for(cls, config: dict[str, Any]) -> str | None:
        """Identify an instance by its server and its layout.

        Week was every instance's layout before this setting existed, and
        Mealie 2.2.0 identified an instance by its server alone. Hashing the
        default layout in would give a saved Week instance a new id, so Week
        keeps that server-only identity and every other layout is appended.
        """
        normalized = cls.normalize_config(config)
        url = str(normalized.get("mealie_url") or "")
        if not url:
            return None
        layout = str(normalized.get("layout") or "week")
        identity = url if layout == "week" else f"{url}|{layout}"
        digest = hashlib.md5(identity.encode(), usedforsecurity=False).hexdigest()[:8]
        return f"{cls.metadata.type_id}-{digest}"

    def __init__(self, plugin_id: str, name: str, enabled: bool = True):
        super().__init__(plugin_id, name, enabled)
        self._client: httpx.AsyncClient | None = None
        self._group_slug: str | None = None
        # The last plan Mealie answered with, shown while it fails.
        self._last_good: dict[str, Any] | None = None
        # The photo named in the last payload: all fetch_image will serve.
        self._image_ids: set[str] = set()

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
        account = (self.mealie_url, self.api_token)
        await super().configure(config)
        if (self.mealie_url, self.api_token) != account:
            # Another server or user: their plan is not this one's.
            self._last_good = None
        self._image_ids = set()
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
        Fetch the meal plan and shape it for the instance's layout.

        Args:
            start_date: Optional start date (YYYY-MM-DD), defaults to today
            end_date: Optional last date (YYYY-MM-DD), defaults to the last of
                days_ahead days counted from the start date

        Returns:
            Week: {"days": [{"date", "date_label", "title", "today",
            "meals": [{"type", "name", "url"}]}]}, plus "error" when the plan
            could not be read, and "as_of" when the days are an earlier answer.
            Tonight first: {"hero": {"kicker", "name", "meta", "image_id",
            "url"} or None, "list_title", "days": [{"day", "main", "more",
            "url"}]}, or an empty one with "error".
        """
        # Reload config from the database in case the API token was updated
        # after this instance was created.
        await self._reload_config_from_db()

        raw = await self._fetch_meal_plan(start_date=start_date, end_date=end_date)
        if self.config.get("layout") == "tonight":
            shaped = self._shape_tonight(raw)
        else:
            shaped = self._shape_for_display(raw)
        image_id = (shaped.get("hero") or {}).get("image_id")
        self._image_ids = {image_id} if image_id else set()
        return shaped

    async def fetch_image(self, image_id: str) -> bytes | None:
        """The photo the payload names, read with this instance's token."""
        if image_id not in self._image_ids:
            return None
        try:
            if not self._client:
                await self.initialize()
            async with self._client.stream(
                "GET",
                f"/api/media/recipes/{image_id}/images/min-original.webp",
                # Unpacking could grow past the limit before it is checked.
                headers={"Accept-Encoding": "identity"},
                # Under the 20 seconds Calvin waits.
                timeout=15.0,
            ) as response:
                if response.status_code != 200:
                    logger.warning(f"[Mealie] Recipe photo answered {response.status_code}")
                    return None
                return await self._read_photo(response)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
            logger.warning(f"[Mealie] Recipe photo request failed: {type(e).__name__}")
            return None

    @staticmethod
    async def _read_photo(response: httpx.Response) -> bytes | None:
        """The body, or None once it is more than Calvin would take."""
        if response.headers.get("content-encoding", "identity") != "identity":
            logger.warning("[Mealie] Recipe photo came compressed; not read")
            return None
        declared = response.headers.get("content-length", "")
        data = bytearray()
        if not (declared.isdigit() and int(declared) > MAX_IMAGE_BYTES):
            async for chunk in response.aiter_bytes():
                data += chunk
                if len(data) > MAX_IMAGE_BYTES:
                    break
            else:
                return bytes(data)
        logger.warning("[Mealie] Recipe photo is too large")
        return None

    def _date_range(self, raw: dict[str, Any]) -> list[date]:
        """Every day the plan was asked for."""
        try:
            start = date.fromisoformat(raw["start_date"])
            end = date.fromisoformat(raw["end_date"])
        except (KeyError, ValueError, TypeError):
            start = _now().date()
            end = start + timedelta(days=self.days_ahead - 1)
        length = max(0, min((end - start).days + 1, MAX_DAYS))
        return [start + timedelta(days=n) for n in range(length)]

    def _meals_by_date(self, entries: list[Any]) -> dict[str, list[dict[str, Any]]]:
        """Named meals per ISO date, in meal order."""
        group = self._group_slug or DEFAULT_GROUP_SLUG
        days: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            if isinstance(entry, dict) and entry.get("date"):
                days.setdefault(str(entry["date"]), []).append(entry)
        by_date: dict[str, list[dict[str, Any]]] = {}
        for entry in (e for day in days.values() for e in _in_meal_order(day)):
            recipe = entry.get("recipe") or {}
            name = recipe.get("name") or entry.get("title") or entry.get("name")
            if not name:
                continue
            slug = recipe.get("slug")
            by_date.setdefault(str(entry["date"]), []).append(
                {
                    "type": _meal_type(entry),
                    "name": name,
                    "url": f"{self.mealie_url}/g/{group}/r/{slug}" if slug else None,
                    "recipe": recipe,
                }
            )
        return by_date

    def _day_cards(self, entries: list[Any], days: list[date]) -> list[dict[str, Any]]:
        by_date = self._meals_by_date(entries)
        return [
            {
                "date": day.isoformat(),
                "date_label": f"{day.day} {day:%b}",
                "title": _day_title(day),
                "today": day == _now().date(),
                "meals": [
                    {"type": m["type"].capitalize(), "name": m["name"], "url": m["url"]}
                    for m in by_date.get(day.isoformat(), [])
                ],
            }
            for day in days
        ]

    def _shape_for_display(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Week layout: a card for every day, empty ones included.

        While Mealie fails, the days of the last good answer are sent along
        with the error, and `as_of` says how old they are.
        """
        error = raw.get("error")
        if not error:
            shaped = {"days": self._day_cards(raw.get("items") or [], self._date_range(raw))}
        else:
            shaped = {"days": [], "error": error}
            good = self._last_good
            if good:
                # Only days the good answer covered: the others are unknown.
                days = [d for d in self._date_range(raw) if good["start"] <= d <= good["end"]]
                if days:
                    shaped["days"] = self._day_cards(good["items"], days)
                    shaped["as_of"] = good["as_of"]
        if "start_date" in raw:
            shaped["start_date"] = raw["start_date"]
            shaped["end_date"] = raw.get("end_date")
        return shaped

    def _shape_tonight(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Tonight first: one meal as the hero, then a row for each day."""
        days = [d for d in self._date_range(raw) if d >= _now().date()]
        shaped: dict[str, Any] = {
            "hero": None,
            "list_title": "This week" if len(days) <= 7 else "Coming up",
            "days": [],
        }
        if raw.get("error"):
            shaped["error"] = raw["error"]
            return shaped
        by_date = self._meals_by_date(raw.get("items") or [])
        planned = [(day, by_date.get(day.isoformat(), [])) for day in days]
        if not any(meals for _, meals in planned):
            return shaped

        hero_day, hero = self._next_meal(planned)
        if hero:
            recipe = hero["recipe"]
            shaped["hero"] = {
                "kicker": _kicker(hero_day, hero["type"]),
                "name": hero["name"],
                "meta": _recipe_meta(recipe),
                "image_id": _image_id(recipe),
                "url": hero["url"],
            }
        now = _now()
        for day, meals in planned:
            rest = [
                m
                for m in meals
                if m is not hero and not (day == now.date() and _is_past(m["type"], now))
            ]
            # The hero's day, and a day whose meals are over, only list what is
            # still to come; a day with nothing planned keeps its row.
            if not rest and (meals or day == hero_day):
                continue
            main = next((m for m in rest if m["type"] == "dinner"), rest[0] if rest else None)
            more = [f"{m['type'].capitalize()}: {m['name']}" for m in rest if m is not main]
            name = main["name"] if main else None
            # The short wall drops `more`, so the type goes in the main line.
            if main and (main["type"] != "dinner" or day == hero_day):
                name = f"{main['type'].capitalize()}: {name}"
            shaped["days"].append(
                {
                    "day": _list_day(day),
                    "main": name,
                    "more": ". ".join(more) or None,
                    "url": main["url"] if main else None,
                }
            )
        return shaped

    @staticmethod
    def _next_meal(
        planned: list[tuple[date, list[dict[str, Any]]]],
    ) -> tuple[date | None, dict[str, Any] | None]:
        """Tonight's dinner, else the next planned meal that is still to come."""
        now = _now()
        for day, meals in planned:
            if day == now.date():
                meal = next((m for m in meals if m["type"] == "dinner"), None) or next(
                    (
                        m
                        for m in meals
                        if m["type"] in STILL_TO_COME_UNTIL and not _is_past(m["type"], now)
                    ),
                    None,
                )
            else:
                meal = meals[0] if meals else None
            if meal:
                return day, meal
        return None, None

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

        start = parse(start_date, _now().date())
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
            self._remember(result["items"], start, end)
            logger.info(f"[Mealie] Fetched {len(result['items'])} meal plan entries")
        except MealieError as e:
            result["error"] = str(e)
        except Exception:
            logger.exception("[Mealie] Unexpected error fetching the meal plan")
            result["error"] = "Something went wrong reading the meal plan — see the server log."
        return result

    def _remember(self, items: list[Any], start: date, end: date) -> None:
        self._last_good = {
            "items": items,
            "start": start,
            "end": end,
            "as_of": _now().astimezone().isoformat(timespec="seconds"),
        }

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
