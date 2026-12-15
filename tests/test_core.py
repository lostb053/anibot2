"""Offline unit tests for Ani-Info helpers, parsers, plugins, and source hygiene.

Runs with only the Python standard library plus whatever third-party packages are
installed: missing runtime deps (pyrogram/kurigram, motor, pymongo, bson, dotenv,
natsort, tracemoepy) are replaced by lightweight in-memory stubs so the suite works
in a sandbox without network access, MongoDB, or Telegram credentials.

    python -W error -m unittest discover -s tests -v
"""

import ast
import contextlib
import enum
import functools
import importlib
import importlib.util
import inspect
import io
import json
import os
import re
import secrets
import sys
import tempfile
import types
import unittest
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = PROJECT_ROOT / "anibot"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Provide dummy env vars so importing anibot does not fail without a .env file.
os.environ.setdefault("API_ID", "12345")
os.environ.setdefault("API_HASH", "dummy_hash")
os.environ.setdefault("BOT_TOKEN", "12345:dummy_token")
os.environ.setdefault("DATABASE_URL", "mongodb://localhost:27017")
os.environ.setdefault("LOG_CHANNEL_ID", "-1001234567890")
os.environ.setdefault("OWNER_ID", "12345")
# Existing tests check the plain-text replies; TestRichMessages turns rich layouts on.
os.environ.setdefault("RICH_MESSAGES", "false")

CHANNEL_ID = -1002147483647  # worst-case realistic owner token in callback_data
MAX_CALLBACK_BYTES = 64
FAKE_BEARER = "fake-anilist-bearer"  # dummy OAuth value used by the auth tests


# ---------------------------------------------------------------------------
# Offline stubs for optional runtime dependencies
# ---------------------------------------------------------------------------


def _missing(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is None
    except (ImportError, ValueError):
        return True


def _register(name: str, module: types.ModuleType) -> types.ModuleType:
    sys.modules[name] = module
    parent, _, child = name.rpartition(".")
    if parent and parent in sys.modules:
        setattr(sys.modules[parent], child, module)
    return module


@contextlib.contextmanager
def _patch_dp(name, new=mock.DEFAULT, **kwargs):
    """Patch `name` in every data_parser module that holds it.

    data_parser is a package of topic modules that import shared helpers by name,
    so patching only the package attribute would miss the copies the functions use.
    """
    from anibot.utils import data_parser

    original = getattr(data_parser, name)
    if new is mock.DEFAULT:
        factory = mock.AsyncMock if inspect.iscoroutinefunction(original) else mock.MagicMock
        new = factory(**kwargs)
    # The package imports all of its submodules, so they are already in sys.modules.
    prefix = data_parser.__name__ + "."
    modules = [data_parser] + [
        module for module_name, module in list(sys.modules.items()) if module_name.startswith(prefix)
    ]
    with contextlib.ExitStack() as stack:
        for module in modules:
            if getattr(module, name, None) is original:
                stack.enter_context(mock.patch.object(module, name, new))
        yield new


@contextlib.contextmanager
def _patch_helper(name, new=mock.DEFAULT, **kwargs):
    """Patch `name` in `anibot.utils.helper` and every submodule that holds it."""
    from anibot.utils import helper

    original = getattr(helper, name)
    if new is mock.DEFAULT:
        factory = mock.AsyncMock if inspect.iscoroutinefunction(original) else mock.MagicMock
        new = factory(**kwargs)
    prefix = helper.__name__ + "."
    modules = [helper] + [
        module for module_name, module in list(sys.modules.items()) if module_name.startswith(prefix)
    ]
    with contextlib.ExitStack() as stack:
        for module in modules:
            if getattr(module, name, None) is original:
                stack.enter_context(mock.patch.object(module, name, new))
        yield new


@contextlib.contextmanager
def _patch_anilist(name, new=mock.DEFAULT, **kwargs):
    """Patch `name` in every AniList plugin module that holds it.

    The AniList plugin is split into modules that import shared helpers by name,
    so patching only `anilist` would miss the copies the other modules use.
    """
    from anibot.plugins import (
        anilist,
        anilist_archive,
        anilist_auth,
        anilist_common,
        anilist_info,
        anilist_inline,
        anilist_list,
        anilist_progress,
        anilist_progress_card,
        anilist_score,
        anilist_settings,
        anilist_staff,
        anilist_user,
    )

    modules = (
        anilist,
        anilist_archive,
        anilist_auth,
        anilist_common,
        anilist_info,
        anilist_inline,
        anilist_list,
        anilist_progress,
        anilist_progress_card,
        anilist_score,
        anilist_settings,
        anilist_staff,
        anilist_user,
    )
    try:
        original = next(getattr(module, name) for module in modules if hasattr(module, name))
    except StopIteration:
        raise AttributeError(f"no AniList plugin module has {name!r}") from None
    if new is mock.DEFAULT:
        factory = mock.AsyncMock if inspect.iscoroutinefunction(original) else mock.MagicMock
        new = factory(**kwargs)
    with contextlib.ExitStack() as stack:
        for module in modules:
            if getattr(module, name, None) is original:
                stack.enter_context(mock.patch.object(module, name, new))
        yield new


class _Filter:
    """Composable stand-in for pyrogram filters (supports &, |, ~ and calling)."""

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs

    def __call__(self, *args, **kwargs):
        return _Filter(*args, **kwargs)

    def __and__(self, other):
        return _Filter(self, other)

    __rand__ = __or__ = __ror__ = __and__

    def __invert__(self):
        return _Filter(self)


def _install_pyrogram_stub() -> None:
    _install_pyrogram_client()
    _install_pyrogram_filters_and_enums()
    _install_pyrogram_errors()
    _install_pyrogram_types()
    _install_pyrogram_raw()


def _raw_getattr_for(cache: dict):
    """Module __getattr__ that makes (and remembers) a kwargs-only stand-in class per name."""

    def _raw_getattr(attr: str):
        if attr.startswith("__"):
            raise AttributeError(attr)
        return cache.setdefault(attr, type(attr, (), {"__init__": lambda self, **kw: self.__dict__.update(kw)}))

    return _raw_getattr


def _install_pyrogram_raw() -> None:
    """Bare `pyrogram.raw` (TL types and functions) so rich_buttons imports offline."""
    _register("pyrogram.raw", types.ModuleType("pyrogram.raw"))
    for sub in ("types", "functions", "functions.messages"):
        module = _register(f"pyrogram.raw.{sub}", types.ModuleType(f"pyrogram.raw.{sub}"))
        module.__getattr__ = _raw_getattr_for({})


def _install_pyrogram_client() -> None:
    pyrogram = _register("pyrogram", types.ModuleType("pyrogram"))

    class Client:
        def __init__(self, name="client", **kwargs):
            self.name = name
            self.me = None

        @staticmethod
        def _decorator(*args, **kwargs):
            def wrap(func):
                return func

            return wrap

        on_message = on_edited_message = on_callback_query = on_inline_query = _decorator

        async def start(self, *args, **kwargs):
            return self

        async def stop(self, *args, **kwargs):
            return self

    async def idle():
        return None

    pyrogram.Client = Client
    pyrogram.idle = idle


def _install_pyrogram_filters_and_enums() -> None:
    filters_mod = _register("pyrogram.filters", types.ModuleType("pyrogram.filters"))
    for attr in ("command", "regex", "user", "private", "group", "text", "chat", "create"):
        setattr(filters_mod, attr, _Filter())
    filters_mod.__getattr__ = lambda attr: _Filter()

    enums_mod = _register("pyrogram.enums", types.ModuleType("pyrogram.enums"))
    enums_mod.ChatType = enum.Enum(
        "ChatType", "PRIVATE BOT GROUP SUPERGROUP CHANNEL"
    )
    enums_mod.ChatMemberStatus = enum.Enum(
        "ChatMemberStatus", "OWNER ADMINISTRATOR MEMBER RESTRICTED LEFT BANNED"
    )
    enums_mod.ParseMode = enum.Enum("ParseMode", "DEFAULT MARKDOWN HTML DISABLED")
    enums_mod.ButtonStyle = enum.Enum("ButtonStyle", "DEFAULT PRIMARY SUCCESS DANGER")
    _register("pyrogram.enums.parse_mode", types.ModuleType("pyrogram.enums.parse_mode"))
    sys.modules["pyrogram.enums.parse_mode"].ParseMode = enums_mod.ParseMode


def _install_pyrogram_errors() -> None:
    errors_mod = _register("pyrogram.errors", types.ModuleType("pyrogram.errors"))

    class RPCError(Exception):
        pass

    class FloodWait(RPCError):
        def __init__(self, value: int = 0):
            super().__init__(value)
            self.value = value

    errors_mod.RPCError = RPCError
    errors_mod.FloodWait = FloodWait
    _error_cache: dict = {}

    def _errors_getattr(attr: str):
        if attr.startswith("__"):
            raise AttributeError(attr)
        if attr not in _error_cache:
            _error_cache[attr] = type(attr, (RPCError,), {})
        return _error_cache[attr]

    errors_mod.__getattr__ = _errors_getattr


def _install_pyrogram_types() -> None:
    types_mod = _register("pyrogram.types", types.ModuleType("pyrogram.types"))

    class InlineKeyboardButton:
        def __init__(self, text, callback_data=None, url=None, **kwargs):
            self.text = text
            self.callback_data = callback_data
            self.url = url
            self.style = kwargs.get("style")

    class InlineKeyboardMarkup:
        def __init__(self, inline_keyboard):
            self.inline_keyboard = inline_keyboard

    class _InputMedia:
        def __init__(self, media, caption=None, **kwargs):
            self.media = media
            self.caption = caption

    types_mod.InlineKeyboardButton = InlineKeyboardButton
    types_mod.InlineKeyboardMarkup = InlineKeyboardMarkup
    types_mod.InputMediaPhoto = type("InputMediaPhoto", (_InputMedia,), {})
    types_mod.InputMediaVideo = type("InputMediaVideo", (_InputMedia,), {})
    _type_cache: dict = {}

    def _types_getattr(attr: str):
        if attr.startswith("__"):
            raise AttributeError(attr)
        if attr not in _type_cache:
            _type_cache[attr] = type(attr, (), {})
        return _type_cache[attr]

    types_mod.__getattr__ = _types_getattr


def _install_motor_stub() -> None:
    _register("motor", types.ModuleType("motor"))
    motor_asyncio = _register("motor.motor_asyncio", types.ModuleType("motor.motor_asyncio"))
    motor_core = _register("motor.core", types.ModuleType("motor.core"))
    motor_asyncio.AsyncIOMotorClient = lambda *args, **kwargs: mock.MagicMock(name="MotorClient")
    for name in ("AgnosticClient", "AgnosticDatabase", "AgnosticCollection"):
        setattr(motor_core, name, type(name, (), {}))


def _install_pymongo_stub() -> None:
    _register("pymongo", types.ModuleType("pymongo"))
    errors_mod = _register("pymongo.errors", types.ModuleType("pymongo.errors"))
    errors_mod.PyMongoError = type("PyMongoError", (Exception,), {})
    errors_mod.OperationFailure = type("OperationFailure", (errors_mod.PyMongoError,), {})
    errors_mod.DuplicateKeyError = type("DuplicateKeyError", (errors_mod.PyMongoError,), {})


def _install_bson_stub() -> None:
    _register("bson", types.ModuleType("bson"))
    errors_mod = _register("bson.errors", types.ModuleType("bson.errors"))
    objectid_mod = _register("bson.objectid", types.ModuleType("bson.objectid"))

    class InvalidId(ValueError):
        pass

    class ObjectId(str):
        def __new__(cls, value=""):
            if not re.fullmatch(r"[0-9a-fA-F]{24}", str(value)):
                raise InvalidId(value)
            return super().__new__(cls, value)

    errors_mod.InvalidId = InvalidId
    objectid_mod.ObjectId = ObjectId


def _install_simple_stubs() -> None:
    if _missing("dotenv"):
        dotenv = _register("dotenv", types.ModuleType("dotenv"))
        dotenv.load_dotenv = lambda *args, **kwargs: False
    if _missing("natsort"):
        natsort = _register("natsort", types.ModuleType("natsort"))
        natsort.natsorted = lambda iterable, *args, **kwargs: sorted(iterable)
    if _missing("tracemoepy"):
        tracemoepy = _register("tracemoepy", types.ModuleType("tracemoepy"))
        tracemoepy.AsyncTrace = mock.MagicMock(name="AsyncTrace")
        async_trace_mod = _register("tracemoepy.async_trace", types.ModuleType("tracemoepy.async_trace"))
        async_trace_mod.AsyncTrace = tracemoepy.AsyncTrace
        errors_mod = _register("tracemoepy.errors", types.ModuleType("tracemoepy.errors"))
        errors_mod.ServerError = type("ServerError", (Exception,), {})


_REAL_PYROGRAM = not _missing("pyrogram")
if not _REAL_PYROGRAM:
    _install_pyrogram_stub()
if _missing("motor"):
    _install_motor_stub()
if _missing("pymongo"):
    _install_pymongo_stub()
if _missing("bson"):
    _install_bson_stub()
_install_simple_stubs()


def _all_callback_data(markup) -> list[str]:
    return [
        btn.callback_data
        for row in markup.inline_keyboard
        for btn in row
        if getattr(btn, "callback_data", None)
    ]


def _iter_package_sources():
    for py_file in sorted(PACKAGE_ROOT.rglob("*.py")):
        yield py_file, py_file.read_text(encoding="utf-8")


def _drive(coro):
    """Run a coroutine to completion without an event loop.

    Sandboxed Windows hosts cannot create asyncio loops (the self-pipe needs a
    localhost socketpair), and every awaited I/O call in these tests is mocked, so
    the coroutine must finish without ever suspending.
    """
    try:
        coro.send(None)
    except StopIteration as stop:
        # Same as stop.value; static analysers infer .value as None and flag unpacking.
        return next(iter(stop.args), None)
    coro.close()
    raise AssertionError("coroutine suspended on real I/O; mock the awaited call")


async def _await_in_order(*awaitables):
    """Loop-free stand-in for asyncio.gather."""
    return [await aw for aw in awaitables]


def _reset_sfw_cache():
    """The 18+ filter answer is cached per chat; clear it when a test swaps the policy."""
    from anibot.utils.helper import invalidate_sfw_cache

    invalidate_sfw_cache()


def async_test(func):
    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        return _drive(func(self, *args, **kwargs))

    return wrapper


async def _inline_to_thread(func, /, *args, **kwargs):
    return func(*args, **kwargs)


# ---------------------------------------------------------------------------
# Core runtime (anibot/__init__.py)
# ---------------------------------------------------------------------------


class TestCoreRuntimeConfig(unittest.TestCase):
    def test_parse_owner_ids_dedupes_and_supports_commas(self):
        import anibot

        self.assertEqual(anibot._parse_owner_ids("11, 22 22,33"), [11, 22, 33])

    def test_parse_owner_ids_rejects_invalid_or_empty(self):
        import anibot

        with self.assertRaises(RuntimeError):
            anibot._parse_owner_ids("11 abc")
        with self.assertRaises(RuntimeError):
            anibot._parse_owner_ids("0")
        with self.assertRaises(RuntimeError):
            anibot._parse_owner_ids("   ")

    def test_support_chat_handle_defaults_and_normalizes(self):
        import anibot

        norm = anibot._normalize_chat_handle
        self.assertEqual(norm("", "@fools_club"), "@fools_club")
        self.assertEqual(norm("   ", "@fools_club"), "@fools_club")
        self.assertEqual(norm("my_support", "@fools_club"), "@my_support")
        self.assertEqual(norm(" @my_support ", "@fools_club"), "@my_support")
        self.assertEqual(norm("https://t.me/+abc", "@fools_club"), "https://t.me/+abc")

    @staticmethod
    def _reload_anibot(**env):
        import anibot

        try:
            with mock.patch.dict(os.environ, env):
                importlib.reload(anibot)
                return anibot.BOT_NAME, list(anibot.TRIGGERS), anibot.ANILIST_REDIRECT_URL
        finally:
            importlib.reload(anibot)

    def test_bot_name_normalized_to_single_leading_at(self):
        self.assertEqual(self._reload_anibot(BOT_NAME="my_bot")[0], "@my_bot")
        self.assertEqual(self._reload_anibot(BOT_NAME="@my_bot")[0], "@my_bot")
        self.assertEqual(self._reload_anibot(BOT_NAME="  @my_bot  ")[0], "@my_bot")
        self.assertEqual(self._reload_anibot(BOT_NAME="")[0], "")

    def test_empty_env_overrides_fall_back_to_defaults(self):
        _, triggers, redirect = self._reload_anibot(TRIGGERS="", ANILIST_REDIRECT_URL="")
        self.assertEqual(triggers, ["/", "!"])
        self.assertEqual(redirect, "https://anilist.co/api/v2/oauth/pin")
        self.assertEqual(self._reload_anibot(ANILIST_REDIRECT_URL="https://me.example/anilist")[2],
                         "https://me.example/anilist")

    def test_webapp_url_never_derives_from_the_pin_page(self):
        import anibot

        with mock.patch.dict(os.environ, {"WEBAPP_URL": ""}):
            for redirect, expected in (("", ""), ("https://anilist.co/api/v2/oauth/pin", ""),
                                       ("https://me.example/anilist", "https://me.example/app")):
                with self.subTest(redirect=redirect), mock.patch.dict(os.environ, {"ANILIST_REDIRECT_URL": redirect}):
                    self.assertEqual(anibot._default_webapp_url(), expected)

    def test_invalid_integer_env_raises_clear_error(self):
        import anibot

        try:
            with mock.patch.dict(os.environ, {"API_ID": "not-a-number"}), \
                    self.assertRaisesRegex(RuntimeError, "API_ID"):
                importlib.reload(anibot)
        finally:
            importlib.reload(anibot)

    def test_bot_name_command_variants_never_double_at(self):
        """Every `f"cmd{BOT_NAME}"` caller must rely on BOT_NAME's own leading '@'."""
        offenders = []
        for py_file, src in _iter_package_sources():
            if "@{BOT_NAME}" in src or "@{bot_handle}" in src and "_bot_username" not in src:
                offenders.append(py_file.name)
        self.assertEqual(offenders, [])

        from anibot.plugins.anilist_common import _bot_username, _extract_command_name
        from anibot.utils.data_parser import _bot_username as parser_bot_username

        self.assertNotIn("@", _bot_username())
        self.assertNotIn("@", parser_bot_username())
        self.assertEqual(_extract_command_name("/flex@Some_User_Bot extra"), "flex")
        self.assertEqual(_extract_command_name("!ME"), "me")
        self.assertEqual(_extract_command_name(""), "")


# ---------------------------------------------------------------------------
# anibot/utils/helper.py
# ---------------------------------------------------------------------------


class TestBoundedDict(unittest.TestCase):
    def test_evicts_oldest(self):
        from anibot.utils.helper import BoundedDict

        cache = BoundedDict(maxsize=2)
        cache["a"] = 1
        cache["b"] = 2
        cache["c"] = 3
        self.assertNotIn("a", cache)
        self.assertEqual(list(cache.keys()), ["b", "c"])

    def test_getitem_refreshes_recency(self):
        from anibot.utils.helper import BoundedDict

        cache = BoundedDict(maxsize=2)
        cache["a"] = 1
        cache["b"] = 2
        self.assertEqual(cache["a"], 1)
        cache["c"] = 3
        self.assertIn("a", cache)
        self.assertNotIn("b", cache)
        self.assertEqual(list(cache.keys()), ["a", "c"])

    def test_get_refreshes_recency_and_defaults(self):
        from anibot.utils.helper import BoundedDict

        cache = BoundedDict(maxsize=2)
        cache["a"] = 1
        cache["b"] = 2
        self.assertEqual(cache.get("a"), 1)
        self.assertEqual(cache.get("missing", "dflt"), "dflt")
        self.assertIsNone(cache.get("missing"))
        cache["c"] = 3
        self.assertEqual(list(cache.keys()), ["a", "c"])

    def test_overwrite_refreshes_recency_without_growth(self):
        from anibot.utils.helper import BoundedDict

        cache = BoundedDict(maxsize=2)
        cache["a"] = 1
        cache["b"] = 2
        cache["a"] = 10
        cache["c"] = 3
        self.assertEqual(dict(cache), {"a": 10, "c": 3})
        self.assertLessEqual(len(cache), 2)

    def test_rejects_non_positive_maxsize(self):
        from anibot.utils.helper import BoundedDict

        with self.assertRaises(ValueError):
            BoundedDict(maxsize=0)
        with self.assertRaises(ValueError):
            BoundedDict(maxsize=-5)


class TestProgressButtons(unittest.TestCase):
    @staticmethod
    def _labels(markup, row: int) -> list[str]:
        return [btn.text for btn in markup.inline_keyboard[row]]

    def test_progress_buttons_scale_with_total(self):
        from anibot.utils.buttons import get_progress_buttons

        kb_8 = get_progress_buttons("ANIME", 1, 2, 8, 99)
        self.assertEqual(self._labels(kb_8, 0), ["+1"])

        kb_25 = get_progress_buttons("ANIME", 1, 20, 25, 99)
        self.assertEqual(self._labels(kb_25, 0), ["+1", "+10"])
        # +10 from 20 with total 25 should clamp to 25
        self.assertEqual(kb_25.inline_keyboard[0][1].callback_data, "prog_ANIME_1_25_99")

        kb_1200 = get_progress_buttons("MANGA", 2, 5, 1200, 99)
        self.assertEqual(self._labels(kb_1200, 0), ["+1", "+10", "+100", "+1000"])
        self.assertEqual(kb_1200.inline_keyboard[2][0].text, "Set 0")

    def test_unknown_total_none_offers_all_steps_without_upper_clamp(self):
        from anibot.utils.buttons import get_progress_buttons

        kb = get_progress_buttons("ANIME", 7, 12, None, 99)
        self.assertEqual(self._labels(kb, 0), ["+1", "+10", "+100", "+1000"])
        self.assertEqual(self._labels(kb, 1), ["-1", "-10", "-100", "-1000"])
        self.assertEqual(kb.inline_keyboard[0][3].callback_data, "prog_ANIME_7_1012_99")

    def test_placeholder_total_zero_behaves_like_unknown(self):
        from anibot.utils.buttons import get_progress_buttons

        kb = get_progress_buttons("MANGA", 7, 3, 0, 99)
        self.assertEqual(self._labels(kb, 0), ["+1", "+10", "+100", "+1000"])
        # total=0 must not clamp increments down to 0
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, "prog_MANGA_7_4_99")

    def test_decrements_clamp_at_zero(self):
        from anibot.utils.buttons import get_progress_buttons

        kb = get_progress_buttons("ANIME", 7, 3, 24, 99)
        neg = {btn.text: btn.callback_data for btn in kb.inline_keyboard[1]}
        self.assertEqual(neg["-1"], "prog_ANIME_7_2_99")
        self.assertEqual(neg["-10"], "prog_ANIME_7_0_99")
        self.assertEqual(kb.inline_keyboard[2][0].callback_data, "prog_ANIME_7_0_99")

    def test_callback_data_fits_telegram_limit(self):
        from anibot.utils.buttons import get_progress_buttons

        kb = get_progress_buttons("MANGA", 999999, 5, None, CHANNEL_ID)
        for data in _all_callback_data(kb):
            self.assertLessEqual(len(data.encode("utf-8")), MAX_CALLBACK_BYTES, data)


class TestHelperUtilities(unittest.TestCase):
    def test_clog_sends_text_then_named_files(self):
        from anibot.utils import helper

        docs = []
        bot = mock.MagicMock()
        bot.send_message = mock.AsyncMock()
        bot.send_document = mock.AsyncMock(side_effect=lambda chat, doc: docs.append((doc.name, doc.getvalue())))
        with _patch_helper("anibot", bot):
            _drive(helper.clog("x", "y" * 5000, "t", msg="M", cq="C", send_as_file=42))
        sent = bot.send_message.await_args.kwargs["text"]
        self.assertTrue(sent.startswith("#X  #T\n\nyyy") and sent.endswith("\n...[truncated]"))
        self.assertEqual([name for name, _ in docs], ["full_log.txt", "query_data.txt", "dataInQuestion.txt"])
        self.assertEqual(docs[1][1], b"M\n\n\n\nC\n\n\n\n")
        self.assertEqual(docs[2][1], b"42")

    def test_chunk_lines_respects_budget_and_separator(self):
        from anibot.utils.helper import chunk_lines

        self.assertEqual(chunk_lines([], 10), [])
        self.assertEqual(chunk_lines(["aaa", "bbb", "ccc"], 7), ["aaa\nbbb", "ccc"])
        self.assertEqual(chunk_lines(["aa", "bb", "cc"], 6, sep=", "), ["aa, bb", "cc"])
        # An item longer than the budget is kept whole, on its own.
        self.assertEqual(chunk_lines(["x" * 12, "y"], 5), ["x" * 12, "y"])

    def test_get_btns_worst_case_callback_lengths(self):
        from anibot.utils.buttons import get_btns

        anime_result = (
            "https://img/1",
            ["caption", True],
            [999999, True, 999999999, True, "False"],
            888888,
            777777,
        )
        airing_result = (
            ["https://img/1", "caption"],
            ["https://anilist.co/anime/1", True],
            [999999, True, 999999999, False, "False"],
        )
        char_result = ("https://img/c", ["caption", True], [999999, True])
        markups = [
            get_btns("ANIME", CHANNEL_ID, anime_result, list_query="abcdef", list_page=99, auth=True),
            get_btns("AIRING", CHANNEL_ID, airing_result, list_query="abcdef", list_page=99, auth=True),
            get_btns("CHARACTER", CHANNEL_ID, char_result, list_query="abcdef", list_page=99, auth=True),
            get_btns("SCHEDULED", CHANNEL_ID, [3]),
        ]
        for markup in markups:
            for data in _all_callback_data(markup):
                self.assertLessEqual(len(data.encode("utf-8")), MAX_CALLBACK_BYTES, data)

        relation_labels = [btn.text for row in markups[0].inline_keyboard for btn in row]
        self.assertIn("Prequel", relation_labels)
        self.assertIn("Sequel", relation_labels)
        self.assertIn("Progress", relation_labels)

    def test_scheduled_buttons_bounds(self):
        from anibot.utils.buttons import get_btns

        monday = get_btns("SCHEDULED", 5, [0])
        sunday = get_btns("SCHEDULED", 5, [6])
        self.assertEqual([b.text for b in monday.inline_keyboard[0]], ["Tuesday"])
        self.assertEqual([b.text for b in sunday.inline_keyboard[0]], ["Saturday"])

    def test_checked_cb_warns_over_limit(self):
        from anibot.utils.helper import _checked_cb

        ok = "x" * MAX_CALLBACK_BYTES
        self.assertEqual(_checked_cb(ok), ok)
        with self.assertLogs("anibot.utils.helper", level="WARNING"):
            _checked_cb("x" * (MAX_CALLBACK_BYTES + 1))

    def test_rand_key_is_short_hex(self):
        from anibot.utils.helper import rand_key

        key = rand_key()
        self.assertRegex(key, r"^[0-9a-f]{6}$")

    def test_ordinals_and_durations(self):
        from anibot.utils.helper import format_duration_ms, ordinal_suffix

        self.assertEqual([ordinal_suffix(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 101)],
                         ["st", "nd", "rd", "th", "th", "th", "th", "st", "nd", "st"])
        self.assertEqual(ordinal_suffix(""), "th")
        self.assertEqual(format_duration_ms(0), "0 Seconds")
        self.assertEqual(format_duration_ms(-5), "0 Seconds")
        self.assertEqual(
            format_duration_ms(((1 * 24 + 1) * 60 + 1) * 60 * 1000 + 1000 + 1),
            "1 Days, 1 Hours, 1 Minutes, 1 Seconds, 1 ms",
        )

    def test_format_countdown_drops_seconds(self):
        from anibot.utils.helper import format_countdown

        self.assertEqual(format_countdown(0), "")
        self.assertEqual(format_countdown(-3), "")
        self.assertEqual(format_countdown(45), "Less than a minute")
        self.assertEqual(format_countdown(60), "1 Minutes")
        self.assertEqual(format_countdown(372800), "4 Days, 7 Hours, 33 Minutes")

    def test_season_and_day_helpers(self):
        from anibot.utils.helper import (
            country_to_flag,
            get_current_season,
            get_weekday_name,
        )

        season, year = get_current_season()
        self.assertIn(season, ("WINTER", "SPRING", "SUMMER", "FALL"))
        self.assertIsInstance(year, int)
        self.assertEqual(get_weekday_name(0), "Monday")
        self.assertEqual(get_weekday_name(6), "Sunday")
        self.assertEqual(country_to_flag("XX"), "")
        self.assertTrue(country_to_flag("JP"))

    def test_get_thread_id_requires_topic_message(self):
        from anibot.utils.helper import get_thread_id

        self.assertIsNone(get_thread_id(None))
        reply_chain = types.SimpleNamespace(topic_message=False, message_thread_id=55)
        topic_msg = types.SimpleNamespace(topic_message=True, message_thread_id=77)
        self.assertIsNone(get_thread_id(reply_chain))
        self.assertEqual(get_thread_id(topic_msg), 77)
        # Kurigram never sets the Bot API's is_topic_message.
        self.assertIsNone(get_thread_id(types.SimpleNamespace(is_topic_message=True, message_thread_id=77)))
        # Thread 1 is the General topic, which takes no thread ID.
        self.assertIsNone(get_thread_id(types.SimpleNamespace(topic_message=True, message_thread_id=1)))

    @unittest.skipUnless(_REAL_PYROGRAM, "needs kurigram's real Message class")
    def test_get_thread_id_on_real_kurigram_topic_messages(self):
        from pyrogram.types import Message

        from anibot.utils.helper import get_thread_id

        # Shapes from a forum supergroup: /settopic replying to the topic root
        # (no reply_to_top_message_id) and replying inside the topic.
        to_root = Message(id=88, topic_message=True, message_thread_id=82, reply_to_message_id=82)
        in_topic = Message(id=90, topic_message=True, message_thread_id=82,
                           reply_to_message_id=89, reply_to_top_message_id=82)
        general = Message(id=95)
        self.assertEqual(get_thread_id(to_root), 82)
        self.assertEqual(get_thread_id(in_topic), 82)
        self.assertIsNone(get_thread_id(general))

    @async_test
    async def test_settopic_binds_the_current_forum_topic(self):
        from anibot.plugins import bot_topics

        topics = mock.MagicMock(update_one=mock.AsyncMock(), delete_one=mock.AsyncMock())
        note = mock.MagicMock()
        handler = bot_topics.set_topic_cmd.__wrapped__
        # Kurigram's fields for /settopic replying to the topic root (no
        # reply_to_top_message_id) and replying inside the topic.
        for msg_id, reply_to, top in ((88, 82, None), (90, 89, 82)):
            topics.update_one.reset_mock()
            note.reset_mock()
            message = types.SimpleNamespace(
                id=msg_id, text="/settopic", caption=None, topic_message=True, message_thread_id=82,
                reply_to_message_id=reply_to, reply_to_top_message_id=top,
                chat=types.SimpleNamespace(id=-1005978823107), reply_text=mock.AsyncMock())
            with mock.patch.object(bot_topics, "_is_chat_admin", mock.AsyncMock(return_value=True)), \
                    mock.patch.object(bot_topics, "TOPIC_GROUPS", topics), \
                    mock.patch.object(bot_topics, "note_topic_change", note):
                await handler(mock.MagicMock(), message)
            topics.update_one.assert_awaited_once_with(
                {"_id": -1005978823107}, {"$set": {"thread_id": 82}}, upsert=True)
            note.assert_called_once_with(-1005978823107, 82)
            self.assertIn("Bound", message.reply_text.await_args.args[0])

    @async_test
    async def test_term_runs_noninteractive_without_stdin(self):
        from anibot.plugins import bot_owner

        proc = mock.MagicMock(communicate=mock.AsyncMock(return_value=(b"ok", b"")))
        spawn = mock.AsyncMock(return_value=proc)
        message = types.SimpleNamespace(
            text="/termwait sudo apt-get install -y htop", caption=None, reply_text=mock.AsyncMock())
        with mock.patch.dict(os.environ, {"ALLOW_SUDO": "true"}), \
                mock.patch.object(bot_owner.asyncio, "create_subprocess_shell", spawn):
            await bot_owner.terminal.__wrapped__(mock.MagicMock(), message)
        self.assertEqual(spawn.await_args.args, ("sudo apt-get install -y htop",))
        kwargs = spawn.await_args.kwargs
        self.assertEqual(kwargs["env"]["DEBIAN_FRONTEND"], "noninteractive")
        self.assertEqual(kwargs["env"]["PATH"], os.environ["PATH"])
        self.assertIs(kwargs["stdin"], bot_owner.asyncio.subprocess.DEVNULL)
        self.assertIn("ok", message.reply_text.await_args.args[0])

    @async_test
    async def test_term_sudo_is_opt_in(self):
        from anibot.plugins import bot_owner

        spawn = mock.AsyncMock(return_value=mock.MagicMock(
            communicate=mock.AsyncMock(return_value=(b"ok", b""))))
        for allow, cmd, runs in (
            ("", "sudo apt-get update", False),
            ("false", "ls && sudo id", False),
            ("true", "sudo apt-get update", True),
            ("", "apt-cache search sudo; ls /usr/bin/sudo; echo 'sudo'", True),
            ("", "FOO=1 sudo id", False),
            ("", "echo $(sudo id)", False),
        ):
            spawn.reset_mock()
            message = types.SimpleNamespace(text=f"/termwait {cmd}", caption=None, reply_text=mock.AsyncMock())
            with mock.patch.dict(os.environ, {"ALLOW_SUDO": allow}), \
                    mock.patch.object(bot_owner.asyncio, "create_subprocess_shell", spawn):
                await bot_owner.terminal.__wrapped__(mock.MagicMock(), message)
            self.assertEqual(spawn.await_count, int(runs), cmd)
            if not runs:
                self.assertIn("ALLOW_SUDO=true", message.reply_text.await_args.args[0])

    @unittest.skipUnless(os.name == "posix", "uses POSIX process groups and shell sleep")
    def test_term_timeout_stops_the_whole_process_group(self):
        import asyncio

        from anibot.plugins import bot_owner

        # The shell exits at once; its background child traps TERM and needs 0.5s to clean up.
        marker = Path(tempfile.mkdtemp()) / "cleaned"
        script = f"trap 'sleep 0.5; touch {marker}; exit 0' TERM; sleep 30 & wait"

        async def run():
            proc = await asyncio.create_subprocess_shell(
                f'sh -c "{script}" & exit 0', start_new_session=True,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await asyncio.sleep(0.3)
            return proc.pid, await bot_owner._stop_process_group(proc)

        pgid, stopped = asyncio.run(run())
        self.assertTrue(stopped)
        self.assertTrue(marker.exists(), "SIGKILL came before the TERM grace period")
        self.assertFalse(bot_owner._group_has_live_process(pgid))

    @async_test
    async def test_stats_counts_current_collections_and_anibot2_repo(self):
        from anibot.plugins import bot_maintenance

        names = ("USERS", "AUTH_USERS", "GROUPS", "SFW_GROUPS", "HEADLINES_GROUPS",
                 "MAL_HEADLINES_GROUPS", "AIRING_GROUPS", "CRUNCHY_GROUPS",
                 "CONNECTED_CHANNELS", "TOPIC_GROUPS", "IGNORE")
        colls = {name: mock.MagicMock(estimated_document_count=mock.AsyncMock(return_value=i + 1))
                 for i, name in enumerate(names)}
        response = mock.MagicMock(status=200)
        response.json = mock.AsyncMock(return_value={"stargazers_count": 7, "forks": 3})
        ctx = mock.MagicMock()
        ctx.__aenter__ = mock.AsyncMock(return_value=response)
        ctx.__aexit__ = mock.AsyncMock(return_value=False)
        session = mock.MagicMock(get=mock.MagicMock(return_value=ctx))
        status_msg = mock.MagicMock(edit_text=mock.AsyncMock())
        message = mock.MagicMock(reply_text=mock.AsyncMock(return_value=status_msg))
        with contextlib.ExitStack() as stack:
            for name, coll in colls.items():
                stack.enter_context(mock.patch.object(bot_maintenance, name, coll))
            stack.enter_context(mock.patch.object(bot_maintenance, "get_session", mock.AsyncMock(return_value=session)))
            # _drive runs without an event loop, so await the counts one by one.
            stack.enter_context(mock.patch.object(bot_maintenance.asyncio, "gather", _await_in_order))
            await bot_maintenance.stats_.__wrapped__(mock.MagicMock(), message)
        self.assertEqual(session.get.call_args.args[0], "https://api.github.com/repos/lostb053/anibot2")
        text = status_msg.edit_text.await_args.args[0]
        for label, count in (("Connected Channels", 9), ("Feed Topic Groups", 10),
                             ("Banned Users", 11), ("Stargazers", 7), ("Forks", 3)):
            self.assertIn(f"**{label}:** {count}", text)

    def test_extract_user_id_fallbacks(self):
        from anibot.utils.helper import extract_user_id

        self.assertEqual(extract_user_id(SimpleNamespace(from_user=SimpleNamespace(id=1), sender_chat=None, chat=SimpleNamespace(id=9))), 1)
        self.assertEqual(extract_user_id(SimpleNamespace(from_user=None, sender_chat=SimpleNamespace(id=-100), chat=SimpleNamespace(id=9))), -100)
        self.assertEqual(extract_user_id(SimpleNamespace(from_user=None, sender_chat=None, chat=SimpleNamespace(id=9))), 9)

    @async_test
    async def test_ttl_caches_hit_and_invalidate(self):
        from anibot.utils import helper

        helper.invalidate_ignored_user_cache()
        helper.invalidate_disabled_cmds_cache()

        mock_ignore = mock.MagicMock()
        mock_ignore.find_one = mock.AsyncMock(return_value={"_id": 42})
        with _patch_helper("IGNORE", mock_ignore):
            self.assertTrue(await helper.is_user_ignored(42))
            self.assertTrue(await helper.is_user_ignored(42))
            self.assertEqual(mock_ignore.find_one.await_count, 1)
            helper.invalidate_ignored_user_cache(42)
            self.assertTrue(await helper.is_user_ignored(42))
            self.assertEqual(mock_ignore.find_one.await_count, 2)

        mock_dc = mock.MagicMock()
        mock_dc.find_one = mock.AsyncMock(return_value={"_id": -1001, "cmd_list": "anime manga"})
        with _patch_helper("DISABLED_CMDS", mock_dc):
            self.assertTrue(await helper.is_cmd_disabled(-1001, "anime"))
            self.assertFalse(await helper.is_cmd_disabled(-1001, "staff"))
            self.assertEqual(mock_dc.find_one.await_count, 1)
            helper.invalidate_disabled_cmds_cache(-1001)
            self.assertTrue(await helper.is_cmd_disabled(-1001, "manga"))
            self.assertEqual(mock_dc.find_one.await_count, 2)


# ---------------------------------------------------------------------------
# anibot/plugins/saucenao.py
# ---------------------------------------------------------------------------


class TestOAuthState(unittest.TestCase):
    def setUp(self):
        from anibot.utils import helper

        self.helper = helper

    @async_test
    async def test_create_and_consume_once(self):
        store = {}

        async def find_one(query):
            for doc in store.values():
                if doc.get("user") == query.get("user"):
                    return doc
            return None

        async def delete_many(query):
            for key in [k for k, doc in store.items() if doc.get("user") == query.get("user")]:
                store.pop(key, None)

        async def insert_one(doc):
            store[doc["_id"]] = doc

        async def find_one_and_delete(query):
            return store.pop(query["_id"], None)

        coll = mock.MagicMock(
            find_one=find_one,
            delete_many=delete_many,
            insert_one=insert_one,
            find_one_and_delete=find_one_and_delete,
        )
        with _patch_helper("OAUTH_STATES", coll):
            token = await self.helper.create_oauth_state(4242)
            self.assertGreaterEqual(len(token), 32)
            self.assertRegex(token, r"^[A-Za-z0-9_-]+$")  # safe in a URL without encoding
            # Calling /auth again while active reuses the exact same session token.
            self.assertEqual(await self.helper.create_oauth_state(4242), token)
            self.assertEqual(len(store), 1)
            self.assertEqual(await self.helper.consume_oauth_state(token), 4242)
            self.assertIsNone(await self.helper.consume_oauth_state(token))
            self.assertIsNone(await self.helper.consume_oauth_state(""))

            # An expired active token is replaced on a fresh /auth call.
            stale_token = await self.helper.create_oauth_state(4242)
            store[stale_token]["created_at"] = datetime(2000, 1, 1, tzinfo=UTC)
            fresh_token = await self.helper.create_oauth_state(4242)
            self.assertNotEqual(fresh_token, stale_token)
            self.assertNotIn(stale_token, store)
            self.assertEqual(await self.helper.consume_oauth_state(fresh_token), 4242)

            token = await self.helper.create_oauth_state(4242)
            store[token]["created_at"] = datetime(2000, 1, 1, tzinfo=UTC)
            self.assertIsNone(await self.helper.consume_oauth_state(token))

            token = await self.helper.create_oauth_state(4242)
            store[token]["created_at"] = store[token]["created_at"].replace(tzinfo=None)
            self.assertEqual(await self.helper.consume_oauth_state(token), 4242)

    @async_test
    async def test_callback_server_requires_valid_state(self):
        import anibot.__main__ as entry

        request = mock.MagicMock()
        request.query = {"code": "abc", "state": "bogus"}
        with mock.patch.object(entry, "BOT_NAME", "@testbot"), \
                mock.patch.object(entry, "consume_oauth_state", mock.AsyncMock(return_value=None)), \
                mock.patch.object(entry, "AUTH_USERS") as auth_users:
            auth_users.insert_one = mock.AsyncMock()
            response = await entry._oauth_anilist(request)
        self.assertEqual(response.status, 400)
        auth_users.insert_one.assert_not_awaited()

    @async_test
    async def test_callback_server_stores_owner_and_random_link_token(self):
        from aiohttp import web

        import anibot.__main__ as entry

        request = mock.MagicMock()
        request.query = {"code": "abc", "state": "good"}
        with mock.patch.object(entry, "BOT_NAME", "@testbot"), \
                mock.patch.object(entry, "consume_oauth_state", mock.AsyncMock(return_value=4242)), \
                mock.patch.object(entry, "AUTH_USERS") as auth_users:
            auth_users.insert_one = mock.AsyncMock()
            with self.assertRaises(web.HTTPFound) as redirect:
                await entry._oauth_anilist(request)
        doc = auth_users.insert_one.await_args.args[0]
        self.assertEqual((doc["code"], doc["id"], doc["owner"]), ("abc", "pending", 4242))
        self.assertGreaterEqual(len(doc["link_token"]), 32)
        self.assertEqual(
            redirect.exception.location,
            f"https://telegram.me/testbot?start=code_{doc['link_token']}",
        )


class TestSettingsButtonBan(unittest.TestCase):
    @async_test
    async def test_banned_admin_is_ignored_without_an_answer(self):
        from anibot.plugins import anilist_common

        client = mock.MagicMock()
        client.get_chat_member = mock.AsyncMock()
        cq = mock.MagicMock()
        cq.from_user.id = 777
        cq.answer = mock.AsyncMock()
        with mock.patch.object(anilist_common, "is_user_ignored", mock.AsyncMock(return_value=True)):
            allowed = await anilist_common._require_callback_admin(client, cq, -100123)
        self.assertFalse(allowed)
        cq.answer.assert_not_awaited()
        client.get_chat_member.assert_not_awaited()


class TestOAuthCodeExchange(unittest.TestCase):
    def setUp(self):
        from anibot.plugins import anilist_auth, anilist_common

        self.anilist = anilist_auth
        self.anilist_common = anilist_common
        self.message = mock.MagicMock()
        self.message.from_user.id = 4242
        self.message.reply_text = mock.AsyncMock()

    @async_test
    async def test_already_authorized_still_consumes_pending_code(self):
        with _patch_anilist("_is_user_authorized", mock.AsyncMock(return_value=True)), \
                _patch_anilist("AUTH_USERS") as auth_users:
            auth_users.find_one_and_delete = mock.AsyncMock()
            await self.anilist.code_cmd(" abc ", self.message)
        self.assertIn("/logout first", self.message.reply_text.await_args.args[0])
        auth_users.find_one_and_delete.assert_awaited_once_with({"code": "abc", "id": "pending"})

    @async_test
    async def test_timeout_shows_retry_and_consumes_pending_code(self):
        import asyncio

        session = mock.MagicMock()
        session.post.side_effect = asyncio.TimeoutError
        with _patch_anilist("_is_user_authorized", mock.AsyncMock(return_value=False)), \
                mock.patch.object(self.anilist, "get_session", mock.AsyncMock(return_value=session)), \
                _patch_anilist("AUTH_USERS") as auth_users:
            auth_users.find_one_and_delete = mock.AsyncMock()
            auth_users.insert_one = mock.AsyncMock()
            await self.anilist.code_cmd("abc", self.message)
        self.assertIn("retry", self.message.reply_text.await_args.args[0])
        auth_users.insert_one.assert_not_awaited()
        auth_users.find_one_and_delete.assert_awaited_once_with({"code": "abc", "id": "pending"})

    @async_test
    async def test_successful_exchange_asks_for_confirmation_first(self):
        response = mock.MagicMock()
        response.json = mock.AsyncMock(return_value={"access_token": FAKE_BEARER})
        ctx = mock.MagicMock()
        ctx.__aenter__ = mock.AsyncMock(return_value=response)
        ctx.__aexit__ = mock.AsyncMock(return_value=False)
        session = mock.MagicMock()
        session.post.return_value = ctx
        profile = {"name": "SomeUser", "siteUrl": "https://anilist.co/user/SomeUser"}
        with _patch_anilist("_is_user_authorized", mock.AsyncMock(return_value=False)), \
                mock.patch.object(self.anilist, "get_session", mock.AsyncMock(return_value=session)), \
                mock.patch.object(self.anilist, "_fetch_viewer_profile", mock.AsyncMock(return_value=profile)), \
                _patch_anilist("OAUTH_PENDING_LINKS") as pending, \
                _patch_anilist("AUTH_USERS") as auth_users:
            pending.delete_many = mock.AsyncMock()
            pending.insert_one = mock.AsyncMock()
            auth_users.find_one_and_delete = mock.AsyncMock()
            auth_users.update_one = mock.AsyncMock()
            await self.anilist.code_cmd("abc", self.message)
        auth_users.update_one.assert_not_awaited()
        pending.delete_many.assert_awaited_once_with({"user": 4242})
        doc = pending.insert_one.await_args.args[0]
        self.assertEqual((doc["user"], doc["token"], doc["name"]), (4242, FAKE_BEARER, "SomeUser"))
        reply = self.message.reply_text.await_args
        self.assertIn("SomeUser", reply.args[0])
        buttons = reply.kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual(
            [b.callback_data for b in buttons],
            [f"authok_{doc['_id']}_4242", f"authno_{doc['_id']}_4242"],
        )

    @staticmethod
    def _confirm_cq(data):
        cq = mock.MagicMock()
        cq.data = data
        cq.from_user.id = 4242
        cq.answer = mock.AsyncMock()
        cq.edit_message_text = mock.AsyncMock()
        return cq

    @async_test
    async def test_confirm_button_saves_token(self):
        doc = {"_id": "k1", "user": 4242, "token": FAKE_BEARER, "name": "SomeUser", "created_at": _utcnow()}
        cq = self._confirm_cq("authok_k1_4242")
        with _patch_anilist("OAUTH_PENDING_LINKS") as pending, \
                _patch_anilist("AUTH_USERS") as auth_users:
            pending.find_one_and_delete = mock.AsyncMock(return_value=doc)
            auth_users.update_one = mock.AsyncMock(return_value=SimpleNamespace(upserted_id="new"))
            await self.anilist.auth_confirm_btn.__wrapped__(None, cq)
        pending.find_one_and_delete.assert_awaited_once_with({"_id": "k1", "user": 4242})
        auth_users.update_one.assert_awaited_once_with(
            {"id": 4242},
            {"$setOnInsert": {"id": 4242, "token": FAKE_BEARER}},
            upsert=True,
        )
        self.assertIn("SomeUser", cq.edit_message_text.await_args.args[0])

    @async_test
    async def test_cancel_or_stale_button_saves_nothing(self):
        fresh = {"_id": "k1", "user": 4242, "token": FAKE_BEARER, "name": "X", "created_at": _utcnow()}
        stale = dict(fresh, created_at=_utcnow() - timedelta(minutes=11))
        for data, doc, expected in (
            ("authno_k1_4242", fresh, "Cancelled"),
            ("authok_k1_4242", stale, "expired"),
            ("authok_k1_4242", None, "expired"),
        ):
            cq = self._confirm_cq(data)
            with self.subTest(data=data, doc=bool(doc)), \
                    _patch_anilist("OAUTH_PENDING_LINKS") as pending, \
                    _patch_anilist("AUTH_USERS") as auth_users:
                pending.find_one_and_delete = mock.AsyncMock(return_value=doc)
                auth_users.update_one = mock.AsyncMock()
                await self.anilist.auth_confirm_btn.__wrapped__(None, cq)
                auth_users.update_one.assert_not_awaited()
                self.assertIn(expected, cq.edit_message_text.await_args.args[0])

    @async_test
    async def test_confirm_refuses_when_already_linked(self):
        doc = {"_id": "k1", "user": 4242, "token": FAKE_BEARER, "name": "Other", "created_at": _utcnow()}
        cq = self._confirm_cq("authok_k1_4242")
        with _patch_anilist("OAUTH_PENDING_LINKS") as pending, \
                _patch_anilist("AUTH_USERS") as auth_users:
            pending.find_one_and_delete = mock.AsyncMock(return_value=doc)
            auth_users.update_one = mock.AsyncMock(return_value=SimpleNamespace(upserted_id=None))
            await self.anilist.auth_confirm_btn.__wrapped__(None, cq)
        auth_users.update_one.assert_awaited_once_with(
            {"id": 4242},
            {"$setOnInsert": {"id": 4242, "token": FAKE_BEARER}},
            upsert=True,
        )
        self.assertIn("/logout first", cq.edit_message_text.await_args.args[0])

    @async_test
    async def test_auth_cmd_refuses_when_already_linked(self):
        for chat_id in (4242, -100123):  # private chat and group
            self.message.reset_mock()
            self.message.chat.id = chat_id
            with self.subTest(chat_id=chat_id), \
                    _patch_anilist("_is_user_authorized", mock.AsyncMock(return_value=True)), \
                    mock.patch.object(self.anilist, "create_oauth_state", mock.AsyncMock()) as create_state:
                await self.anilist.auth_link_cmd.__wrapped__(None, self.message)
                create_state.assert_not_awaited()
                self.assertEqual(
                    self.message.reply_text.await_args.args[0],
                    "Please /logout first to connect a different account with /auth",
                )

    @async_test
    async def test_auth_cmd_explains_code_step_for_pin_redirect(self):
        self.message.chat.id = 4242
        for redirect, mentions_code in (("https://anilist.co/api/v2/oauth/pin", True), ("https://me.example/anilist", False)):
            self.message.reset_mock()
            with self.subTest(redirect=redirect), \
                    mock.patch.object(self.anilist, "ANILIST_REDIRECT_URL", redirect), \
                    _patch_anilist("TRIGGERS", ["/"]), \
                    _patch_anilist("_is_user_authorized", mock.AsyncMock(return_value=False)), \
                    mock.patch.object(self.anilist, "create_oauth_state", mock.AsyncMock(return_value="st")):
                await self.anilist.auth_link_cmd.__wrapped__(None, self.message)
                self.assertEqual("/code" in self.message.reply_text.await_args.kwargs["text"], mentions_code)
        with mock.patch.object(self.anilist, "ANILIST_REDIRECT_URL", "https://anilist.co/api/v2/oauth/pin"), \
                _patch_anilist("TRIGGERS", ["!"]), \
                _patch_anilist("_is_user_authorized", mock.AsyncMock(return_value=False)), \
                mock.patch.object(self.anilist, "create_oauth_state", mock.AsyncMock(return_value="st")):
            await self.anilist.auth_link_cmd.__wrapped__(None, self.message)
            self.assertIn("!code your-code", self.message.reply_text.await_args.kwargs["text"])

    @async_test
    async def test_code_errors_stay_redacted_with_overlapping_prefixes(self):
        from pyrogram.enums import ChatType

        from anibot.utils import helper

        async def man_code_cmd(client, message):
            raise RuntimeError("boom")

        self.message.text = "/code example-pin"
        self.message.caption = None
        self.message.chat.type = ChatType.PRIVATE
        with _patch_helper("TRIGGERS", ["/", "/c"]), \
                _patch_helper("is_user_ignored", mock.AsyncMock(return_value=False)), \
                _patch_helper("_record_spam_and_check_ban", mock.AsyncMock(return_value=None)), \
                _patch_helper("clog", mock.AsyncMock()) as clog:
            self.assertEqual(helper._extract_raw_cmd(self.message.text), "ode")
            await helper.control_user(man_code_cmd)(None, self.message)
        clog.assert_awaited_once()
        report = clog.await_args
        self.assertIn("/code [redacted]", report.args[1])
        self.assertIn("RuntimeError", report.args[1])
        self.assertNotIn("example-pin", repr(report))
        self.assertIsNone(report.kwargs["msg"])

    @async_test
    async def test_git_token_errors_stay_redacted(self):
        from pyrogram.enums import ChatType

        from anibot.utils import helper

        async def git_cmd(client, message):
            raise RuntimeError("boom")

        self.message.text = "/git token ghp_example"
        self.message.caption = None
        self.message.chat.type = ChatType.PRIVATE
        with _patch_helper("is_user_ignored", mock.AsyncMock(return_value=False)), \
                _patch_helper("_record_spam_and_check_ban", mock.AsyncMock(return_value=None)), \
                _patch_helper("clog", mock.AsyncMock()) as clog:
            await helper.control_user(git_cmd)(None, self.message)
        report = clog.await_args
        self.assertIn("/git [redacted]", report.args[1])
        self.assertNotIn("ghp_example", repr(report))
        self.assertIsNone(report.kwargs["msg"])

    @async_test
    async def test_manual_code_rejects_callback_code_of_another_user(self):
        self.message.text = "/code abc"
        self.message.caption = None
        with _patch_anilist("AUTH_USERS") as auth_users, \
                mock.patch.object(self.anilist, "code_cmd", mock.AsyncMock()) as code_cmd:
            auth_users.find_one = mock.AsyncMock(return_value={"code": "abc", "id": "pending", "owner": 111})
            await self.anilist.man_code_cmd.__wrapped__(None, self.message)
            code_cmd.assert_not_awaited()
            self.assertIn("different Telegram account", self.message.reply_text.await_args.args[0])

            auth_users.find_one = mock.AsyncMock(return_value={"code": "abc", "id": "pending"})
            await self.anilist.man_code_cmd.__wrapped__(None, self.message)
            code_cmd.assert_not_awaited()  # pre-deploy record with no owner

            auth_users.find_one = mock.AsyncMock(return_value={"code": "abc", "id": "pending", "owner": 4242})
            await self.anilist.man_code_cmd.__wrapped__(None, self.message)
            code_cmd.assert_awaited_once_with("abc", self.message)

    def test_cover_urls_not_queued_without_user_session(self):
        url = "https://img.anili.st/media/1"
        self.anilist_common.PIC_LS.clear()
        with mock.patch.object(self.anilist.anibot, "user_client", None):
            self.anilist_common._track_pic_url(url)
        self.assertEqual(self.anilist_common.PIC_LS, [])
        with mock.patch.object(self.anilist.anibot, "user_client", object()):
            self.anilist_common._track_pic_url(url)
            self.anilist_common._track_pic_url(url)
        self.assertEqual(self.anilist_common.PIC_LS, [url])
        self.anilist_common.PIC_LS.clear()


class TestMediaToImage(unittest.TestCase):
    """Pin every branch of convert.media_to_image (download, sticker/video conversion, failures)."""

    def setUp(self):

        from anibot.utils import convert

        self.convert = convert
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _run(self, replied, download_ext=".bin", download_ok=True, convert_ok=True, replace_ok=True):
        tmp = self.tmp.name
        status = mock.MagicMock()
        status.edit_text = mock.AsyncMock()
        status.delete = mock.AsyncMock()
        client = mock.MagicMock()

        async def download(media, file_name):
            if not download_ok:
                return None
            path = file_name + download_ext
            Path(path).write_bytes(b"data")
            return path

        conversions = []

        async def make_output(*args):
            conversions.append(args)
            if convert_ok:
                Path(args[-1]).write_bytes(b"img")
            return ("", "", 0 if convert_ok else 1, 0)

        client.download_media = mock.AsyncMock(side_effect=download)
        replace = os.replace if replace_ok else mock.MagicMock(side_effect=OSError)
        with mock.patch.object(self.convert, "DOWN_PATH", tmp), \
                mock.patch.object(self.convert, "_exec_args", mock.AsyncMock(side_effect=make_output)), \
                mock.patch.object(self.convert, "take_screen_shot", mock.AsyncMock(side_effect=make_output)), \
                mock.patch.object(self.convert.asyncio, "sleep", mock.AsyncMock()), \
                mock.patch.object(self.convert.os, "replace", replace):
            result = _drive(self.convert.media_to_image(client, None, status, replied))
        edits = [c.args[0] for c in status.edit_text.await_args_list]
        leftovers = sorted(name.rsplit(".", 1)[-1] for name in os.listdir(tmp))
        suffix = os.path.splitext(result)[1] if result else None
        lottie_svg = None
        for args in conversions:
            if args[0] == "lottie_convert.py":
                # Animated stickers go Lottie -> SVG -> PNG (ffmpeg rasterizes the SVG).
                self.assertEqual(args[:-2], ("lottie_convert.py", "--frame", "0", "-if", "lottie", "-of", "svg"))
                source, lottie_svg = args[-2], args[-1]
                self.assertTrue(source.startswith(os.path.join(tmp, "")) and source.endswith(download_ext))
                continue
            if args[0] == "ffmpeg":
                self.assertEqual(args[args.index("-i") + 1], lottie_svg)
                target = args[-1]
            else:
                # The other converters read the downloaded file and write the path that gets returned.
                source, target = args[0], args[2]
                self.assertTrue(source.startswith(os.path.join(tmp, "")) and source.endswith(download_ext))
            self.assertEqual(target if convert_ok else None, result)
        return suffix, edits, leftovers, status.delete.await_count

    @staticmethod
    def _replied(**kwargs):
        fields = {"photo": None, "sticker": None, "animation": None, "video": None}
        fields.update(kwargs)
        return SimpleNamespace(**fields)

    @staticmethod
    def _sticker(file_name="s.webp", animated=False, video=False):
        return SimpleNamespace(file_name=file_name, is_animated=animated, is_video=video)

    def test_media_over_10_mb_is_not_downloaded(self):
        big = self._replied(video=SimpleNamespace(file_size=self.convert.MAX_MEDIA_BYTES + 1))
        suffix, edits, leftovers, _ = self._run(big)
        self.assertIsNone(suffix)
        self.assertEqual(edits, [self.convert.TOO_BIG_TEXT])
        self.assertEqual(leftovers, [])
        self.assertFalse(self.convert.media_too_big(SimpleNamespace(file_size=self.convert.MAX_MEDIA_BYTES)))
        self.assertFalse(self.convert.media_too_big(object()))

    def test_branches(self):
        photo = self._replied(photo=object())
        tgs = self._replied(sticker=self._sticker("a.tgs", animated=True))
        webm = self._replied(sticker=self._sticker("v.webm", video=True))
        webp = self._replied(sticker=self._sticker("s.webp"))
        video = self._replied(video=object())
        cases = [
            (self._replied(), {}, (None, ["Media Type Is Invalid !"], [], 1)),
            (photo, {"download_ok": False}, (None, ["Failed to download media."], [], 1)),
            (photo, {"download_ext": ".jpg"}, (".jpg", [], ["jpg"], 0)),
            (tgs, {}, (".png", [], ["png"], 0)),
            (tgs, {"convert_ok": False}, (None, ["Failed to convert animated sticker to image."], [], 1)),
            (webm, {}, (".jpg", ["`Converting Media To Image ...`"], ["jpg"], 0)),
            (video, {"convert_ok": False},
             (None, ["`Converting Media To Image ...`", "Failed to extract image frame from media."], [], 1)),
            (webp, {"download_ext": ".webp"}, (".png", [], ["png"], 0)),
            (webp, {"download_ext": ".webp", "replace_ok": False}, (None, ["```Sticker not found...```"], [], 1)),
        ]
        for replied, kwargs, expected in cases:
            for name in os.listdir(self.tmp.name):
                os.remove(os.path.join(self.tmp.name, name))
            with self.subTest(replied=replied, **kwargs):
                self.assertEqual(self._run(replied, **kwargs), expected)


class TestNewAniListFeatures(unittest.TestCase):
    def setUp(self):
        from anibot.plugins import (
            anilist,
            anilist_common,
            anilist_info,
            anilist_progress_card,
            anilist_score,
        )
        from anibot.utils import data_parser

        self.dp = data_parser
        self.anilist = anilist
        self.anilist_common = anilist_common
        self.anilist_info = anilist_info
        self.anilist_progress_card = anilist_progress_card
        self.anilist_score = anilist_score

    @staticmethod
    def _query(payload):
        return _patch_dp("_query_anilist", mock.AsyncMock(return_value=payload))

    @async_test
    async def test_callbacks_act_as_the_checked_clicker_for_chat_ids(self):
        anilist = self.anilist
        lookup = mock.AsyncMock(return_value=999)
        with _patch_anilist("get_user_from_channel", lookup):
            # In a callback the clicker was already checked, so no second lookup.
            for chat_id in (-1001234567890, -4567, "-4567"):
                self.assertEqual(await anilist._resolve_auth_user(chat_id, 4242), 4242)
            lookup.assert_not_awaited()
            self.assertEqual(await anilist._resolve_auth_user(77, 4242), 77)
            # Commands have no clicker and still resolve the link.
            self.assertEqual(await anilist._resolve_auth_user(-4567), 999)
            lookup.assert_awaited_once_with("-4567")

    @async_test
    async def test_mutation_refresh_uses_current_chat_policy(self):
        cover, caption = "https://example.com/cover.jpg", "Media details"
        adult_meta = [101, False, "", False, "True"]
        safe_meta = [101, False, "", False, "False"]
        filtered_chat, open_chat = -10011, -10022
        cases = [
            ("ANIME", (cover, caption, adult_meta, 99, None), None, filtered_chat, True),
            ("ANIME", (cover, [caption, True], adult_meta), "abc", filtered_chat, True),
            ("MANGA", (cover, [caption, True, "https://example.com"], adult_meta), "abc", filtered_chat, True),
            ("AIRING", ([cover, caption], ["https://example.com", True], adult_meta), "abc", filtered_chat, True),
            ("ANIME", (cover, caption, adult_meta, None, None), None, open_chat, False),
            ("ANIME", (cover, caption, safe_meta, None, None), None, filtered_chat, False),
            ("CHARACTER", (cover, [caption, True], [101, True]), "abc", filtered_chat, False),
            ("ANIME", (cover, caption, adult_meta, None, None), None, None, True),
        ]
        for media_type, result, query, chat_id, restricted in cases:
            with self.subTest(media_type=media_type, query=query, chat_id=chat_id, restricted=restricted):
                cq = SimpleNamespace(
                    message=None if chat_id is None else SimpleNamespace(chat=SimpleNamespace(id=chat_id)),
                    from_user=SimpleNamespace(id=7),
                    edit_message_media=mock.AsyncMock(),
                )
                lookup = mock.AsyncMock(
                    side_effect=lambda key: key if key["_id"] == filtered_chat else None
                )
                _reset_sfw_cache()
                with mock.patch.object(self.anilist_common.SFW_GROUPS, "find_one", lookup):
                    await self.anilist_common._refresh_media_message(
                        cq, media_type, result, query, 1 if query else None, 7
                    )
                if chat_id is None:
                    cq.edit_message_media.assert_not_awaited()
                    continue
                cq.edit_message_media.assert_awaited_once()
                args, kwargs = cq.edit_message_media.await_args
                photo, markup = args[0], kwargs["reply_markup"]
                if restricted:
                    lookup.assert_awaited_once_with({"_id": chat_id})
                    self.assertIn(photo.media, self.anilist.no_pic)
                    self.assertIn("18+", photo.caption)
                    self.assertNotIn(caption, photo.caption)
                    if query:
                        self.assertEqual(
                            [btn.text for row in markup.inline_keyboard for btn in row], ["Next"]
                        )
                    else:
                        self.assertIsNone(markup)
                else:
                    self.assertEqual((photo.media, photo.caption), (cover, caption))

    @async_test
    async def test_anime_details_follow_current_group_filter(self):
        chat_id = -100123
        buttons = self.anilist.get_btns("ANIME", user=123, result=[None, None, [101]])
        media = {
            "description": "Synopsis",
            "characters": {"edges": [{"node": {"name": {"full": "Cast member"}}}]},
            "relations": {"edges": [{"node": {"title": {"romaji": "Related title"}}}]},
        }
        for callback in _all_callback_data(buttons):
            for filtered, rating, allowed in (
                (True, {"isAdult": True}, False),
                (True, {}, False),
                (True, {"isAdult": False}, True),
                (False, {"isAdult": True}, True),
            ):
                with self.subTest(action=callback.split("_")[0], filtered=filtered, rating=rating):
                    cq = SimpleNamespace(
                        data=callback,
                        message=SimpleNamespace(chat=SimpleNamespace(id=chat_id)),
                        answer=mock.AsyncMock(),
                    )
                    policy = mock.AsyncMock(return_value={"_id": chat_id} if filtered else None)
                    _reset_sfw_cache()
                    with self._query({"data": {"Media": media | rating}}) as query, \
                         mock.patch.object(self.anilist_common.SFW_GROUPS, "find_one", policy), \
                         _patch_anilist("_edit_media_safe", mock.AsyncMock()) as edit:
                        await self.anilist_info.additional_info_btn.__wrapped__(None, cq)
                    policy.assert_awaited_once_with({"_id": chat_id})
                    self.assertRegex(query.await_args.args[0], r"\bisAdult\b")
                    if allowed:
                        edit.assert_awaited_once()
                        self.assertEqual(edit.await_args.args[1], "https://img.anili.st/media/101")
                    else:
                        edit.assert_not_awaited()
                        self.assertTrue(cq.answer.await_args.kwargs["show_alert"])

    def test_relations_drop_adult_and_unrated_titles_in_filtered_groups(self):
        media = {"isAdult": False, "relations": {"edges": [
            {"node": {"title": {"romaji": "Safe"}, "type": "ANIME", "isAdult": False}, "relationType": "SEQUEL"},
            {"node": {"title": {"romaji": "Adult"}, "type": "ANIME", "isAdult": True}, "relationType": "SPIN_OFF"},
            {"node": {"title": {"romaji": "Unrated"}, "type": "MANGA"}, "relationType": "SOURCE"},
        ]}}
        with self._query({"data": {"Media": media}}) as query:
            _, filtered, _ = _drive(self.dp.get_additional_info(1, "ANI", "ls", sfw=True))
            _, unfiltered, _ = _drive(self.dp.get_additional_info(1, "ANI", "ls"))
        self.assertRegex(query.await_args.args[0], r"type\s+isAdult\s+}")
        self.assertEqual(filtered, "• Safe (ANIME) `SEQUEL`\n")
        for title in ("Safe", "Adult", "Unrated"):
            self.assertIn(title, unfiltered)

    def test_watch_links_lists_enabled_streaming_sites_once(self):
        links = [
            {"site": "Crunchyroll", "url": "https://cr/x", "type": "STREAMING", "language": "English"},
            {"site": "Crunchyroll", "url": "https://cr/x", "type": "STREAMING"},
            {"site": "Netflix", "url": "https://nf/x?a=1&b=2", "type": "STREAMING", "isDisabled": True},
            {"site": "HIDIVE", "url": "https://hd/x", "type": "STREAMING"},
            {"site": "Twitter", "url": "https://tw/x", "type": "SOCIAL"},
        ]
        payload = {"data": {"Media": {"id": 1, "title": {"romaji": "R", "english": "E & F"}, "externalLinks": links}}}
        with self._query(payload):
            text = _drive(self.dp.get_watch_links("1"))
        self.assertEqual(
            text,
            "<b>Where to watch E &amp; F</b>\n\n"
            '• <a href="https://cr/x">Crunchyroll</a> (English)\n'
            '• <a href="https://hd/x">HIDIVE</a>',
        )
        payload["data"]["Media"]["externalLinks"] = links[4:]
        with self._query(payload):
            self.assertEqual(
                _drive(self.dp.get_watch_links(1)),
                "No official streaming links are listed on AniList for <b>E &amp; F</b>.\n"
                '<a href="https://anilist.co/anime/1">AniList page</a>',
            )
        self.assertEqual(_drive(self.dp.get_watch_links("abc")), "Invalid anime ID.")

    def test_birthdays_hide_adult_media_in_sfw_chats(self):
        chars = [
            {"id": 1, "name": {"full": "A"}, "favourites": 1234, "media": {"nodes": [{"title": {"romaji": "Show"}}]}},
            {"id": 2, "name": {"full": "B"}, "favourites": 5, "media": {"nodes": [{"title": {"romaji": "H"}, "isAdult": True}]}},
            {"id": 3, "name": {"full": "C"}, "media": {"nodes": []}},
        ]
        payload = {"data": {"Page": {"characters": chars}}}
        with self._query(payload), _patch_dp("_bot_username", return_value="bot"):
            full = _drive(self.dp.get_birthday_characters())
            sfw = _drive(self.dp.get_birthday_characters(sfw=True))
        self.assertIn('<a href="https://t.me/bot?start=char_1">A</a> — <i>Show</i> (❤ 1,234)', full)
        self.assertIn(">B</a>", full)
        self.assertNotIn(">B</a>", sfw)
        self.assertIn(">A</a> — <i>Show</i>", sfw)
        self.assertIn(">C</a> (❤ 0)", sfw)

    def test_feature_lookups_report_anilist_failures(self):
        down = {"errors": [{"message": "AniList API is temporarily unreachable."}]}
        missing = {"errors": [{"message": "Not Found.", "status": 404}], "data": {"Media": None}}
        with self._query(down):
            self.assertEqual(
                _drive(self.dp.get_watch_links(1)),
                "Couldn't load streaming links: AniList API is temporarily unreachable.",
            )
            self.assertEqual(
                _drive(self.dp.get_birthday_characters()),
                "Couldn't load today's birthdays: AniList API is temporarily unreachable.",
            )
        with self._query(missing):
            self.assertEqual(_drive(self.dp.get_watch_links(1)), "Anime not found.")

    def test_set_score_uses_raw_scale_and_requires_list_entry(self):
        info = {"id": 9, "type": "ANIME", "title": "T", "total": 12, "progress": 3, "status": None}
        progress = mock.AsyncMock(return_value=dict(info))
        with _patch_dp("get_media_progress", progress), self._query({}) as query:
            result = _drive(self.dp.set_media_score(9, "ANIME", 8.5, 1))
        self.assertTrue(result["not_in_list"])
        query.assert_not_awaited()

        progress.return_value = dict(info, status="CURRENT")
        saved = {"data": {"SaveMediaListEntry": {"score": 8.5}}}
        with _patch_dp("get_media_progress", progress), self._query(saved) as query:
            result = _drive(self.dp.set_media_score(9, "ANIME", 8.5, 1))
        self.assertEqual(query.await_args.args[1], {"id": 9, "scoreRaw": 85})
        self.assertEqual(result["score"], 8.5)
        self.assertEqual(self.anilist_score._format_score_result(result), "Scored **T** `8.5/10`.")
        self.assertIn("Cleared", self.anilist_score._format_score_result(dict(result, score=0)))

    def test_progress_capped_at_aired_episodes_when_total_unknown(self):
        media = {"data": {"Media": {"id": 9, "type": "ANIME", "title": {"romaji": "T"}, "episodes": None,
                                    "nextAiringEpisode": {"episode": 8}, "mediaListEntry": {"progress": 3}}}}
        with self._query(media):
            info = _drive(self.dp.get_media_progress(9, "ANIME", 1))
        self.assertEqual((info["total"], info["aired"]), (None, 7))
        self.assertEqual(self.dp.progress_limit(info), 7)
        self.assertEqual(self.dp.progress_limit(dict(info, progress=9)), 9)  # never below current
        self.assertEqual(self.dp.progress_limit(dict(info, aired=None)), None)
        self.assertEqual(self.dp.progress_limit(dict(info, total=12)), 12)
        self.assertIsNone(self.dp._aired_episodes({"nextAiringEpisode": {"episode": 1}}, "ANIME", None))
        self.assertIn("`3 / ?` (7 aired)", self.anilist_progress_card._format_progress_text(info))

        saved = {"data": {"SaveMediaListEntry": {"progress": 7, "status": "CURRENT"}}}
        with _patch_dp("get_media_progress", mock.AsyncMock(return_value=dict(info))), \
                self._query(saved) as query:
            _drive(self.dp.update_media_progress(9, "ANIME", 50, 1))
        self.assertEqual(query.await_args.args[1], {"id": 9, "progress": 7, "status": "CURRENT"})

        manga = {"data": {"Media": {"id": 2, "type": "MANGA", "title": {"romaji": "M"}, "chapters": None,
                                    "nextAiringEpisode": None, "mediaListEntry": None}}}
        with self._query(manga):
            self.assertIsNone(_drive(self.dp.get_media_progress(2, "MANGA", 1))["aired"])

    def test_progress_panel_rebuilds_from_its_own_text(self):
        view = self.anilist_progress_card._pending_progress_view
        text, limit = view("Frieren\nEpisodes: 3 / ? (7 aired)\nStatus: CURRENT", 5)
        self.assertEqual(limit, 7)
        self.assertEqual(text, "**Frieren**\n**Episodes:** `5 / ?` (7 aired)\n**Status:** `CURRENT`")
        text, limit = view("One Piece\nChapters: 10 / 1100\nStatus: CURRENT", 11)
        self.assertEqual(limit, 1100)
        self.assertIn("`11 / 1100`", text)
        self.assertEqual(view("Some Manga\nChapters: 4 / ?\nStatus: PAUSED", 5)[1], None)
        self.assertIsNone(view("Closed.", 1))

    def test_parse_score(self):
        parse = self.anilist_score._parse_score
        self.assertEqual([parse(v) for v in ("0", "7", "8.5", "10")], [0, 7, 8.5, 10])
        self.assertEqual([parse(v) for v in ("-1", "10.5", "8.25", "x")], [None] * 4)

    def test_score_button_only_for_listed_entries(self):
        from anibot.utils.buttons import get_auth_btns

        listed = [b.callback_data for b in get_auth_btns("ANIME", 5, [101, True, 9, False])]
        unlisted = [b.callback_data for b in get_auth_btns("ANIME", 5, [101, False, "", False])]
        self.assertIn("scoremenu_ANIME_101_5", listed)
        self.assertFalse(any(d.startswith("scoremenu_") for d in unlisted))

    def test_score_keypad_fits_callback_limit(self):
        keypad = self.anilist_score._score_keypad("MANGA", 123456789, CHANNEL_ID)
        data = _all_callback_data(keypad)
        self.assertEqual(len(data), 12)
        self.assertTrue(all(len(d.encode()) <= MAX_CALLBACK_BYTES for d in data))


class TestTraceMoeFrames(unittest.TestCase):
    def test_callback_media_retry_respects_group_filter(self):
        from anibot.plugins import tracemoepy as tm

        chat_id = -100123
        entry = {
            "anilist": {"id": 21, "title": {"romaji": "Adult match"}, "isAdult": True},
            "similarity": 0.9,
            "episode": 5,
            "video": "https://example.com/preview.mp4",
        }
        handler = inspect.unwrap(tm.tracemoe_btn)
        for filtered in (True, False):
            with self.subTest(filtered=filtered):
                cq = SimpleNamespace(
                    data="tracech_0_0_key_42",
                    message=SimpleNamespace(chat=SimpleNamespace(id=chat_id)),
                    edit_message_media=mock.AsyncMock(side_effect=[sys.modules["pyrogram.errors"].WebpageCurlFailed(), None]),
                    answer=mock.AsyncMock(),
                )
                group = {"_id": chat_id} if filtered else None
                _reset_sfw_cache()
                with mock.patch.object(tm, "TRACE_MOE", {"key": [[entry]]}), \
                        mock.patch.object(importlib.import_module("anibot.utils.helper").SFW_GROUPS, "find_one", mock.AsyncMock(return_value=group)), \
                        mock.patch.object(importlib.import_module("anibot.utils.helper").NSFW_UNSPOILED_GROUPS, "find_one", mock.AsyncMock(return_value=None)):
                    _drive(handler(None, cq))

                first, retry = cq.edit_message_media.await_args_list
                self.assertIsInstance(retry.args[0], tm.InputMediaPhoto)
                self.assertEqual(retry.args[0].media, tm.failed_pic)
                if filtered:
                    self.assertIn(first.args[0].media, tm.no_pic)
                    self.assertEqual(
                        retry.args[0].caption,
                        "The results seems to be 18+ and not allowed in this group",
                    )
                else:
                    self.assertEqual(first.args[0].media, entry["video"])
                    self.assertIn("Adult match", retry.args[0].caption)
                self.assertEqual(first.args[0].caption, retry.args[0].caption)
                cq.answer.assert_awaited_once_with()

    def test_callback_parsing_and_frame_caption(self):
        from anibot.plugins import tracemoepy as tm

        self.assertEqual(tm._parse_trace_callback("tracech_2_1_key_42"), ("2", "1", "key", "42"))
        self.assertEqual(tm._parse_trace_callback("tracech_2_key_42"), ("2", "0", "key", "42"))
        self.assertIsNone(tm._parse_trace_callback("tracech_2_key"))
        self.assertIsNone(tm._parse_trace_callback(None))
        self.assertEqual(tm._frame_caption("cap", 0, 1), "cap")
        self.assertTrue(tm._frame_caption("cap", 0, 3).endswith("\n\ncap"))
        self.assertTrue(tm._frame_caption("cap", 50, 60).startswith("**Frame 51**"))

    def test_caption_links_anilist_id_to_bot_card(self):
        from anibot.plugins import tracemoepy as tm

        entry = {"anilist": {"id": 21, "title": {"romaji": "One Piece"}}, "similarity": 0.9, "episode": 5}
        with mock.patch.object(tm, "BOT_NAME", "@bot"):
            caption = tm._extract_entry_details(entry)[0]
        self.assertIn("**Anilist ID:** [21](https://t.me/bot?start=anime_21)", caption)
        with mock.patch.object(tm, "BOT_NAME", ""):
            caption = tm._extract_entry_details(entry)[0]
        self.assertIn("[21](https://anilist.co/anime/21)", caption)
        self.assertIn("**Anilist ID:** `N/A`", tm._extract_entry_details({"filename": "x"})[0])

    def test_search_frames_retries_server_error_once(self):
        from anibot.plugins import tracemoepy as tm

        server_error = tm.ServerError
        tracer = mock.MagicMock()
        tracer.search = mock.AsyncMock(side_effect=[
            server_error(), {"result": [{"a": 1}]},   # frame 1: retry succeeds
            server_error(), server_error(),            # frame 2: skipped
            {"result": []},                            # frame 3: no match
        ])
        with mock.patch.object(tm, "get_session", mock.AsyncMock()), \
                mock.patch.object(tm, "AsyncTrace", return_value=tracer):
            self.assertEqual(_drive(tm._search_frames(["f1", "f2", "f3"])), [[{"a": 1}]])

    def test_frame_timestamps_scale_with_duration(self):
        from anibot.utils.frames import frame_timestamps

        self.assertEqual(frame_timestamps(0.0), [0.0])
        self.assertEqual(frame_timestamps(0.8), [0.4])
        self.assertEqual(frame_timestamps(0.1), [0.05])  # midpoint, not clamped to 0
        self.assertEqual(frame_timestamps(3.0), [0.0, 1.0, 2.0, 2.9])
        self.assertEqual(frame_timestamps(1.0), [0.0, 0.33, 0.67, 0.9])
        self.assertEqual(frame_timestamps(10.0), [0.0, 2.0, 4.0, 6.0, 8.0, 9.9])
        self.assertEqual(len(frame_timestamps(5.0)), 4)
        self.assertEqual(len(frame_timestamps(5.01)), 6)


class TestIsIntText(unittest.TestCase):
    def test_only_what_int_accepts(self):
        from anibot.utils.helper import is_int_text

        for text in ("0", "154587"):
            self.assertTrue(is_int_text(text))
        for text in ("", "-5", "²", "1²", "１２", "--5", "5-", "1.0", " 5"):
            self.assertFalse(is_int_text(text), text)
        self.assertTrue(is_int_text("-5", signed=True))
        for text in ("--5", "-", "-²"):
            self.assertFalse(is_int_text(text, signed=True), text)


class TestInlineThrottle(unittest.TestCase):
    def test_soft_limit_without_ban(self):
        from anibot.utils import helper

        user_id = 987654321
        helper.INLINE_RATE_LIMITS.pop(user_id, None)
        with _patch_helper("monotonic", mock.MagicMock(return_value=1000.0)):
            results = [helper.is_inline_throttled(user_id) for _ in range(helper._INLINE_MAX_QUERIES + 5)]
        self.assertEqual(results.count(False), helper._INLINE_MAX_QUERIES)
        self.assertTrue(all(results[helper._INLINE_MAX_QUERIES:]))
        self.assertNotIn(user_id, helper.USER_RATE_LIMITS)
        with _patch_helper("monotonic", mock.MagicMock(return_value=1000.0 + helper._INLINE_WINDOW_SECONDS + 1)):
            self.assertFalse(helper.is_inline_throttled(user_id))

    def test_owner_never_throttled(self):
        from anibot.utils import helper

        owner = helper.OWNER[0]
        self.assertFalse(any(helper.is_inline_throttled(owner) for _ in range(100)))


class TestResourceUse(unittest.TestCase):
    """Lookups that run often or in loops should hit MongoDB once, not once per item."""

    @staticmethod
    def _cursor(docs):
        coll = mock.MagicMock()
        coll.find.return_value.__aiter__.return_value = docs
        return coll

    @async_test
    async def test_pic_queue_pruned_with_one_query(self):
        from anibot.utils import pic_cache

        queue = ["https://a", "https://b", "https://c"]
        pic_db = self._cursor([{"_id": "https://b"}])
        with mock.patch.object(pic_cache, "PIC_DB", pic_db), mock.patch.object(pic_cache, "PIC_LS", queue):
            await pic_cache.remove_useless_elements()
        self.assertEqual(queue, ["https://a", "https://c"])
        pic_db.find.assert_called_once()
        self.assertEqual(set(pic_db.find.call_args.args[0]["_id"]["$in"]), {"https://a", "https://b", "https://c"})

    @async_test
    async def test_empty_pic_queue_skips_database(self):
        from anibot.utils import pic_cache

        pic_db = self._cursor([])
        with mock.patch.object(pic_cache, "PIC_DB", pic_db), mock.patch.object(pic_cache, "PIC_LS", []):
            await pic_cache.remove_useless_elements()
        pic_db.find.assert_not_called()

    @async_test
    async def test_headline_delivery_retries_stale_topic_and_prunes_dead_chats(self):
        from anibot.plugins import livechartme

        class TopicClosed(Exception):
            pass

        class ChannelPrivate(Exception):
            pass

        topics, grps, clog = mock.AsyncMock(), mock.AsyncMock(), mock.AsyncMock()
        with mock.patch.object(livechartme, "TOPIC_GROUPS", topics), \
                mock.patch.object(livechartme, "clog", clog), \
                mock.patch.object(livechartme.asyncio, "sleep", mock.AsyncMock()), \
                mock.patch.object(livechartme, "_STALE_TOPIC_ERRORS", {"TopicClosed"}), \
                mock.patch.object(livechartme, "_DEAD_CHAT_ERRORS", {"ChannelPrivate"}):
            # A closed topic: forget it and resend to General once.
            send, topic_ids = mock.AsyncMock(side_effect=[TopicClosed(), None]), {-1: 7}
            self.assertFalse(await livechartme._send_with_topic_retry(send, grps, -1, "T", topic_ids))
            self.assertEqual(send.await_args_list, [mock.call(chat_id=-1, thread_id=7), mock.call(chat_id=-1, thread_id=None)])
            topics.delete_one.assert_awaited_with({"_id": -1, "thread_id": 7})
            # A dead chat is pruned and reported; nothing is logged.
            send = mock.AsyncMock(side_effect=ChannelPrivate())
            self.assertTrue(await livechartme._send_with_topic_retry(send, grps, -2, "T", {}))
            self.assertEqual(send.await_count, 1)
            grps.delete_one.assert_awaited_with({"_id": -2})
            clog.assert_not_awaited()
            # Any other error is logged once, without a retry.
            send = mock.AsyncMock(side_effect=RuntimeError("x"))
            self.assertFalse(await livechartme._send_with_topic_retry(send, grps, -3, "T", {}))
            self.assertEqual((send.await_count, clog.await_count), (1, 1))

    @async_test
    async def test_topic_ids_loaded_in_one_query(self):
        from anibot.plugins import livechartme

        topics = self._cursor([{"_id": -1001, "thread_id": 7}, {"_id": -1002}])
        with mock.patch.object(livechartme, "TOPIC_GROUPS", topics):
            topic_ids = await livechartme._load_topic_ids()
        self.assertEqual(topic_ids, {-1001: 7})
        livechartme._release_topic_ids(topic_ids)
        topics.find.assert_called_once()

    @async_test
    async def test_settopic_updates_running_broadcasts(self):
        from anibot.plugins import livechartme

        topics = self._cursor([{"_id": -1001, "thread_id": 7}])
        with mock.patch.object(livechartme, "TOPIC_GROUPS", topics):
            topic_ids = await livechartme._load_topic_ids()
        livechartme.note_topic_change(-1001, 9)
        livechartme.note_topic_change(-1002, 3)
        self.assertEqual(topic_ids, {-1001: 9, -1002: 3})
        livechartme.note_topic_change(-1001, None)
        self.assertEqual(topic_ids, {-1001: None, -1002: 3})
        livechartme._release_topic_ids(topic_ids)
        livechartme.note_topic_change(-1002, None)
        self.assertEqual(topic_ids, {-1001: None, -1002: 3})
        self.assertNotIn(topic_ids, livechartme._ACTIVE_TOPIC_MAPS)

    @async_test
    async def test_stale_topic_retries_without_thread_and_keeps_newer_binding(self):
        from anibot.plugins import livechartme

        class TopicDeleted(Exception):
            pass

        topics = mock.MagicMock()
        topics.delete_one = mock.AsyncMock()
        send = mock.AsyncMock(side_effect=[TopicDeleted("TOPIC_DELETED"), None])
        topic_ids = {-1001: 7}
        with mock.patch.object(livechartme, "TOPIC_GROUPS", topics), \
                mock.patch.object(livechartme.anibot, "send_message", send, create=True), \
                mock.patch.object(livechartme.asyncio, "sleep", mock.AsyncMock()):
            dead = await livechartme._send_text_to_group(mock.MagicMock(), -1001, "hi", None, "AIRING", topic_ids)
        self.assertFalse(dead)
        topics.delete_one.assert_awaited_once_with({"_id": -1001, "thread_id": 7})
        self.assertEqual(topic_ids, {-1001: None})
        self.assertIsNone(send.await_args_list[1].kwargs["message_thread_id"])

    @async_test
    async def test_settopic_during_topic_scan_wins(self):
        from anibot.plugins import livechartme

        class Cursor:
            def __aiter__(self):
                return self._gen()

            @staticmethod
            async def _gen():
                livechartme.note_topic_change(-1001, 9)  # admin re-binds while the scan runs
                yield {"_id": -1001, "thread_id": 7}
                yield {"_id": -1002, "thread_id": 4}

        topics = mock.MagicMock()
        topics.find.return_value = Cursor()
        with mock.patch.object(livechartme, "TOPIC_GROUPS", topics):
            topic_ids = await livechartme._load_topic_ids()
        livechartme._release_topic_ids(topic_ids)
        self.assertEqual(topic_ids, {-1001: 9, -1002: 4})

    def test_stale_topic_keeps_binding_changed_mid_send(self):
        from anibot.plugins import livechartme

        topic_ids = {-1001: 9}  # /settopic moved it to 9 while thread 7 was failing
        self.assertEqual(livechartme._forget_stale_topic(topic_ids, -1001, 7), 9)
        self.assertEqual(topic_ids, {-1001: 9})
        self.assertIsNone(livechartme._forget_stale_topic(topic_ids, -1001, 9))
        self.assertEqual(topic_ids, {-1001: None})

    @async_test
    async def test_group_upgrade_moves_settings_to_the_new_id(self):
        from anibot.plugins import bot_topics as bot

        old_id, new_id = -5429064460, -1005429064460

        def fake_coll(docs):
            stored = {doc["_id"]: dict(doc) for doc in docs}

            async def find_one(query):
                return stored.get(query["_id"])

            async def update_one(query, update, upsert=False):
                if query["_id"] not in stored:
                    stored[query["_id"]] = {"_id": query["_id"], **update["$setOnInsert"]}

            async def delete_one(query):
                stored.pop(query["_id"], None)

            coll = mock.MagicMock(find_one=mock.AsyncMock(side_effect=find_one),
                                  update_one=mock.AsyncMock(side_effect=update_one),
                                  delete_one=mock.AsyncMock(side_effect=delete_one))
            coll.stored = stored
            return coll

        from pymongo.errors import DuplicateKeyError

        claims = set()

        async def claim(doc):
            if doc["_id"] in claims:
                raise DuplicateKeyError("taken")
            claims.add(doc["_id"])

        migrations = mock.MagicMock(insert_one=mock.AsyncMock(side_effect=claim))
        groups = fake_coll([{"_id": old_id, "grp": "Old"}, {"_id": new_id, "grp": "New"}])
        sfw = fake_coll([{"_id": old_id}])
        ui = fake_coll([{"_id": old_id, "bl": "•", "cs": "Caps"}])
        airing = fake_coll([])
        client = mock.MagicMock(send_message=mock.AsyncMock())
        with mock.patch.object(bot, "_GROUP_KEYED_COLLECTIONS", (groups, sfw, ui, airing)), \
                mock.patch.object(bot, "GROUP_MIGRATIONS", migrations), \
                mock.patch.object(bot, "clog", mock.AsyncMock()):
            await bot.group_migrated(client, SimpleNamespace(
                chat=SimpleNamespace(id=old_id), migrate_to_chat_id=new_id, migrate_from_chat_id=None))
            # An admin turns the 18+ filter off in the new group; the second migrate
            # message must not bring it back.
            sfw.stored.clear()
            await bot.group_migrated(client, SimpleNamespace(
                chat=SimpleNamespace(id=new_id), migrate_to_chat_id=None, migrate_from_chat_id=old_id))

        self.assertEqual(groups.stored, {new_id: {"_id": new_id, "grp": "New"}})  # newer entry wins
        self.assertEqual(sfw.stored, {})
        self.assertEqual(ui.stored, {new_id: {"_id": new_id, "bl": "•", "cs": "Caps"}})
        self.assertEqual(airing.stored, {})
        client.send_message.assert_awaited_once()
        self.assertEqual(client.send_message.await_args.args[0], new_id)
        self.assertIn(str(new_id), client.send_message.await_args.args[1])

        # A failed write keeps the old document, clears caches and releases the
        # claim, so the next delivery finishes the move.
        claims.clear()

        async def release(query):
            claims.discard(query["_id"])

        migrations.delete_one = mock.AsyncMock(side_effect=release)
        failing = fake_coll([{"_id": old_id}])
        update_ok = failing.update_one.side_effect
        failing.update_one.side_effect = RuntimeError("write failed")
        with mock.patch.object(bot, "_GROUP_KEYED_COLLECTIONS", (failing,)), \
                mock.patch.object(bot, "GROUP_MIGRATIONS", migrations):
            with mock.patch.object(bot, "invalidate_sfw_cache") as invalidate, \
                    self.assertRaises(RuntimeError):
                await bot.migrate_group_settings(old_id, new_id)
            self.assertEqual(failing.stored, {old_id: {"_id": old_id}})
            self.assertEqual({call.args[0] for call in invalidate.call_args_list}, {old_id, new_id})
            failing.update_one.side_effect = update_ok
            self.assertEqual(await bot.migrate_group_settings(old_id, new_id), 1)
        self.assertEqual(failing.stored, {new_id: {"_id": new_id}})

    @async_test
    async def test_crunchyroll_toggle_lives_under_headlines(self):
        from anibot.plugins import anilist_settings as anilist

        chat_id = -100778

        def fake_coll():
            stored = {}

            async def find_one(doc):
                return stored.get(doc["_id"])

            async def insert_one(doc):
                stored[doc["_id"]] = doc

            async def find_one_and_delete(doc):
                return stored.pop(doc["_id"], None)

            coll = mock.MagicMock(find_one=mock.AsyncMock(side_effect=find_one),
                                  insert_one=mock.AsyncMock(side_effect=insert_one),
                                  find_one_and_delete=mock.AsyncMock(side_effect=find_one_and_delete))
            coll.stored = stored
            return coll

        livechart, mal, crunchy = fake_coll(), fake_coll(), fake_coll()
        feeds = (("lchd", "LiveChart", livechart), ("malhd", "MyAnimeList", mal),
                 ("cr", "Crunchyroll", crunchy))
        edit = mock.AsyncMock()
        cq = SimpleNamespace(data=f"headlines_cr_{chat_id}", answer=mock.AsyncMock())
        with mock.patch.object(anilist, "_HEADLINE_FEEDS", feeds), \
                _patch_anilist("_require_callback_admin", mock.AsyncMock(return_value=True)), \
                _patch_anilist("_show_settings_page", edit):
            await anilist.headlines_btn(None, cq)
            self.assertIn(chat_id, crunchy.stored)
            self.assertEqual(livechart.stored, {})
            rows = edit.await_args.args[3].inline_keyboard
            labels = [row[0].text for row in rows]
            self.assertEqual(labels, ["LiveChart: OFF", "MyAnimeList: OFF", "Crunchyroll: ON", "Back"])
            # The feed that is on is drawn blue.
            self.assertEqual([row[0].style.name for row in rows[:3]], ["DEFAULT", "DEFAULT", "PRIMARY"])
            await anilist.headlines_btn(None, cq)
            self.assertEqual(crunchy.stored, {})
            for action, coll in (("lchd", livechart), ("malhd", mal)):
                await anilist.headlines_btn(None, SimpleNamespace(
                    data=f"headlines_{action}_{chat_id}", answer=mock.AsyncMock()))
                self.assertIn(chat_id, coll.stored)
            self.assertEqual(crunchy.stored, {})

        legacy = SimpleNamespace(data=f"settogl_cr_{chat_id}", answer=mock.AsyncMock())
        toggles = dict(anilist._SETTINGS_TOGGLE_COLLECTIONS, cr=(crunchy, "_id"))
        with _patch_anilist("_SETTINGS_TOGGLE_COLLECTIONS", toggles), \
                _patch_anilist("_require_callback_admin", mock.AsyncMock(return_value=True)), \
                _patch_anilist("_build_settings_keyboard", mock.AsyncMock()), \
                _patch_anilist("_show_settings_page", mock.AsyncMock()):
            await anilist.nsfw_toggle_btn(None, legacy)
        self.assertIn(chat_id, crunchy.stored)

        with _patch_anilist("is_sfw_chat", mock.AsyncMock(return_value=False)), \
                _patch_anilist("spoiler_nsfw_chat", mock.AsyncMock(return_value=True)), \
                _patch_anilist("AIRING_GROUPS", fake_coll()):
            keyboard = await anilist._build_settings_keyboard(chat_id)
        callbacks = [b.callback_data for row in keyboard.inline_keyboard for b in row]
        # Two to a row.
        self.assertEqual(
            [[b.text for b in row] for row in keyboard.inline_keyboard],
            [["Filter NSFW: OFF", "Spoiler NSFW: ON"], ["Airing notifications: OFF", "Headlines"]],
        )
        # With Filter NSFW on, no 18+ media is shown, so Spoiler NSFW is hidden.
        with _patch_anilist("is_sfw_chat", mock.AsyncMock(return_value=True)), \
                _patch_anilist("AIRING_GROUPS", fake_coll()):
            keyboard = await anilist._build_settings_keyboard(chat_id)
        self.assertEqual(
            [[b.text for b in row] for row in keyboard.inline_keyboard],
            [["Filter NSFW: ON", "Airing notifications: OFF"], ["Headlines"]],
        )
        self.assertNotIn(f"cui_call_{chat_id}", callbacks)
        self.assertNotIn(f"settogl_cr_{chat_id}", callbacks)
        self.assertIn(f"headlines_call_{chat_id}", callbacks)

    @async_test
    async def test_sfw_check_is_cached_and_settings_toggle_applies_at_once(self):
        from anibot.plugins import anilist_settings as anilist
        from anibot.utils import helper

        chat_id = -100777
        _reset_sfw_cache()
        stored = {}

        async def find_one(doc):
            return stored.get(doc["_id"])

        async def insert_one(doc):
            stored[doc["_id"]] = doc

        async def find_one_and_delete(doc):
            return stored.pop(doc["_id"], None)

        sfw = mock.MagicMock(find_one=mock.AsyncMock(side_effect=find_one),
                             insert_one=mock.AsyncMock(side_effect=insert_one),
                             find_one_and_delete=mock.AsyncMock(side_effect=find_one_and_delete))
        cq = SimpleNamespace(data=f"settogl_sfw_{chat_id}", answer=mock.AsyncMock())
        toggles = dict(anilist._SETTINGS_TOGGLE_COLLECTIONS, sfw=(sfw, "_id"))
        with _patch_helper("SFW_GROUPS", sfw), \
                _patch_anilist("_SETTINGS_TOGGLE_COLLECTIONS", toggles), \
                _patch_anilist("_require_callback_admin", mock.AsyncMock(return_value=True)), \
                _patch_anilist("_build_settings_keyboard", mock.AsyncMock()), \
                _patch_anilist("_show_settings_page", mock.AsyncMock()):
            self.assertFalse(await helper.is_sfw_chat(chat_id))
            self.assertFalse(await helper.is_sfw_chat(str(chat_id)))
            self.assertEqual(sfw.find_one.await_count, 1)
            await anilist.nsfw_toggle_btn(None, cq)
            lookups = sfw.find_one.await_count
            self.assertTrue(await helper.is_sfw_chat(chat_id))
            await anilist.nsfw_toggle_btn(None, cq)
            self.assertFalse(await helper.is_sfw_chat(chat_id))
            self.assertEqual(sfw.find_one.await_count, lookups + 1)  # only the toggle's own read
        _reset_sfw_cache()

    @async_test
    async def test_spoiler_nsfw_is_on_by_default_and_toggles_off(self):
        from anibot.plugins import anilist_settings as anilist
        from anibot.utils import helper

        chat_id = -100778
        helper.invalidate_spoiler_cache(None)
        stored = {}

        async def find_one(doc):
            return stored.get(doc["_id"])

        async def insert_one(doc):
            stored[doc["_id"]] = doc

        async def find_one_and_delete(doc):
            return stored.pop(doc["_id"], None)

        coll = mock.MagicMock(find_one=mock.AsyncMock(side_effect=find_one),
                              insert_one=mock.AsyncMock(side_effect=insert_one),
                              find_one_and_delete=mock.AsyncMock(side_effect=find_one_and_delete))
        cq = SimpleNamespace(data=f"settogl_spoil_{chat_id}", answer=mock.AsyncMock())
        message = SimpleNamespace(chat=SimpleNamespace(id=chat_id))
        with _patch_helper("NSFW_UNSPOILED_GROUPS", coll), \
                mock.patch.object(anilist, "NSFW_UNSPOILED_GROUPS", coll), \
                _patch_anilist("is_sfw_chat", mock.AsyncMock(return_value=False)), \
                _patch_anilist("_require_callback_admin", mock.AsyncMock(return_value=True)), \
                _patch_anilist("_build_settings_keyboard", mock.AsyncMock()), \
                _patch_anilist("_show_settings_page", mock.AsyncMock()):
            self.assertTrue(await helper.nsfw_spoiler(message, True))
            self.assertFalse(await helper.nsfw_spoiler(message, False))
            await anilist.nsfw_toggle_btn(None, cq)
            self.assertIn(chat_id, stored)
            self.assertFalse(await helper.nsfw_spoiler(message, True))
            await anilist.nsfw_toggle_btn(None, cq)
            self.assertEqual(stored, {})
            self.assertTrue(await helper.nsfw_spoiler(message, True))
            # An old Spoiler NSFW button does nothing while Filter NSFW is on.
            with _patch_anilist("is_sfw_chat", mock.AsyncMock(return_value=True)):
                await anilist.nsfw_toggle_btn(None, cq)
            self.assertEqual(stored, {})
        # Private chats and inline results always spoiler 18+ media.
        self.assertTrue(await helper.nsfw_spoiler(SimpleNamespace(chat=SimpleNamespace(id=42)), True))
        self.assertTrue(await helper.nsfw_spoiler(SimpleNamespace(message=None), True))
        helper.invalidate_spoiler_cache(None)

    def test_translator_reuses_one_session_per_thread(self):
        from anibot.utils import google_trans_new as gt

        session = _FakeSession(_FakeResponse([]))
        translator = gt.google_translator(proxies={"https": "http://proxy"})
        with mock.patch.object(gt.requests, "Session", return_value=session) as factory:
            translator.translate("hello", lang_tgt="es")
            translator.translate("world", lang_tgt="es")
        factory.assert_called_once()
        self.assertEqual(len(session.sent), 2)
        self.assertEqual(session.proxies, {"https": "http://proxy"})

    @async_test
    async def test_bot_and_mini_app_share_one_taxonomy_fetch(self):
        from anibot import webapp
        from anibot.utils import data_parser as dp

        dp.clear_reference_caches()
        tax = {"data": {"GenreCollection": ["Action", "Hentai"], "MediaTagCollection": [
            {"name": "Isekai", "category": "Setting", "isAdult": False},
            {"name": "Nudity", "category": "Sexual", "isAdult": True},
        ]}}
        fetch = mock.AsyncMock(return_value=tax)
        previous = webapp._taxonomy_source["source"]
        webapp._taxonomy_source["source"] = dp.get_taxonomy_response
        try:
            with mock.patch.object(dp._core, "query_anilist_graphql", fetch):
                self.assertEqual(await dp._fetch_tag_catalog(), (["Isekai"], ["Nudity"], {"nudity"}))
                body = await webapp.op_taxonomy({}, 42, mock.AsyncMock(side_effect=AssertionError))
        finally:
            webapp._taxonomy_source["source"] = previous
            dp.clear_reference_caches()
        fetch.assert_awaited_once()
        self.assertEqual(body["genres"], ["Action"])
        self.assertEqual([tag["name"] for tag in body["tags"]], ["Isekai"])

    def test_resetcache_clears_reference_and_guard_caches(self):
        from anibot import webapp
        from anibot.plugins import bot_maintenance
        from anibot.utils import data_parser as dp
        from anibot.utils import helper

        dp._SCHEDULE_CACHE[1] = ("x", 0.0, None)
        dp._TAG_CACHE["sfw"] = ["Action"]
        webapp._taxonomy_cache.update(data={"GenreCollection": []}, expires_at=1e18)
        helper._KNOWN_GROUPS[-1] = True
        helper.remember_sfw_state(-1, True)
        message = SimpleNamespace(reply_text=mock.AsyncMock())
        _drive(bot_maintenance.reset_cache_cmd.__wrapped__(None, message))
        self.assertEqual(dp._SCHEDULE_CACHE, {})
        self.assertEqual(dp._TAG_CACHE["sfw"], [])
        self.assertIsNone(webapp._taxonomy_cache["data"])
        self.assertNotIn(-1, helper._KNOWN_GROUPS)
        self.assertNotIn(-1, helper._SFW_TTL_CACHE)
        message.reply_text.assert_awaited_once()

    @async_test
    async def test_control_user_remembers_registered_groups(self):
        from anibot.utils import helper

        chat_id = -100555
        helper._KNOWN_GROUPS.pop(chat_id, None)
        groups = mock.MagicMock()
        groups.find_one = mock.AsyncMock(return_value={"_id": chat_id})
        message = SimpleNamespace(
            chat=SimpleNamespace(id=chat_id, type=helper.ChatType.SUPERGROUP),
            from_user=SimpleNamespace(id=helper.OWNER[0]),
            text="/ping",
            caption=None,
        )
        handler = mock.AsyncMock()
        handler.__name__ = "pong_"
        wrapped = helper.control_user(handler)
        with _patch_helper("GROUPS", groups), \
                _patch_helper("is_user_ignored", mock.AsyncMock(return_value=False)), \
                _patch_helper("is_cmd_disabled", mock.AsyncMock(return_value=False)):
            await wrapped(None, message)
            await wrapped(None, message)
        groups.find_one.assert_awaited_once()
        self.assertEqual(handler.await_count, 2)
        helper._KNOWN_GROUPS.pop(chat_id, None)


class TestHandlerShortcuts(unittest.TestCase):
    """`on_command` / `on_button` must register exactly what the old decorator stacks did."""

    def setUp(self):
        from anibot.utils import helper

        self.helper = helper
        self.registered = []

        def recorder(kind):
            def register(flt):
                def wrap(func):
                    self.registered.append((kind, flt, func))
                    return func

                return wrap

            return register

        self.patches = [
            mock.patch.object(helper.anibot, kind, recorder(kind), create=True)
            for kind in ("on_message", "on_edited_message", "on_callback_query")
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_on_command_registers_new_and_edited_messages_behind_control_user(self):
        async def sample_cmd(client, message):
            return None

        with _patch_helper("control_user", mock.MagicMock(wraps=self.helper.control_user)) as guard:
            guarded = self.helper.on_command("sample", only=self.helper.OWNER_ONLY)(sample_cmd)
        guard.assert_called_once_with(sample_cmd)
        self.assertEqual([kind for kind, _, _ in self.registered], ["on_message", "on_edited_message"])
        self.assertTrue(all(func is guarded for _, _, func in self.registered))
        self.assertIs(self.registered[0][1], self.registered[1][1])
        self.assertIs(guarded.__wrapped__, sample_cmd)
        self.assertEqual(guarded.__name__, "sample_cmd")

    def test_on_command_can_skip_edited_messages(self):
        async def sample_cmd(client, message):
            return None

        self.helper.on_command("sample", edited=False)(sample_cmd)
        self.assertEqual([kind for kind, _, _ in self.registered], ["on_message"])

    def test_command_filter_adds_bot_mention_variants(self):
        with _patch_helper("BOT_NAME", "@HanabiBot"), \
                mock.patch.object(self.helper.filters, "command", mock.Mock()) as command:
            self.helper.command_filter("flex", "user")
        command.assert_called_once_with(
            ["flex", "flex@HanabiBot", "user", "user@HanabiBot"], prefixes=self.helper.TRIGGERS
        )
        with _patch_helper("BOT_NAME", ""), \
                mock.patch.object(self.helper.filters, "command", mock.Mock()) as command:
            self.helper.command_filter("flex")
        command.assert_called_once_with(["flex"], prefixes=self.helper.TRIGGERS)

    def test_on_button_registers_callback_behind_check_user(self):
        async def sample_btn(client, cq):
            return None

        with _patch_helper("check_user", mock.MagicMock(wraps=self.helper.check_user)) as guard, \
                mock.patch.object(self.helper.filters, "regex", mock.Mock()) as regex:
            guarded = self.helper.on_button(r"^sample_(.*)")(sample_btn)
        guard.assert_called_once_with(sample_btn)
        regex.assert_called_once_with(pattern=r"^sample_(.*)")
        self.assertEqual([(kind, func) for kind, _, func in self.registered], [("on_callback_query", guarded)])
        self.assertIs(guarded.__wrapped__, sample_btn)

    def _guarded_call(self, chat_type, disabled):
        helper = self.helper
        message = SimpleNamespace(
            chat=SimpleNamespace(id=-100777 if chat_type != helper.ChatType.PRIVATE else 777, type=chat_type),
            from_user=SimpleNamespace(id=helper.OWNER[0]),
            text="/anime@HanabiBot Frieren",
            caption=None,
        )
        handler = mock.AsyncMock()
        handler.__name__ = "anime_cmd"
        check = mock.AsyncMock(return_value=disabled)
        helper._KNOWN_GROUPS[message.chat.id] = True
        self.addCleanup(helper._KNOWN_GROUPS.pop, message.chat.id, None)
        with _patch_helper("is_user_ignored", mock.AsyncMock(return_value=False)), \
                _patch_helper("is_cmd_disabled", check):
            _drive(helper.control_user(handler)(None, message))
        return handler, check

    def test_control_user_alone_blocks_commands_disabled_in_groups(self):
        # Handlers no longer repeat the disabled-command check, so this gate is the only one.
        handler, check = self._guarded_call(self.helper.ChatType.SUPERGROUP, disabled=True)
        check.assert_awaited_once_with(-100777, "anime")
        handler.assert_not_awaited()
        handler, _ = self._guarded_call(self.helper.ChatType.SUPERGROUP, disabled=False)
        handler.assert_awaited_once()

    def test_control_user_checks_disconnect_under_connect(self):
        # /disable only accepts "connect"; it must cover the /disconnect alias too.
        self.helper._KNOWN_GROUPS[-100778] = True
        self.addCleanup(self.helper._KNOWN_GROUPS.pop, -100778, None)
        message = SimpleNamespace(
            chat=SimpleNamespace(id=-100778, type=self.helper.ChatType.SUPERGROUP),
            from_user=SimpleNamespace(id=self.helper.OWNER[0]),
            text="/disconnect -100123",
            caption=None,
        )
        handler = mock.AsyncMock()
        handler.__name__ = "connect_"
        check = mock.AsyncMock(return_value=True)
        with _patch_helper("is_user_ignored", mock.AsyncMock(return_value=False)), \
                _patch_helper("is_cmd_disabled", check):
            _drive(self.helper.control_user(handler)(None, message))
        check.assert_awaited_once_with(-100778, "connect")
        handler.assert_not_awaited()

    def test_control_user_checks_the_command_the_filter_matched(self):
        # Pyrogram also accepts `/animeHanabiBot`; the raw text would give "animehanabibot".
        self.helper._KNOWN_GROUPS[-100779] = True
        self.addCleanup(self.helper._KNOWN_GROUPS.pop, -100779, None)
        message = SimpleNamespace(
            chat=SimpleNamespace(id=-100779, type=self.helper.ChatType.SUPERGROUP),
            from_user=SimpleNamespace(id=self.helper.OWNER[0]),
            text="/animeHanabiBot Frieren",
            caption=None,
            command=["anime", "Frieren"],
        )
        handler = mock.AsyncMock()
        handler.__name__ = "anime_cmd"
        check = mock.AsyncMock(return_value=True)
        with _patch_helper("is_user_ignored", mock.AsyncMock(return_value=False)), \
                _patch_helper("is_cmd_disabled", check):
            _drive(self.helper.control_user(handler)(None, message))
        check.assert_awaited_once_with(-100779, "anime")
        handler.assert_not_awaited()
        self.assertEqual(
            self.helper.matched_command(SimpleNamespace(command=["Flex@HanabiBot"])), "flex"
        )

    def test_flex_and_user_branch_on_the_matched_command(self):
        # `/userHanabiBot` passes the "user" disable check, so it must not run the /flex branch.
        from anibot.plugins import anilist_user as anilist

        message = SimpleNamespace(
            text="/userHanabiBot", caption=None, command=["user"], reply_text=mock.AsyncMock()
        )
        with _patch_anilist("reply_temp", mock.AsyncMock()) as usage, \
                _patch_anilist("resolve_users", mock.AsyncMock()) as resolve:
            _drive(anilist.flex_cmd.__wrapped__(None, message))
        usage.assert_awaited_once()
        self.assertIn("/user", usage.await_args.args[1])
        resolve.assert_not_awaited()

    def test_control_user_never_applies_disabled_commands_in_private(self):
        handler, check = self._guarded_call(self.helper.ChatType.PRIVATE, disabled=True)
        check.assert_not_awaited()
        handler.assert_awaited_once()

    def test_plugins_leave_disabled_command_checks_to_control_user(self):
        offenders = [
            path.name
            for path in sorted((PACKAGE_ROOT / "plugins").glob("*.py"))
            if "is_cmd_disabled(" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(offenders, [])


class TestTelegramHelpers(unittest.TestCase):
    """Shared send/edit wrappers and keyboard rows in `anibot.utils.tg`."""

    def setUp(self):
        from anibot.utils import tg

        self.tg = tg

    def test_nav_row_skips_missing_sides_and_keeps_order(self):
        self.assertEqual(self.tg.nav_row(None, None), [])
        row = self.tg.nav_row("p", "n", prev_label="Back")
        self.assertEqual([(b.text, b.callback_data) for b in row], [("Back", "p"), ("Next", "n")])
        self.assertEqual([b.text for b in self.tg.nav_row(None, "n")], ["Next"])

    def test_tab_button_colours_only_the_active_tab(self):
        from pyrogram.enums import ButtonStyle

        active = self.tg.tab_button("Media", True, "stf_media")
        self.assertEqual((active.text, active.callback_data, active.style), ("Media", "stf_media", ButtonStyle.PRIMARY))
        self.assertEqual(self.tg.tab_button("Media", False, "x").style, ButtonStyle.DEFAULT)

    def test_nav_row_adds_edge_jumps_only_when_they_skip_pages(self):
        texts = lambda row: [b.text for b in row]
        row = self.tg.nav_row("p2", "p4", first_cb="p1", last_cb="p9")
        self.assertEqual(texts(row), ["«", "Prev", "Next", "»"])
        self.assertEqual((row[0].callback_data, row[-1].callback_data), ("p1", "p9"))
        # Prev already goes to the first page and Next to the last: no duplicates.
        self.assertEqual(texts(self.tg.nav_row("p1", "p9", first_cb="p1", last_cb="p9")), ["Prev", "Next"])
        self.assertEqual(texts(self.tg.nav_row(None, "p2", first_cb="p1", last_cb="p9")), ["Next", "»"])
        self.assertEqual(texts(self.tg.page_nav_row(5, False, "p4", "p6", "p1", "p5")), ["«", "Prev"])

    def test_search_has_next_carries_last_page(self):
        self.assertIs(self.tg.has_next_value({"hasNextPage": False, "lastPage": 3}), False)
        self.assertEqual(self.tg.has_next_value({"hasNextPage": True, "lastPage": 7}), 7)
        self.assertIs(self.tg.has_next_value({"hasNextPage": True}), True)
        self.assertIsNone(self.tg.search_last_page(True))
        self.assertEqual(self.tg.search_last_page(7), 7)
        self.assertIsNone(self.tg.last_page_cb({"lastPage": "x"}, str))
        from anibot.utils import buttons

        rows = buttons._pagination_buttons("ANIME", "_q", 2, 7, False, 1)
        self.assertEqual([b.callback_data for b in rows[0]][-1], "page_ANIME_q_7_False_1")
        self.assertEqual([b.text for b in rows[0]], ["Prev", "Next", "»"])

    def test_edit_text_safe_ignores_unchanged_message(self):
        cq = SimpleNamespace(edit_message_text=mock.AsyncMock(side_effect=self.tg.MessageNotModified()))
        _drive(self.tg.edit_text_safe(cq, "same", reply_markup=[]))
        cq.edit_message_text.assert_awaited_once_with("same", reply_markup=None)

    def test_reply_chunks_retries_only_the_chunk_that_hit_flood_wait(self):
        from pyrogram.errors import FloodWait

        message = SimpleNamespace(reply_text=mock.AsyncMock(side_effect=[None, FloodWait(value=0), None, None]))
        with mock.patch.object(self.tg.asyncio, "sleep", mock.AsyncMock()) as sleep:
            _drive(self.tg.reply_chunks(message, ["a", "b", "c"], parse_mode="x"))
        sent = [c.args[0] for c in message.reply_text.await_args_list]
        self.assertEqual(sent, ["a", "b", "b", "c"])
        sleep.assert_awaited_once_with(1)

        # A second FloodWait on the same chunk stops the listing.
        message = SimpleNamespace(reply_text=mock.AsyncMock(side_effect=[FloodWait(value=0)] * 2))
        with mock.patch.object(self.tg.asyncio, "sleep", mock.AsyncMock()):
            _drive(self.tg.reply_chunks(message, ["a", "b"]))
        self.assertEqual(message.reply_text.await_count, 2)

    def test_reply_temp_deletes_its_reply(self):
        sent = SimpleNamespace(delete=mock.AsyncMock())
        message = SimpleNamespace(reply_text=mock.AsyncMock(return_value=sent))
        with mock.patch.object(self.tg.asyncio, "sleep", mock.AsyncMock()) as sleep:
            _drive(self.tg.reply_temp(message, "bye", delay=3))
        sleep.assert_awaited_once_with(3)
        sent.delete.assert_awaited_once()

    def test_send_photo_or_fallback_reports_the_placeholder(self):
        client = SimpleNamespace(send_photo=mock.AsyncMock())
        self.assertFalse(_drive(self.tg.send_photo_or_fallback(client, 1, "ok.jpg", caption="c")))
        client.send_photo = mock.AsyncMock(side_effect=[self.tg.WebpageCurlFailed(), None])
        self.assertTrue(_drive(self.tg.send_photo_or_fallback(client, 1, "bad.jpg", caption="c")))
        client.send_photo.assert_awaited_with(1, self.tg.failed_pic, caption="c")
        client.send_photo = mock.AsyncMock(side_effect=[self.tg.MediaEmpty(), None])
        self.assertTrue(_drive(self.tg.send_photo_or_fallback(client, 1, "empty.jpg")))


class TestSauceNaoFormatting(unittest.TestCase):
    PAYLOAD: ClassVar[dict] = {
        "header": {"short_remaining": 4, "long_remaining": 95},
        "results": [
            {
                "header": {"similarity": "88.50", "index_name": "Index #5: Pixiv", "thumbnail": "https://img/1.jpg"},
                "data": {"title": "Frieren", "member_name": "Artist", "ext_urls": ["https://pixiv.net/1"]},
            },
            {
                "header": {"similarity": "40.00", "index_name": "Index #9: Danbooru"},
                "data": {"source": "Unknown"},
            },
        ],
    }

    def test_saucenao_formatting(self):
        from anibot.plugins.saucenao import _format_sauce_result

        caption, thumb, markup = _format_sauce_result(self.PAYLOAD, 0, "abc", 42)
        self.assertIn("88.50%", caption)
        self.assertNotIn("Low confidence", caption)
        self.assertIn("**Author:** `Artist`", caption)
        self.assertIn("`1/2`", caption)
        self.assertIn("4/30s, 95/24h", caption)
        self.assertEqual(thumb, "https://img/1.jpg")
        self.assertEqual(markup.inline_keyboard[-1][0].callback_data, "sauce_1_0_abc_42")

        low_caption, low_thumb, low_markup = _format_sauce_result(self.PAYLOAD, 1, "abc", 42)
        self.assertIn("Low confidence", low_caption)
        self.assertIsNone(low_thumb)
        self.assertEqual([b.text for b in low_markup.inline_keyboard[-1]], ["Prev"])
        self.assertEqual(low_markup.inline_keyboard[-1][0].callback_data, "sauce_0_0_abc_42")

    def test_saucenao_handles_bad_similarity_author_lists_and_urls(self):
        from anibot.plugins.saucenao import _format_sauce_result

        payload = {
            "results": [
                {
                    "header": {"similarity": "n/a"},
                    "data": {
                        "eng_name": "Some Doujin",
                        "creator": ["A", "", "B"],
                        "ext_urls": ["javascript:alert(1)", "https://a/1", "http://b/2", 123, "https://c/3"],
                    },
                }
            ]
        }
        caption, thumb, markup = _format_sauce_result(payload, 0, "k", 1)
        self.assertIn("Low confidence", caption)
        self.assertIn("`0.00%`", caption)
        self.assertIn("`Some Doujin`", caption)
        self.assertIn("`A, B`", caption)
        self.assertIn("Quota: `?/30s, ?/24h`", caption)
        self.assertIsNone(thumb)
        urls = [btn.url for row in markup.inline_keyboard for btn in row]
        # Only the first 4 raw entries are considered; unsafe/non-string URLs are dropped.
        self.assertEqual(urls, ["https://a/1", "http://b/2"])
        self.assertEqual([len(row) for row in markup.inline_keyboard], [2])


# ---------------------------------------------------------------------------
# anibot/utils/data_parser.py (pure helpers)
# ---------------------------------------------------------------------------


    def test_paging_a_photo_card_always_replaces_the_picture(self):
        # Result 1 has no thumbnail; result 0's picture must not stay above its caption.
        from anibot.plugins import saucenao

        for side_effect, expected in ((None, ["failed"]), ([saucenao.URL_MEDIA_ERRORS[2](), None], ["thumb", "failed"])):
            index = 1 if side_effect is None else 0
            cq = SimpleNamespace(
                data=f"sauce_{index}_abc_42",
                message=SimpleNamespace(photo=object()),
                edit_message_media=mock.AsyncMock(side_effect=side_effect),
                edit_message_caption=mock.AsyncMock(),
                answer=mock.AsyncMock(),
            )
            with self.subTest(index=index), \
                    mock.patch.dict(saucenao.SAUCE_CACHE, {"abc": self.PAYLOAD}):
                _drive(saucenao.sauce_cb.__wrapped__(None, cq))
                sent = [call.args[0].media for call in cq.edit_message_media.await_args_list]
                self.assertEqual(
                    ["failed" if url == saucenao.failed_pic else "thumb" for url in sent], expected
                )
                cq.edit_message_caption.assert_not_awaited()

class TestDataParserHelpers(unittest.TestCase):
    def setUp(self):
        from anibot.utils import data_parser

        self.dp = data_parser

    def test_clean_description_converts_html(self):
        raw = "Line one<br>Line two<br/><p>Para</p><ul><li>First</li><li>Second</li></ul><i>tail</i>"
        cleaned, truncated = self.dp._clean_description(raw)
        self.assertFalse(truncated)
        self.assertNotIn("<", cleaned)
        self.assertIn("Line one\nLine two", cleaned)
        self.assertIn("• First", cleaned)
        self.assertIn("• Second", cleaned)
        self.assertNotIn("\n\n\n", cleaned)

    def test_clean_description_empty_inputs(self):
        self.assertEqual(self.dp._clean_description(None), ("", False))
        self.assertEqual(self.dp._clean_description("   "), ("", False))

    def test_clean_description_code_safe_and_spoilers(self):
        cleaned, _ = self.dp._clean_description("Use `code` here ~!hidden twist!~ end", code_safe=True)
        self.assertNotIn("`", cleaned)
        spoiled, _ = self.dp._clean_description("Start ~!line1\nline2!~ end", strip_spoilers=True)
        self.assertEqual(spoiled, "Start [Spoiler] end")

    def test_clean_description_truncates(self):
        raw = " ".join(["word"] * 200)
        cleaned, truncated = self.dp._clean_description(raw, max_length=100)
        self.assertTrue(truncated)
        self.assertTrue(cleaned.endswith("..."))
        self.assertLessEqual(len(cleaned), 103)
        code_safe, code_truncated = self.dp._clean_description(raw, max_length=50, code_safe=True)
        self.assertTrue(code_truncated)
        self.assertTrue(code_safe.endswith("..."))

    def test_truncate_formatted_text_keeps_short_text(self):
        self.assertEqual(self.dp._truncate_formatted_text("short", 50), "short")

    def test_truncate_formatted_text_never_splits_links(self):
        text = "Intro text " + "[Some Link Title](https://example.com/very/long/path) trailing words here"
        out = self.dp._truncate_formatted_text(text, 30)
        self.assertTrue(out.endswith("..."))
        self.assertNotIn("](", out)
        self.assertNotIn("[Some", out)
        self.assertLessEqual(len(out), 30)

    def test_truncate_formatted_text_never_leaks_spoiler(self):
        text = "Visible part ~!this is a long hidden spoiler block!~ after"
        out = self.dp._truncate_formatted_text(text, 30)
        self.assertNotIn("~!", out)
        self.assertNotIn("hidden", out)

    def test_balance_markdown_markers(self):
        self.assertEqual(self.dp._balance_markdown_markers("**bold** ok"), "**bold** ok")
        self.assertEqual(self.dp._balance_markdown_markers("plain text **"), "plain text ")
        self.assertEqual(self.dp._balance_markdown_markers("**unclosed bold text"), "**unclosed bold text**")
        self.assertEqual(self.dp._balance_markdown_markers("__open italic words"), "__open italic words__")
        self.assertEqual(self.dp._balance_markdown_markers("text ~!spoiler start"), "text")

    def test_extract_relations(self):
        labels = self.dp.CARD_LABELS
        edges = [
            "junk",
            {"relationType": "PREQUEL", "node": {"type": "MANGA", "id": 1, "title": {"romaji": "Source"}}},
            {"relationType": "PREQUEL", "node": {"type": "ANIME", "id": 2, "title": {"romaji": "Season 0", "english": "S0"}}},
            {"relationType": "PREQUEL", "node": {"type": "ANIME", "id": 3, "title": {"romaji": "Second"}}},
            {"relationType": "SEQUEL", "node": {"type": "ANIME", "title": {"romaji": "No Id"}}},
        ]
        pre_line, pre_id, seq_line, seq_id = self.dp._extract_relations(edges, dict(labels))
        self.assertEqual(pre_id, 2)
        self.assertIn("`S0`", pre_line)
        self.assertIn(labels["prequel"], pre_line)
        self.assertEqual(seq_id, "None")
        self.assertIn("No Id", seq_line)
        self.assertEqual(self.dp._extract_relations([], dict(labels)), ("", "None", "", "None"))

    def test_pick_title_and_heading(self):
        self.assertEqual(self.dp._pick_title(None), "Unknown")
        self.assertEqual(self.dp._pick_title({"romaji": None, "english": "Eng"}), "Eng")
        self.assertEqual(self.dp._pick_title({"romaji": "Rom", "english": "Eng"}, prefer_english=True), "Eng")
        heading = self.dp._format_media_heading("JP", {"romaji": "Rom", "english": None, "native": None})
        self.assertNotIn("None", heading)
        compact = self.dp._format_media_heading("JP", {"romaji": "Rom", "native": "ネイティブ"}, compact=True)
        self.assertEqual(compact, "[JP]**Rom** (`ネイティブ`)")

    def test_page_nav_row(self):
        from anibot.utils.tg import page_nav_row

        self.assertEqual(page_nav_row(1, False, "p", "n"), [])
        self.assertEqual([b.text for b in page_nav_row(1, True, "p", "n")], ["Next"])
        self.assertEqual([b.text for b in page_nav_row(3, True, "p", "n")], ["Prev", "Next"])

    def test_small_formatters(self):
        self.assertEqual(self.dp._format_fuzzy_date({"year": 1990, "month": 5, "day": None}), "1990-5")
        self.assertEqual(self.dp._format_fuzzy_date({"year": None, "month": None, "day": None}), "Unknown")
        self.assertEqual(self.dp._format_fuzzy_date(None), "Unknown")
        self.assertEqual(self.dp._extract_error_message({"errors": [{"message": "Bad"}]}), "Bad")
        self.assertIsNone(self.dp._extract_error_message({"data": {}}))
        labels = dict(self.dp.CARD_LABELS)
        self.assertEqual(self.dp._format_user_entry({}, False, "", "", labels), (False, "", ""))
        in_list, entry_id, line = self.dp._format_user_entry(
            {"mediaListEntry": {"status": "CURRENT", "score": 8, "id": 5}}, True, ", in Favourites", "• ", labels
        )
        self.assertTrue(in_list)
        self.assertEqual(entry_id, 5)
        self.assertIn("CURRENT, in Favourites and scored 8", line)
        status = self.dp._format_airing_status({"status": "FINISHED", "episodes": 12}, "", labels)
        self.assertIn("FINISHED", status)
        self.assertIn("12 eps", status)


class TestDataParserAsync(unittest.TestCase):
    def setUp(self):
        from anibot.utils import data_parser

        self.dp = data_parser
        env_patch = mock.patch.dict(os.environ, {}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("PREFERRED_LANGUAGE", None)
        os.environ.pop("PREFFERED_LANGUAGE", None)

    @async_test
    async def test_get_all_tags_splits_under_telegram_limit(self):
        # AniList has ~360 SFW tags; joined they run past 4096 characters.
        tags = [f"Tag Name {n:03d}" for n in range(400)]
        with _patch_dp("_fetch_tag_catalog", mock.AsyncMock(return_value=(tags, ["Nudity"], {"nudity"}))):
            messages = await self.dp.get_all_tags("/gettags")
            nsfw = await self.dp.get_all_tags("/gettags nsfw")
        self.assertGreater(len(messages), 1)
        self.assertTrue(messages[0].startswith("**Tags List:**\n\n`"))
        for msg in messages:
            self.assertLessEqual(len(msg), 4096)
            self.assertTrue(msg.endswith("`"))
            self.assertEqual(msg.count("`"), 2)
        listed = ", ".join(m.split("`")[1] for m in messages).split(", ")
        self.assertEqual(listed, tags)
        self.assertEqual(nsfw, ["**Tags List:**\n\n`Nudity`"])
        with _patch_dp("_fetch_tag_catalog", mock.AsyncMock(return_value=([], [], set()))):
            self.assertEqual(await self.dp.get_all_tags(None), ["**Tags List:**\n\nNo tags available."])

    @async_test
    async def test_check_if_adult_null_safe(self):
        for response, expected in (
            ({"data": None, "errors": [{"message": "x"}]}, "False"),
            ({}, "False"),
            ({"data": {"Media": None}}, "False"),
            ({"data": {"Media": {"isAdult": False}}}, "False"),
            ({"data": {"Media": {"isAdult": True}}}, "True"),
        ):
            with _patch_dp("_query_anilist", mock.AsyncMock(return_value=response)):
                self.assertEqual(await self.dp.check_if_adult(101), expected)

    @async_test
    async def test_update_anilist_reports_failed_mutations(self):
        for req, payload, expected in (
            ("lsas", {"id": 1}, "ok"),
            ("lsas", None, "failed"),
            ("lsus", [{"id": 1}], "ok"),
            ("lsus", [], "failed"),
            ("dlt", {"deleted": True}, "ok"),
            ("dlt", {"deleted": False}, "failed"),
            ("dlt", None, "failed"),
        ):
            field = {"lsas": "SaveMediaListEntry", "lsus": "UpdateMediaListEntries"}.get(
                req, "DeleteMediaListEntry"
            )
            response = {"data": {field: payload}}
            with _patch_dp("_query_anilist", mock.AsyncMock(return_value=response)):
                result = await self.dp.update_anilist(5, req, 9, eid=7, status="CURRENT")
            self.assertEqual(result, expected, (req, payload))

    @async_test
    async def test_check_if_adult_fail_closed(self):
        for response, expected in (
            ({"data": None, "errors": [{"message": "x"}]}, "True"),
            ({}, "True"),
            ({"data": {"Media": None}}, "True"),
            ({"data": {"Media": {}}}, "True"),
            ({"data": {"Media": {"isAdult": None}}}, "True"),
            ({"data": {"Media": {"isAdult": False}}}, "False"),
            ({"data": {"Media": {"isAdult": True}}}, "True"),
        ):
            with _patch_dp("_query_anilist", mock.AsyncMock(return_value=response)):
                self.assertEqual(
                    await self.dp.check_if_adult(101, fail_closed=True), expected
                )

    @async_test
    async def test_get_scheduled_empty_and_error(self):
        self.dp._SCHEDULE_CACHE.clear()
        down = {"errors": [{"message": "AniList API is temporarily unreachable."}]}
        with _patch_dp("_query_anilist", mock.AsyncMock(return_value=down)):
            text, day_idx = await self.dp.get_scheduled(2)
        self.assertEqual(day_idx, 2)
        self.assertIn("Wednesday", text)
        self.assertIn("Couldn't load the schedule: AniList API is temporarily unreachable.", text)

        empty = {"data": {"Page": {"pageInfo": {"hasNextPage": False}, "airingSchedules": []}}}
        with _patch_dp("_query_anilist", mock.AsyncMock(return_value=empty)):
            text, _ = await self.dp.get_scheduled(0)
        self.assertIn("No episodes scheduled.", text)

    @async_test
    async def test_get_scheduled_lists_episodes_from_anilist(self):
        self.dp._SCHEDULE_CACHE.clear()
        frozen = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)  # a Tuesday

        class _FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return frozen

        def page(n, items, more):
            return {"data": {"Page": {"pageInfo": {"hasNextPage": more}, "airingSchedules": items}}}

        first = [
            {"airingAt": 1796912700, "episode": 10, "media": {"id": 1, "title": {"romaji": "R", "english": "A & B"}}},
            {"airingAt": 1796914800, "episode": 3, "media": {"id": 2, "isAdult": True, "title": {"romaji": "H"}}},
        ]
        second = [{"airingAt": 1796918400, "media": {"id": 3, "title": {"romaji": "[Oshi no Ko]"}}}, "junk"]
        query = mock.AsyncMock(side_effect=[page(1, first, True), page(2, second, False)])
        with _patch_dp("_query_anilist", query), \
                _patch_dp("datetime", _FrozenDatetime), \
                _patch_dp("_bot_username", return_value="bot"):
            text, day_idx = await self.dp.get_scheduled(3)
            cached, _ = await self.dp.get_scheduled(3)
            schedule_rich, rich_text, _ = await self.dp.get_scheduled_rich(3)
        self.assertEqual(rich_text, text)
        self.assertIn("<h3>📅 Airing on Thursday, 10 Dec</h3>", schedule_rich)
        self.assertIn('<td><a href="https://t.me/bot?start=anime_1">A &amp; B</a></td><td align="center">10</td>', schedule_rich)
        self.assertNotIn("anime_2", schedule_rich)
        self.assertIn("2 episodes · times in UTC", schedule_rich)
        self.assertEqual(day_idx, 3)
        self.assertEqual(query.await_count, 2)  # second call served from cache
        self.assertEqual(cached, text)
        start = query.await_args_list[0].args[1]["start"]
        self.assertEqual(start + 1, int(datetime(2026, 12, 10, tzinfo=UTC).timestamp()))
        self.assertTrue(text.startswith("<b>Airing on Thursday, 10 Dec</b> (UTC)"))
        self.assertIn('<a href="https://t.me/bot?start=anime_1">A &amp; B</a> · Ep 10', text)
        self.assertIn('<a href="https://t.me/bot?start=anime_3">[Oshi no Ko]</a>\n', text)
        self.assertNotIn("anime_2", text)

    def test_get_scheduled_partial_failure_is_flagged_and_not_cached(self):
        self.dp._SCHEDULE_CACHE.clear()
        first = {"data": {"Page": {"pageInfo": {"hasNextPage": True}, "airingSchedules": [
            {"airingAt": 1796912700, "episode": 2, "media": {"id": 7, "title": {"romaji": "Ok"}}},
        ]}}}
        down = {"errors": [{"message": "AniList API is temporarily unreachable."}]}
        query = mock.AsyncMock(side_effect=[first, down, first, down])
        with _patch_dp("_query_anilist", query), \
                _patch_dp("_bot_username", return_value=""):
            text, _ = _drive(self.dp.get_scheduled(4))
            _drive(self.dp.get_scheduled(4))
        self.assertIn('<a href="https://anilist.co/anime/7">Ok</a> · Ep 2', text)
        self.assertIn("may be incomplete", text)
        self.assertEqual(query.await_count, 4)  # nothing cached, so the second call refetched

    def test_get_scheduled_trims_whole_lines(self):
        self.dp._SCHEDULE_CACHE.clear()
        items = [
            {"airingAt": 1796912700, "episode": 1, "media": {"id": n, "title": {"romaji": "T" * 150}}}
            for n in range(1, 60)
        ]
        response = {"data": {"Page": {"pageInfo": {"hasNextPage": False}, "airingSchedules": items}}}
        with _patch_dp("_query_anilist", mock.AsyncMock(return_value=response)):
            text, _ = _drive(self.dp.get_scheduled(1))
        self.assertLessEqual(len(text), 4096)
        self.assertRegex(text, r"</a> · Ep 1\n…and \d+ more\n$")

    @async_test
    async def test_search_filler_skips_entries_without_links(self):
        html_doc = (
            '<div class="Group"><ul>'
            "<li>Naruto (no link)</li>"
            '<li><a href="/shows/naruto-shippuden">Naruto Shippuden</a></li>'
            '<li><a href="/shows/bleach">Bleach</a></li>'
            "</ul></div>"
        )
        with _patch_dp("_fetch_text", mock.AsyncMock(return_value=html_doc)):
            self.assertEqual(await self.dp.search_filler("naruto"), {"Naruto Shippuden": "naruto-shippuden"})
            self.assertEqual(await self.dp.search_filler("   "), {})
        with _patch_dp("_fetch_text", mock.AsyncMock(return_value="")):
            self.assertEqual(await self.dp.search_filler("naruto"), {})

    @async_test
    async def test_get_additional_info_shapes(self):
        char_response = {
            "data": {
                "Media": {
                    "characters": {
                        "pageInfo": {"hasNextPage": True, "lastPage": 3, "total": 60},
                        "edges": [{"node": {"name": {"full": "Frieren"}}, "role": "MAIN"}],
                    }
                }
            }
        }
        with _patch_dp("_query_anilist", mock.AsyncMock(return_value=char_response)):
            result = await self.dp.get_additional_info(101, "ANI", "char", page=2)
        self.assertEqual(len(result), 3)
        self.assertIn("`Frieren` (MAIN)", result[1])
        self.assertEqual(result[2]["lastPage"], 3)

        desc_response = {"data": {"Media": {"description": "Hello<br>World"}}}
        with _patch_dp("_query_anilist", mock.AsyncMock(return_value=desc_response)):
            pic, text, page_info = await self.dp.get_additional_info(101, "ANI", "desc")
        self.assertEqual(pic, "https://img.anili.st/media/101")
        self.assertEqual(text, "Hello\nWorld")
        self.assertIsNone(page_info)

        with _patch_dp("_query_anilist", mock.AsyncMock(return_value={"data": None})):
            _, empty, _ = await self.dp.get_additional_info(101, "ANI", "desc")
            _, relations, _ = await self.dp.get_additional_info(101, "ANI", "ls")
        self.assertIsNone(empty)
        self.assertEqual(relations, "No related series found.")

    @async_test
    async def test_translate_skips_without_language(self):
        self.assertEqual(await self.dp._translate_if_configured("text"), "text")
        self.assertIsNone(await self.dp._translate_if_configured(None))

    @async_test
    async def test_translate_failure_falls_back_to_original(self):
        from anibot.utils.google_trans_new import GoogleNewTransError

        os.environ["PREFERRED_LANGUAGE"] = "es"
        with mock.patch.object(self.dp.asyncio, "to_thread", _inline_to_thread), \
                mock.patch.object(self.dp.translator, "translate", side_effect=GoogleNewTransError("boom")):
            self.assertEqual(await self.dp._translate_if_configured("Original"), "Original")

    @async_test
    async def test_translate_joins_list_results(self):
        os.environ["PREFERRED_LANGUAGE"] = "es"
        with mock.patch.object(self.dp.asyncio, "to_thread", _inline_to_thread), \
                mock.patch.object(self.dp.translator, "translate", return_value=["Hola", "mundo"]):
            translated = await self.dp._translate_if_configured("Hello world")
        self.assertNotIn("[", translated)
        self.assertIn("Hola", translated)
        self.assertIn("mundo", translated)

    @async_test
    async def test_sfw_passes_is_adult_false_to_graphql(self):
        mock_query = mock.AsyncMock(return_value={"data": {"Page": {"media": []}}})
        with _patch_dp("_query_anilist", mock_query):
            await self.dp.get_archive("WINTER", 2024, page=1, sfw=True)
            self.assertIs(mock_query.await_args.args[1].get("isAdult"), False)

            await self.dp.get_browse("trending", sfw=True)
            self.assertIs(mock_query.await_args.args[1].get("isAdult"), False)

            await self.dp.get_top_animes("Action", 1, 99, sfw=True)
            self.assertIs(mock_query.await_args.args[1].get("isAdult"), False)


# ---------------------------------------------------------------------------
# anibot/utils/google_trans_new.py (offline)
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, lines, status_code=200):
        self._lines = lines
        self.status_code = status_code
        self.reason = "OK"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_lines(self, chunk_size=1024):
        return iter(self._lines)

    @staticmethod
    def raise_for_status():
        return None


class _FakeSession:
    def __init__(self, response):
        self.response = response
        self.proxies = {}
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def send(self, request=None, timeout=None):
        self.sent.append((request, timeout))
        return self.response


def _rpc_line(parsed_root) -> bytes:
    outer = [["wrb.fr", "MkEWBc", json.dumps(parsed_root), None]]
    return json.dumps(outer).encode("utf-8")


class TestFavouritesCoverage(unittest.TestCase):
    """Favourite state on character, studio and staff cards, and staff/studio lists."""

    def setUp(self):
        from anibot.utils import data_parser

        self.dp = data_parser

    @async_test
    async def test_favourites_list_names_staff_and_studios(self):
        for req, field, node, heading, name in (
            ("STAFF", "staff", {"name": {"full": "Kana Hanazawa"}}, "Favourite Staff", "Kana Hanazawa"),
            ("STUDIO", "studios", {"name": "ufotable"}, "Favourite Studios", "ufotable"),
            ("CHAR", "characters", {"name": {"full": "Nezuko"}}, "Favourite Characters", "Nezuko"),
            ("ANIME", "anime", {"title": {"romaji": "Mushishi"}}, "Favourite Anime", "Mushishi"),
        ):
            with self.subTest(req=req):
                node = {**node, "siteUrl": "https://anilist.co/x/1"}
                payload = {"data": {"User": {"favourites": {field: {
                    "edges": [{"node": node}], "pageInfo": {"hasNextPage": False},
                }}}}}
                with _patch_dp("_query_anilist", mock.AsyncMock(return_value=payload)) as query:
                    _, text, _ = await self.dp.get_user_favourites(7, 42, req, 1, "no")
                self.assertTrue(text.startswith(heading))
                self.assertIn(f"[{name}](https://anilist.co/x/1)", text)
                self.assertIn(f"{field} (page", query.await_args.args[0])

    @async_test
    async def test_toggle_favourites_uses_the_staff_mutation(self):
        ok = {"data": {"ToggleFavourite": {}}}
        with _patch_dp("_query_anilist", mock.AsyncMock(return_value=ok)) as query:
            self.assertEqual(await self.dp.toggle_favourites(5, "STAFF", 42), "ok")
        self.assertIn("staffId", query.await_args.args[0])

    @async_test
    async def test_staff_card_runs_as_the_user_and_marks_favourites(self):
        staff = {"id": 95, "name": {"full": "Kenjiro Tsuda"}, "isFavourite": True}
        payload = {"data": {"Page": {"staff": [staff], "pageInfo": {}}}}
        with _patch_dp("_query_anilist", mock.AsyncMock(return_value=payload)) as query:
            data = await self.dp.get_staff("Kenjiro Tsuda", page=1, auth=True, user=42)
        self.assertEqual(query.await_args.kwargs, {"auth": True, "user": 42})
        self.assertTrue(data["is_fav"])
        self.assertIn(self.dp.catalog.FAV_LINE, data["caption"])

    @async_test
    async def test_top_falls_back_to_tag_and_character_lists_voice_actors(self):
        page = {"data": {"Page": {"media": [{"id": 1, "title": {"romaji": "A"}}], "pageInfo": {"total": 1}}}}
        empty = {"data": {"Page": {"media": []}}}
        query = mock.AsyncMock(side_effect=[empty, page])
        with _patch_dp("_query_anilist", query), \
                mock.patch.object(self.dp.catalog, "_fetch_tag_catalog", mock.AsyncMock(return_value=(None, None, {"nudity"}))), \
                mock.patch.object(self.dp.catalog, "is_sfw_chat", mock.AsyncMock(return_value=False)):
            (text, is_nsfw), markup = await self.dp.get_top_animes("Nudity", 1, 9)
        self.assertTrue(text.startswith("Top animes for tag `Nudity`:"))
        self.assertTrue(is_nsfw)
        self.assertIsNone(markup)
        self.assertEqual([c.args[1] for c in query.await_args_list], [{"gnr": "nudity", "page": 1}] * 2)
        with _patch_dp("_query_anilist", mock.AsyncMock(return_value=empty)), \
                mock.patch.object(self.dp.catalog, "is_sfw_chat", mock.AsyncMock(return_value=False)):
            self.assertEqual(await self.dp.get_top_animes("None", 1, 9), list(self.dp.catalog._NOT_FOUND))

        actor = lambda name, url=None: {"name": {"full": name}, "siteUrl": url}
        char = {"id": 1, "name": {"full": "N"}, "media": {"edges": [
            {"voiceActors": [actor("X", "https://x"), actor("Y"), None]},
            "junk",
            {"voiceActors": [actor("Y"), {"name": {}}, actor("Z")]},
        ]}}
        with _patch_dp("_resolve_cached_query", mock.AsyncMock(return_value="q")), \
                _patch_dp("_query_anilist", mock.AsyncMock(return_value={"data": {"Page": {"characters": [char]}}})):
            _, (caption, _), _ = await self.dp.get_character("k", 1)
        self.assertIn("\n**Voice Actors:** [X](https://x), Y and Z\n", caption)

    @async_test
    async def test_character_and_studio_cards_show_favourite_line(self):
        fav_line = self.dp.catalog.FAV_LINE
        for is_fav in (True, False):
            char = {"id": 1, "name": {"full": "Nezuko"}, "isFavourite": is_fav}
            studio = {"id": 2, "name": "ufotable", "isFavourite": is_fav}
            with self.subTest(is_fav=is_fav), \
                    _patch_dp("_resolve_cached_query", mock.AsyncMock(return_value="q")):
                with _patch_dp("_query_anilist", mock.AsyncMock(
                        return_value={"data": {"Page": {"characters": [char]}}})):
                    _, (caption, _), _ = await self.dp.get_character("k", 1, auth=True, user=42)
                with _patch_dp("_query_anilist", mock.AsyncMock(
                        return_value={"data": {"Page": {"studios": [studio]}}})):
                    text, _ = await self.dp.get_studios("k", 1, user=42, auth=True)
                self.assertEqual(fav_line in caption, is_fav)
                self.assertEqual(fav_line in text, is_fav)

    @async_test
    async def test_staff_lookup_falls_back_to_public_when_token_fails(self):
        from anibot.plugins import anilist_staff as anilist

        public = {"id": 1, "is_fav": False}
        with (
            _patch_anilist("_resolve_auth_user", mock.AsyncMock(return_value=42)),
            _patch_anilist("_is_user_authorized", mock.AsyncMock(return_value=True)),
            mock.patch.object(anilist, "get_staff", mock.AsyncMock(side_effect=[None, public])) as get,
        ):
            data, authed = await anilist._staff_lookup("x", 1, 42)
        self.assertEqual((data, authed), (public, False))
        self.assertEqual(get.await_args.kwargs, {"page": 1})

    @async_test
    async def test_favourites_pages_past_five(self):
        payload = {"data": {"User": {"favourites": {"staff": {"edges": [], "pageInfo": {}}}}}}
        with _patch_dp("_query_anilist", mock.AsyncMock(return_value=payload)) as query:
            await self.dp.get_user_favourites(7, 42, "STAFF", 7, "no")
        self.assertEqual(query.await_args.args[1]["page"], 7)

    @async_test
    async def test_toggle_favourites_uses_the_studio_mutation(self):
        ok = {"data": {"ToggleFavourite": {}}}
        with _patch_dp("_query_anilist", mock.AsyncMock(return_value=ok)) as query:
            self.assertEqual(await self.dp.toggle_favourites(5, "STUDIO", 42), "ok")
        self.assertIn("studioId", query.await_args.args[0])

    @async_test
    async def test_favourite_toggle_is_not_replayed_when_redraw_hits_floodwait(self):
        from pyrogram.errors import FloodWait

        from anibot.plugins import anilist_list as anilist

        cq = SimpleNamespace(
            data=f"fav_STAFF_5_abcdef_1_{CHANNEL_ID}", answer=mock.AsyncMock(),
            message=SimpleNamespace(chat=SimpleNamespace(id=1)), from_user=SimpleNamespace(id=4242),
        )
        cq.answer.side_effect = FloodWait(value=30)
        view = mock.AsyncMock(side_effect=[FloodWait(value=0), True])
        with (
            _patch_anilist("_ensure_cached_query", mock.AsyncMock(return_value="q")),
            _patch_anilist("_resolve_auth_user", mock.AsyncMock(return_value=4242)),
            mock.patch.object(anilist, "toggle_favourites", mock.AsyncMock(return_value="ok")) as toggle,
            mock.patch.object(anilist, "_show_staff_view", view),
            mock.patch.object(anilist.asyncio, "sleep", mock.AsyncMock()),
        ):
            await inspect.unwrap(anilist.toggle_favourites_btn)(None, cq)
        toggle.assert_awaited_once()
        self.assertEqual(view.await_count, 2)

    def test_staff_and_favourites_buttons_fit_callback_limit(self):
        from anibot.plugins import anilist_staff, anilist_user

        page_info = {"hasNextPage": True, "lastPage": 12}
        markup = anilist_staff._staff_buttons(
            "abcdef", "info", 3, page_info, "https://anilist.co/staff/1", CHANNEL_ID, fav=(9999999, True)
        )
        # Tabs, then Favs/More Info, then the page row at the bottom.
        fav_btn = markup.inline_keyboard[1][0]
        self.assertEqual(fav_btn.text, "Remove from Favs")
        self.assertEqual(fav_btn.callback_data, f"fav_STAFF_9999999_abcdef_3_{CHANNEL_ID}")
        self.assertEqual([b.text for b in markup.inline_keyboard[-1]], ["«", "Prev", "Next", "»"])
        # /staff fetches at most 5 pages, so » stops there; page 5 has no Next.
        self.assertEqual(markup.inline_keyboard[-1][-1].callback_data, f"stf_info_abcdef_5_{CHANNEL_ID}")
        last = anilist_staff._staff_buttons("abcdef", "info", 5, page_info, None, CHANNEL_ID)
        self.assertEqual([b.text for b in last.inline_keyboard[-1]], ["«", "Prev"])
        no_fav = anilist_staff._staff_buttons("abcdef", "info", 1, {"hasNextPage": False}, None, CHANNEL_ID)
        self.assertFalse(any("fav_" in (b.callback_data or "") for r in no_fav.inline_keyboard for b in r))

        rows = anilist_user._fav_category_rows(99999999, "yes", CHANNEL_ID)
        keys = [b.callback_data.split("_")[1] for row in rows for b in row]
        self.assertEqual(keys, ["ANIME", "MANGA", "CHAR", "STAFF", "STUDIO"])
        for row in rows:
            for button in row:
                self.assertLessEqual(len(button.callback_data.encode()), MAX_CALLBACK_BYTES)
        for row in markup.inline_keyboard:
            for button in row:
                if button.callback_data:
                    self.assertLessEqual(len(button.callback_data.encode()), MAX_CALLBACK_BYTES)


class TestGoogleTransNew(unittest.TestCase):
    def setUp(self):
        from anibot.utils import google_trans_new

        self.gt = google_trans_new

    def test_normalize_lang(self):
        self.assertEqual(self.gt._normalize_lang("EN"), "en")
        self.assertEqual(self.gt._normalize_lang(" Spanish "), "es")
        self.assertEqual(self.gt._normalize_lang("zh-CN"), "zh-cn")
        self.assertEqual(self.gt._normalize_lang(None), "auto")
        self.assertEqual(self.gt._normalize_lang(""), "auto")
        self.assertEqual(self.gt._normalize_lang("klingon"), "auto")

    def test_constructor_hygiene(self):
        default = self.gt.google_translator()
        self.assertEqual(default.url_suffix, "com")
        self.assertEqual(default.proxies, {})
        self.assertTrue(default.url.startswith("https://translate.google.com/"))
        bogus = self.gt.google_translator(url_suffix="invalid-tld", proxies="not-a-dict", timeout=9)
        self.assertEqual(bogus.url_suffix, "com")
        self.assertEqual(bogus.proxies, {})
        self.assertEqual(bogus.timeout, 9)
        jp = self.gt.google_translator(url_suffix="co.jp", proxies={"https": "http://proxy"})
        self.assertEqual(jp.url_suffix, "co.jp")
        self.assertEqual(jp.proxies, {"https": "http://proxy"})
        self.assertNotIn("verify", vars(default))

    def test_translate_and_detect_short_circuit_offline(self):
        tr = self.gt.google_translator()
        with mock.patch.object(self.gt.requests, "Session", side_effect=AssertionError("no network")):
            self.assertEqual(tr.translate(None), "")
            self.assertEqual(tr.translate(""), "")
            self.assertTrue(tr.translate("x" * 5000).startswith("Warning"))
            self.assertEqual(tr.detect(None), "")
            self.assertEqual(tr.detect(""), "")
            self.assertIsNone(tr.detect("x" * 5000))

    def test_package_rpc_payload(self):
        from urllib.parse import unquote

        payload = self.gt.google_translator()._package_rpc("  hi  ", "auto", "es")
        self.assertTrue(payload.startswith("f.req="))
        rpc = json.loads(unquote(payload[len("f.req="):-1]))
        inner = json.loads(rpc[0][0][1])
        self.assertEqual(inner[0][:3], ["hi", "auto", "es"])

    def test_translate_validates_target_language(self):
        tr = self.gt.google_translator()
        parsed_root = [["src"], [[[None, "tgt", None, None, None, [["Hola"], ["mundo"]]]]]]
        session = _FakeSession(_FakeResponse([b")]}'", _rpc_line(parsed_root)]))
        with mock.patch.object(self.gt.requests, "Session", return_value=session), \
                mock.patch.object(tr, "_package_rpc", wraps=tr._package_rpc) as spy:
            out = tr.translate("Hello world", lang_tgt="Spanish", lang_src="ENGLISH")
        self.assertEqual(out, "Hola mundo ")
        spy.assert_called_once_with("Hello world", "en", "es")

        session = _FakeSession(_FakeResponse([_rpc_line(parsed_root)]))
        with mock.patch.object(self.gt.requests, "Session", return_value=session):
            with_pron = tr.translate("Hello world", lang_tgt="es", pronounce=True)
        self.assertEqual(with_pron, ["Hola mundo ", "src", "tgt"])

    def test_translate_bad_target_falls_back_to_auto_not_source_reset(self):
        tr = self.gt.google_translator()
        parsed_root = [[None], [[["Bonjour"]]]]
        session = _FakeSession(_FakeResponse([_rpc_line(parsed_root)]))
        with mock.patch.object(self.gt.requests, "Session", return_value=session), \
                mock.patch.object(tr, "_package_rpc", wraps=tr._package_rpc) as spy:
            out = tr.translate("Hi", lang_tgt="klingon", lang_src="fr")
        self.assertEqual(out, "Bonjour")
        spy.assert_called_once_with("Hi", "fr", "auto")

    def test_translate_parse_error_raises_library_error(self):
        tr = self.gt.google_translator()
        session = _FakeSession(_FakeResponse([b'[["wrb.fr","MkEWBc","not json",null]]']))
        with mock.patch.object(self.gt.requests, "Session", return_value=session), \
                self.assertRaises(self.gt.GoogleNewTransError):
            tr.translate("Hi", lang_tgt="es")

    def test_detect_parses_language(self):
        tr = self.gt.google_translator()
        session = _FakeSession(_FakeResponse([_rpc_line([[None, None, "ES"], []])]))
        with mock.patch.object(self.gt.requests, "Session", return_value=session):
            self.assertEqual(tr.detect("Hola"), ["ES", "spanish"])

    def test_error_message_inference(self):
        err_cls = self.gt.GoogleNewTransError
        tts = types.SimpleNamespace(lang_check=False, lang="xx")
        self.assertIn("timeout", err_cls(tts=tts).msg)
        for status, cause in ((403, "Bad token"), (429, "Rate limited"), (503, "Upstream"), (200, "Unsupported")):
            rsp = types.SimpleNamespace(status_code=status, reason="R")
            self.assertIn(cause, err_cls(tts=tts, response=rsp).msg)
        bare = err_cls(tts=object(), response=types.SimpleNamespace(status_code=418, reason="Teapot"))
        self.assertIn("418", bare.msg)
        self.assertEqual(str(err_cls("custom")), "custom")


# ---------------------------------------------------------------------------
# anibot/plugins/bot.py
# ---------------------------------------------------------------------------


def _utcnow():
    return datetime.now(UTC)


class TestBotPlugin(unittest.TestCase):
    def setUp(self):
        from anibot.plugins import bot, bot_connect, bot_groups, bot_maintenance

        self.bot = bot
        self.bot_connect = bot_connect
        self.bot_groups = bot_groups
        self.bot_maintenance = bot_maintenance
        self.client = mock.AsyncMock()
        self.message = mock.MagicMock()

    def test_disable_registry_covers_newer_commands(self):
        for cmd in ("archive", "staff", "progress", "sauce", "studio", "reverse"):
            self.assertIn(cmd, self.bot_groups.CMD)

    @async_test
    async def test_connect_checks_owner_before_each_enrollment(self):
        from pyrogram.enums import ChatMemberStatus, ChatType
        from pyrogram.errors import ChatAdminRequired

        user_id = 4242
        self.message.from_user.id = user_id
        self.message.reply_text = mock.AsyncMock()
        handler = inspect.unwrap(self.bot_connect.connect_)
        for chat_type in (ChatType.PRIVATE, ChatType.SUPERGROUP):
            for status in (ChatMemberStatus.ADMINISTRATOR, None, ChatMemberStatus.OWNER):
                with self.subTest(chat_type=chat_type, status=status):
                    private = chat_type == ChatType.PRIVATE
                    self.message.chat = SimpleNamespace(
                        id=user_id if private else CHANNEL_ID, type=chat_type
                    )
                    self.message.text = f"/connect {CHANNEL_ID}" if private else "/connect"
                    self.client.get_chat_member = mock.AsyncMock(
                        return_value=SimpleNamespace(status=status),
                        side_effect=ChatAdminRequired if status is None else None,
                    )
                    collection = mock.AsyncMock()
                    with (
                        mock.patch.object(self.bot_connect, "OWNER", {user_id}),
                        mock.patch.object(self.bot_connect, "CONNECTED_CHANNELS", collection),
                    ):
                        await handler(self.client, self.message)
                    self.client.get_chat_member.assert_awaited_once_with(CHANNEL_ID, user_id)
                    if status == ChatMemberStatus.OWNER:
                        collection.update_one.assert_awaited_once()
                        query, update = collection.update_one.await_args.args
                        self.assertEqual(query["_id"], str(CHANNEL_ID))
                        self.assertEqual(update["$set"], {
                            "usr": user_id, "ownership_verified": True,
                        })
                    else:
                        self.assertEqual(collection.mock_calls, [])

    @async_test
    async def test_private_connect_lets_a_verified_owner_take_over_the_link(self):
        from pyrogram.enums import ChatMemberStatus, ChatType
        from pyrogram.errors import FloodWait

        user_id = 4242
        self.message.from_user.id = user_id
        self.message.reply_text = mock.AsyncMock()
        self.message.chat = SimpleNamespace(id=user_id, type=ChatType.PRIVATE)
        self.message.text = f"/connect {CHANNEL_ID}"
        handler = inspect.unwrap(self.bot_connect.connect_)
        collection = mock.AsyncMock()
        self.client.get_chat_member = mock.AsyncMock(
            return_value=SimpleNamespace(status=ChatMemberStatus.OWNER)
        )
        with (
            mock.patch.object(self.bot_connect, "CONNECTED_CHANNELS", collection),
        ):
            await handler(self.client, self.message)
            # The whole link is replaced, whoever held it before.
            collection.update_one.assert_awaited_once_with(
                {"_id": str(CHANNEL_ID)},
                {"$set": {"usr": user_id, "ownership_verified": True}},
                upsert=True,
            )
            self.client.get_chat_member.side_effect = FloodWait(value=3)
            with self.assertRaises(FloodWait):
                await handler(self.client, self.message)

    def _connect_msg(self, text, chat_id, chat_type, user_id=4242):
        self.message.from_user.id = user_id
        self.message.reply_text = mock.AsyncMock()
        self.message.chat = SimpleNamespace(id=chat_id, type=chat_type, title="Grp")
        self.message.text = text
        return self.message

    @async_test
    async def test_connect_accepts_several_ids_and_stores_titles(self):
        from pyrogram.enums import ChatMemberStatus, ChatType

        other = -1001111111111
        msg = self._connect_msg(f"/connect {CHANNEL_ID} {other} nope", 4242, ChatType.PRIVATE)
        self.client.get_chat_member = mock.AsyncMock(
            return_value=SimpleNamespace(status=ChatMemberStatus.OWNER)
        )
        self.client.get_chat = mock.AsyncMock(return_value=SimpleNamespace(title="Chan"))
        collection = mock.AsyncMock()
        with mock.patch.object(self.bot_connect, "CONNECTED_CHANNELS", collection):
            await inspect.unwrap(self.bot_connect.connect_)(self.client, msg)
        stored = [c.args[0]["_id"] for c in collection.update_one.await_args_list]
        self.assertEqual(stored, [str(CHANNEL_ID), str(other)])
        self.assertEqual(collection.update_one.await_args.args[1]["$set"]["title"], "Chan")
        reply = msg.reply_text.await_args.args[0]
        self.assertIn("`nope`: not a chat ID.", reply)
        self.assertEqual(reply.count(": connected."), 2)

    @async_test
    async def test_connect_and_disconnect_without_id_in_pm_show_help(self):
        from pyrogram.enums import ChatType

        for cmd in ("/connect", "/disconnect"):
            msg = self._connect_msg(cmd, 4242, ChatType.PRIVATE)
            collection = mock.AsyncMock()
            with mock.patch.object(self.bot_connect, "CONNECTED_CHANNELS", collection):
                await inspect.unwrap(self.bot_connect.connect_)(self.client, msg)
            msg.reply_text.assert_awaited_once_with(self.bot_connect.CONNECT_HELP_TEXT)
            self.assertEqual(collection.mock_calls, [])

    @async_test
    async def test_disconnect_without_id_uses_current_chat(self):
        from pyrogram.enums import ChatType

        msg = self._connect_msg("/disconnect", CHANNEL_ID, ChatType.SUPERGROUP)
        collection = mock.AsyncMock()
        collection.find_one.return_value = {"_id": str(CHANNEL_ID), "usr": 4242}
        self.client.get_chat_member = mock.AsyncMock()
        with (
            mock.patch.object(self.bot_connect, "OWNER", set()),
            mock.patch.object(self.bot_connect, "CONNECTED_CHANNELS", collection),
        ):
            await inspect.unwrap(self.bot_connect.connect_)(self.client, msg)
        # Whoever made the link may remove it without a Telegram ownership check.
        self.client.get_chat_member.assert_not_awaited()
        collection.delete_one.assert_awaited_once_with({"_id": str(CHANNEL_ID), "usr": 4242})

    @async_test
    async def test_disconnect_by_id_refuses_someone_elses_link(self):
        from pyrogram.enums import ChatMemberStatus, ChatType

        msg = self._connect_msg(f"/disconnect {CHANNEL_ID}", 4242, ChatType.PRIVATE)
        collection = mock.AsyncMock()
        collection.find_one.return_value = {"_id": str(CHANNEL_ID), "usr": 999}
        self.client.get_chat_member = mock.AsyncMock(
            return_value=SimpleNamespace(status=ChatMemberStatus.MEMBER)
        )
        with (
            mock.patch.object(self.bot_connect, "OWNER", set()),
            mock.patch.object(self.bot_connect, "CONNECTED_CHANNELS", collection),
        ):
            await inspect.unwrap(self.bot_connect.connect_)(self.client, msg)
        collection.delete_one.assert_not_awaited()
        self.assertIn("someone else", msg.reply_text.await_args.args[0])

    @async_test
    async def test_disconnect_allows_chat_owner_and_bot_owner(self):
        from pyrogram.enums import ChatMemberStatus, ChatType

        for owners, status in (({4242}, ChatMemberStatus.MEMBER), (set(), ChatMemberStatus.OWNER)):
            with self.subTest(bot_owner=bool(owners)):
                msg = self._connect_msg(f"/disconnect {CHANNEL_ID}", 4242, ChatType.PRIVATE)
                collection = mock.AsyncMock()
                collection.find_one.return_value = {"_id": str(CHANNEL_ID), "usr": 999}
                self.client.get_chat_member = mock.AsyncMock(
                    return_value=SimpleNamespace(status=status)
                )
                with (
                    mock.patch.object(self.bot_connect, "OWNER", owners),
                    mock.patch.object(self.bot_connect, "CONNECTED_CHANNELS", collection),
                ):
                    await inspect.unwrap(self.bot_connect.connect_)(self.client, msg)
                collection.delete_one.assert_awaited_once_with({"_id": str(CHANNEL_ID), "usr": 999})

    @async_test
    async def test_connect_handles_at_most_ten_ids(self):
        from pyrogram.enums import ChatMemberStatus, ChatType

        ids = " ".join(f"-100{n:010d}" for n in range(12))
        msg = self._connect_msg(f"/connect {ids}", 4242, ChatType.PRIVATE)
        self.client.get_chat_member = mock.AsyncMock(
            return_value=SimpleNamespace(status=ChatMemberStatus.OWNER)
        )
        collection = mock.AsyncMock()
        with mock.patch.object(self.bot_connect, "CONNECTED_CHANNELS", collection):
            await inspect.unwrap(self.bot_connect.connect_)(self.client, msg)
        self.assertEqual(collection.update_one.await_count, 10)
        self.assertIn("first 10 IDs", msg.reply_text.await_args.args[0])

    @async_test
    async def test_basic_group_uses_current_chat_without_id(self):
        from pyrogram.enums import ChatType

        msg = self._connect_msg("/disconnect", -123456789, ChatType.GROUP)
        collection = mock.AsyncMock()
        collection.find_one.return_value = {"_id": "-123456789", "usr": 4242}
        with (
            mock.patch.object(self.bot_connect, "OWNER", set()),
            mock.patch.object(self.bot_connect, "CONNECTED_CHANNELS", collection),
        ):
            await inspect.unwrap(self.bot_connect.connect_)(self.client, msg)
        collection.delete_one.assert_awaited_once_with({"_id": "-123456789", "usr": 4242})

    @async_test
    async def test_connected_listing_stays_under_message_limit(self):
        from pyrogram.enums import ChatType

        msg = self._connect_msg("/connected", 4242, ChatType.PRIVATE)
        docs = [{"_id": f"-100{n:010d}", "usr": 4242, "title": "&" * 64} for n in range(80)]

        class _Cursor:
            def limit(self, _n):
                return self

            def __aiter__(self):
                async def gen():
                    for doc in docs:
                        yield doc
                return gen()

        collection = mock.MagicMock()
        collection.find.return_value = _Cursor()
        with mock.patch.object(self.bot_connect, "CONNECTED_CHANNELS", collection):
            await inspect.unwrap(self.bot_connect.connected_cmd)(self.client, msg)
        texts = [c.args[0] for c in msg.reply_text.await_args_list]
        self.assertGreater(len(texts), 1)
        self.assertTrue(all(len(t) < 4096 for t in texts))
        joined = "\n".join(texts)
        self.assertTrue(all(doc["_id"] in joined for doc in docs))

    @async_test
    async def test_connect_normalizes_padded_ids_and_chunks_long_replies(self):
        from pyrogram.enums import ChatMemberStatus, ChatType

        junk = " ".join(f"x{n:03d}" for n in range(300))
        msg = self._connect_msg(f"/connect -0{str(CHANNEL_ID)[1:]} {CHANNEL_ID} {junk}", 4242, ChatType.PRIVATE)
        self.client.get_chat_member = mock.AsyncMock(
            return_value=SimpleNamespace(status=ChatMemberStatus.OWNER)
        )
        collection = mock.AsyncMock()
        with mock.patch.object(self.bot_connect, "CONNECTED_CHANNELS", collection):
            await inspect.unwrap(self.bot_connect.connect_)(self.client, msg)
        collection.update_one.assert_awaited_once()
        self.assertEqual(collection.update_one.await_args.args[0], {"_id": str(CHANNEL_ID)})
        texts = [c.args[0] for c in msg.reply_text.await_args_list]
        self.assertGreater(len(texts), 1)
        self.assertTrue(all(len(t) < 4096 for t in texts))

    @async_test
    async def test_connected_lists_only_the_senders_links(self):
        from pyrogram.enums import ChatType

        msg = self._connect_msg("/connected", 4242, ChatType.PRIVATE)
        docs = [{"_id": str(CHANNEL_ID), "usr": 4242, "title": "<b>x</b>"}, {"_id": "-1001", "usr": 4242}]

        class _Cursor:
            def limit(self, _n):
                return self

            def __aiter__(self):
                async def gen():
                    for doc in docs:
                        yield doc
                return gen()

        collection = mock.MagicMock()
        collection.find.return_value = _Cursor()
        with mock.patch.object(self.bot_connect, "CONNECTED_CHANNELS", collection):
            await inspect.unwrap(self.bot_connect.connected_cmd)(self.client, msg)
        collection.find.assert_called_once_with({"usr": 4242})
        text = msg.reply_text.await_args.args[0]
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", text)
        self.assertIn("Unknown chat <code>-1001</code>", text)

    @async_test
    async def test_legacy_and_verified_channel_links_both_authorize(self):
        from anibot.utils import helper

        user_id = 4242
        channel = SimpleNamespace(id=CHANNEL_ID)
        message = SimpleNamespace(from_user=None, sender_chat=channel, chat=channel)
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=user_id),
            data=f"progress_{CHANNEL_ID}",
            answer=mock.AsyncMock(),
        )
        with (
            _patch_helper("CONNECTED_CHANNELS", mock.AsyncMock()) as collection,
            _patch_helper("OWNER", set()),
            _patch_helper("is_user_ignored", mock.AsyncMock(return_value=False)),
            _patch_helper("_record_spam_and_check_ban", mock.AsyncMock()),
            _patch_helper("_run_callback", mock.AsyncMock()) as run_callback,
        ):
            guarded = helper.check_user(mock.AsyncMock())
            for verified in (False, True):
                doc = {"_id": str(CHANNEL_ID), "usr": user_id}
                if verified:
                    doc["ownership_verified"] = True
                collection.find_one.return_value = doc
                run_callback.reset_mock()
                self.assertEqual(await helper.resolve_users(message), (CHANNEL_ID, user_id))
                await guarded(self.client, callback)
                run_callback.assert_awaited_once()
            # A link held by someone else never authorizes this user.
            collection.find_one.return_value = {"_id": str(CHANNEL_ID), "usr": 7, "ownership_verified": True}
            run_callback.reset_mock()
            await guarded(self.client, callback)
            run_callback.assert_not_awaited()
            # A basic group (short negative ID) works like a channel.
            basic_cb = SimpleNamespace(
                from_user=SimpleNamespace(id=user_id), data="progress_-4567", answer=mock.AsyncMock(),
            )
            collection.find_one.return_value = {"_id": "-4567", "usr": user_id, "ownership_verified": True}
            run_callback.reset_mock()
            await guarded(self.client, basic_cb)
            run_callback.assert_awaited_once()
            collection.find_one.assert_awaited_with({"_id": "-4567"})

    @async_test
    async def test_purged_group_starts_clean_if_the_bot_is_re_added(self):
        from anibot.utils import helper

        helper._KNOWN_GROUPS[-100] = True
        helper.remember_sfw_state(-100, True)
        names = ("SFW_GROUPS", "NSFW_UNSPOILED_GROUPS", "DISABLED_CMDS", "AIRING_GROUPS", "HEADLINES_GROUPS",
                 "MAL_HEADLINES_GROUPS", "CRUNCHY_GROUPS", "TOPIC_GROUPS", "GROUPS")
        seen_mid_purge = []

        async def registry_delete(_doc):
            seen_mid_purge.append(helper._SFW_TTL_CACHE.get(-100, (None,))[0])

        with contextlib.ExitStack() as stack:
            for name in names:
                stack.enter_context(mock.patch.object(self.bot_maintenance, name, mock.AsyncMock()))
            self.bot_maintenance.GROUPS.delete_one = mock.AsyncMock(side_effect=registry_delete)
            await self.bot_maintenance._purge_group(-100)
        self.assertEqual(seen_mid_purge, [True])  # old filter still cached until the purge ends
        self.assertNotIn(-100, helper._KNOWN_GROUPS)
        self.assertNotIn(-100, helper._SFW_TTL_CACHE)

    @async_test
    async def test_slow_sfw_read_does_not_overwrite_a_newer_toggle(self):
        from anibot.utils import helper

        helper.invalidate_sfw_cache(-101)

        async def slow_find_one(_doc):
            helper.remember_sfw_state(-101, True)  # an admin turns the filter on mid-read

        sfw = mock.MagicMock(find_one=mock.AsyncMock(side_effect=slow_find_one))
        with _patch_helper("SFW_GROUPS", sfw):
            self.assertFalse(await helper.is_sfw_chat(-101))
            self.assertTrue(await helper.is_sfw_chat(-101))
        helper.invalidate_sfw_cache(-101)

    @async_test
    async def test_db_cleanup_gone_check_retries_once_after_flood_wait(self):
        from pyrogram.errors import FloodWait, PeerIdInvalid

        errors = (PeerIdInvalid,)
        with mock.patch.object(self.bot_maintenance.asyncio, "sleep", mock.AsyncMock()) as sleep:
            self.assertTrue(await self.bot_maintenance._is_gone(mock.AsyncMock(side_effect=PeerIdInvalid()), 1, errors))
            self.assertFalse(await self.bot_maintenance._is_gone(mock.AsyncMock(), 1, errors))
            fetch = mock.AsyncMock(side_effect=[FloodWait(value=3), PeerIdInvalid()])
            self.assertTrue(await self.bot_maintenance._is_gone(fetch, 1, errors))
            fetch = mock.AsyncMock(side_effect=FloodWait(value=3))
            self.assertFalse(await self.bot_maintenance._is_gone(fetch, 1, errors))
        self.assertEqual(fetch.await_count, 2)
        sleep.assert_awaited_with(8)

    @async_test
    async def test_db_cleanup_keeps_auth_records_out_of_reports(self):
        pending_code, link_token = secrets.token_hex(8), secrets.token_hex(8)
        auth_docs = [
            {"_id": "pending", "id": "pending", "code": pending_code,
             "link_token": link_token, "owner": 4242},
            {"_id": "linked", "id": 4242, "token": FAKE_BEARER},
        ]
        for group_title in (None, "Removed group", "G" * 4096):
            with self.subTest(report="none" if group_title is None else len(group_title)):
                groups = [] if group_title is None else [{"_id": -1001, "grp": group_title}]
                status = mock.AsyncMock()
                self.message.reply_text = mock.AsyncMock(return_value=status)
                self.client.get_chat.side_effect = self.bot_maintenance.PeerIdInvalid
                self.client.get_users.side_effect = self.bot_maintenance.PeerIdInvalid

                def collection(docs=()):
                    coll = mock.MagicMock()
                    coll.find.return_value.__aiter__.return_value = docs
                    coll.delete_one = mock.AsyncMock()
                    coll.estimated_document_count = mock.AsyncMock(return_value=0)
                    return coll

                with contextlib.ExitStack() as stack:
                    for name in (
                        "GROUPS", "SFW_GROUPS", "NSFW_UNSPOILED_GROUPS", "DISABLED_CMDS",
                        "AIRING_GROUPS", "HEADLINES_GROUPS", "MAL_HEADLINES_GROUPS",
                        "CRUNCHY_GROUPS", "TOPIC_GROUPS", "AUTH_USERS",
                    ):
                        docs = groups if name == "GROUPS" else auth_docs if name == "AUTH_USERS" else ()
                        stack.enter_context(mock.patch.object(self.bot_maintenance, name, collection(docs)))
                    stack.enter_context(mock.patch.object(self.bot_maintenance.asyncio, "sleep", mock.AsyncMock()))

                    async def read_attachment(document, expected=str(groups[0]) if groups else ""):
                        self.assertEqual(document.read().decode("utf-8"), expected)

                    status.reply_document.side_effect = read_attachment
                    await self.bot_maintenance.db_cleanup.__wrapped__(self.client, self.message)
                    self.assertEqual(self.bot_maintenance.AUTH_USERS.delete_one.await_args_list, [
                        mock.call({"_id": "pending"}), mock.call({"_id": "linked"}),
                    ])

                summary = status.edit_text.await_args.args[0]
                self.assertIn(f"{2 + len(groups)} entries removed", summary)
                for secret in (FAKE_BEARER, pending_code, link_token):
                    self.assertNotIn(secret, summary)
                if group_title == "Removed group":
                    status.reply_text.assert_awaited_once_with(str(groups[0]))
                else:
                    status.reply_text.assert_not_awaited()
                self.assertEqual(status.reply_document.await_count, int(group_title == "G" * 4096))

    @async_test
    async def test_des_char_deeplink_accepts_three_tuple(self):
        info = ("https://img.anili.st/media/101", "• `Frieren` (MAIN)", {"lastPage": 1, "total": 1})
        with mock.patch.object(self.bot, "get_additional_info", mock.AsyncMock(return_value=info)) as fetch:
            handled = await self.bot._handle_start_deeplink(
                self.client, self.message, 555, "des_ANI_101_char"
            )
        self.assertTrue(handled)
        fetch.assert_awaited_once_with("101", "ANI", "char")
        self.client.send_photo.assert_awaited_once_with(555, info[0], has_spoiler=False)
        self.client.send_message.assert_awaited_once_with(555, "• `Frieren` (MAIN)")

    @async_test
    async def test_des_desc_deeplink_strips_spoiler_markers(self):
        info = ("None", "Intro ~!twist!~ end")
        with mock.patch.object(self.bot, "get_additional_info", mock.AsyncMock(return_value=info)) as fetch:
            await self.bot._handle_start_deeplink(self.client, self.message, 7, "des_CHAR_9")
        fetch.assert_awaited_once_with("9", "CHAR", "desc")
        self.client.send_photo.assert_not_awaited()
        self.client.send_message.assert_awaited_once_with(7, "Intro twist end")

    @async_test
    async def test_des_deeplink_without_text_sends_placeholder(self):
        with mock.patch.object(self.bot, "get_additional_info", mock.AsyncMock(return_value=(None, None))):
            await self.bot._handle_start_deeplink(self.client, self.message, 7, "des_ANI_1_desc")
        self.client.send_message.assert_awaited_once_with(7, "No description available!!!")

    @async_test
    async def test_invalid_code_deeplink_is_rejected(self):
        self.message.reply_text = mock.AsyncMock()
        handled = await self.bot._handle_start_deeplink(self.client, self.message, 7, "code_not-an-id")
        self.assertTrue(handled)
        self.message.reply_text.assert_awaited_once()
        self.assertIn("Invalid", self.message.reply_text.await_args.args[0])

    @async_test
    async def test_code_deeplink_rejects_other_telegram_account(self):
        self.message.reply_text = mock.AsyncMock()
        doc = {"code": "abc", "id": "pending", "owner": 111, "created_at": _utcnow()}
        with mock.patch.object(self.bot.AUTH_USERS, "find_one", mock.AsyncMock(return_value=doc)), \
                mock.patch.object(self.bot, "code_cmd", mock.AsyncMock()) as code_cmd:
            handled = await self.bot._handle_start_deeplink(
                self.client, self.message, 222, "code_507f1f77bcf86cd799439011"
            )
        self.assertTrue(handled)
        code_cmd.assert_not_awaited()
        self.assertIn("different Telegram account", self.message.reply_text.await_args.args[0])

    @async_test
    async def test_code_deeplink_accepts_owner(self):
        doc = {"code": "abc", "id": "pending", "owner": 111, "created_at": _utcnow()}
        with mock.patch.object(self.bot.AUTH_USERS, "find_one", mock.AsyncMock(return_value=doc)), \
                mock.patch.object(self.bot, "code_cmd", mock.AsyncMock()) as code_cmd:
            await self.bot._handle_start_deeplink(
                self.client, self.message, 111, "code_507f1f77bcf86cd799439011"
            )
        code_cmd.assert_awaited_once_with("abc", self.message)

    @async_test
    async def test_code_deeplink_rejects_stale_pending_record(self):
        self.message.reply_text = mock.AsyncMock()
        doc = {"code": "abc", "id": "pending", "owner": 111,
               "created_at": (_utcnow() - timedelta(minutes=11)).replace(tzinfo=None)}
        with mock.patch.object(self.bot.AUTH_USERS, "find_one", mock.AsyncMock(return_value=doc)), \
                mock.patch.object(self.bot, "code_cmd", mock.AsyncMock()) as code_cmd:
            await self.bot._handle_start_deeplink(
                self.client, self.message, 111, "code_507f1f77bcf86cd799439011"
            )
        code_cmd.assert_not_awaited()
        self.assertIn("expired", self.message.reply_text.await_args.args[0])

    @async_test
    async def test_code_deeplink_rejects_legacy_doc_without_owner(self):
        self.message.reply_text = mock.AsyncMock()
        doc = {"code": "abc", "id": "pending", "created_at": _utcnow()}
        with mock.patch.object(self.bot.AUTH_USERS, "find_one", mock.AsyncMock(return_value=doc)), \
                mock.patch.object(self.bot, "code_cmd", mock.AsyncMock()) as code_cmd:
            await self.bot._handle_start_deeplink(
                self.client, self.message, 111, "code_507f1f77bcf86cd799439011"
            )
        code_cmd.assert_not_awaited()

    @async_test
    async def test_unknown_deeplink_not_handled(self):
        self.assertFalse(
            await self.bot._handle_start_deeplink(self.client, self.message, 7, "something_else")
        )


# ---------------------------------------------------------------------------
# Static / AST hygiene across every anibot module
# ---------------------------------------------------------------------------


def _module_name(py_file: Path) -> str:
    parts = list(py_file.relative_to(PROJECT_ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _top_level_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                names.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
    return names


class TestSourceHygiene(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sources = {}
        for py_file, src in _iter_package_sources():
            cls.sources[py_file] = (src, ast.parse(src, filename=str(py_file)))

    def test_every_module_compiles_without_warnings(self):
        test_files = sorted((PROJECT_ROOT / "tests").glob("*.py"))
        for py_file in list(self.sources) + test_files:
            with self.subTest(file=py_file.name), warnings.catch_warnings():
                warnings.simplefilter("error")
                compile(py_file.read_text(encoding="utf-8"), str(py_file), "exec")

    def test_no_bare_except(self):
        offenders = [
            f"{py_file.name}:{node.lineno}"
            for py_file, (_, tree) in self.sources.items()
            for node in ast.walk(tree)
            if isinstance(node, ast.ExceptHandler) and node.type is None
        ]
        self.assertEqual(offenders, [])

    def test_relative_imports_resolve(self):
        exports = {_module_name(p): _top_level_names(tree) for p, (_, tree) in self.sources.items()}
        problems = []
        for py_file, (_, tree) in self.sources.items():
            base = _module_name(py_file).split(".")
            if py_file.name != "__init__.py":
                base = base[:-1]
            for node in ast.walk(tree):
                if not isinstance(node, ast.ImportFrom) or node.level == 0:
                    continue
                target_parts = base[: len(base) - (node.level - 1)]
                if node.module:
                    target_parts = target_parts + node.module.split(".")
                target = ".".join(target_parts)
                if target not in exports:
                    # `from ..utils import rich` imports a module from a namespace package.
                    if not all(f"{target}.{alias.name}" in exports for alias in node.names):
                        problems.append(f"{py_file.name}:{node.lineno} missing module {target}")
                    continue
                for alias in node.names:
                    if alias.name not in exports[target] and f"{target}.{alias.name}" not in exports:
                        problems.append(f"{py_file.name}:{node.lineno} {target} lacks {alias.name}")
        self.assertEqual(problems, [])

    @staticmethod
    def _loaded_names(tree) -> set[str]:
        """Every name a module reads, plus the strings listed in its __all__."""
        loads = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        loads |= {n.value.id for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)}
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
            ):
                loads |= {
                    c.value for c in ast.walk(node.value)
                    if isinstance(c, ast.Constant) and isinstance(c.value, str)
                }
        return loads

    @staticmethod
    def _imported_names(node) -> list[str]:
        if isinstance(node, ast.Import):
            return [a.asname or a.name.split(".")[0] for a in node.names]
        if isinstance(node, ast.ImportFrom) and node.module != "__future__":
            return [a.asname or a.name for a in node.names if a.name != "*"]
        return []

    def test_no_unused_imports(self):
        problems = []
        for py_file, (_, tree) in self.sources.items():
            loads = self._loaded_names(tree)
            for node in ast.walk(tree):
                problems.extend(
                    f"{py_file.name}:{node.lineno} {n}" for n in self._imported_names(node) if n not in loads
                )
        self.assertEqual(problems, [])

    def _callback_patterns(self) -> list[tuple[str, int, str]]:
        patterns = []
        for py_file, (_, tree) in self.sources.items():
            for node in ast.walk(tree):
                # Both `filters.regex(...)` and the `@on_button(...)` shorthand.
                is_regex = isinstance(node, ast.Call) and (
                    (isinstance(node.func, ast.Attribute) and node.func.attr == "regex")
                    or (isinstance(node.func, ast.Name) and node.func.id == "on_button")
                )
                if not is_regex:
                    continue
                values = [kw.value for kw in node.keywords if kw.arg == "pattern"] + list(node.args[:1])
                for value in values:
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        patterns.append((py_file.name, node.lineno, value.value))
        return patterns

    def test_each_callback_routes_to_exactly_one_handler(self):
        """Pyrogram's filters.regex uses re.search: unanchored prefixes can steal callbacks."""
        samples = [
            "page_ANIME_abc123_2_True_123", "pgstudio_2_abc123_True_123",
            "stuani_1_55_1_abc123_True_123", "btn_101_True_123", "topanimu_Action_2_123",
            "settogl_sfw_-100123", "settogl_call_-100123", "headlines_lchd_-100123",
            "headlines_call_-100123", "settogl_spoil_-100123", "myacc_5_123", "myfavs_5_yes_123",
            "myfavqry_CHAR_5_1_yes_123", "getusrbc_123", "fav_CHARACTER_7_abc123_1_123",
            "lsadd_ANIME_101_123", "lsupdt_ANIME_101_9_123", "lsas_0_ANIME_101_123",
            "lsus_0_ANIME_101_9_123", "dlt_0_ANIME_101_9_abc123_1_123", "browse_popular_123",
            "desc_101_ANI_True_123", "ls_101_ANI_True_123", "char_101_ANI_True_1_123",
            "desc_7_CHAR_abc123_1_True_123", "lsc_7_abc123_1_True_123",
            "lsca_7_1_abc123_1_True_123", "lscm_7_0_abc123_1_True_123",
            "arch_WINTER_2024_1_123", "stf_info_abc123_1_123", "stf_media_abc123_1_123",
            "stf_char_abc123_1_123", "progmenu_ANIME_101_123", "prog_ANIME_101_5_123",
            "help_Anilist_123", "hlplist_123", "fill_abc123_0_123", "quoteref_123",
            "sauce_1_abc123_123", "tracech_1_abc123_123",
            "sched_2_123", "authok_abc123def456_123", "authno_abc123def456_123",
            "scoremenu_ANIME_101_123", "scoreset_MANGA_101_7_123", "progclose_123",
        ]
        patterns = self._callback_patterns()
        self.assertGreater(len(patterns), 20)
        for data in samples:
            matches = [f"{f}:{ln} {p}" for f, ln, p in patterns if re.search(p, data)]
            with self.subTest(callback=data):
                self.assertEqual(len(matches), 1, f"{data!r} matched {matches}")

    def test_callback_patterns_are_anchored(self):
        # Unanchored patterns can steal callbacks whose payload embeds user text
        # (e.g. an /anilist query containing "sauce_").
        for filename, lineno, pattern in self._callback_patterns():
            with self.subTest(handler=f"{filename}:{lineno}"):
                self.assertTrue(pattern.startswith("^"), pattern)

    def test_handlers_do_not_shadow_imported_names(self):
        # A handler named like an imported helper rebinds the module global, so later
        # calls to the helper silently hit the decorated handler instead.
        for path in sorted((PACKAGE_ROOT / "plugins").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            imported = {
                alias.asname or alias.name
                for node in tree.body
                if isinstance(node, ast.ImportFrom)
                for alias in node.names
            }
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    with self.subTest(handler=f"{path.name}:{node.name}"):
                        self.assertNotIn(node.name, imported)



class TestLivechartEpisodeMessages(unittest.TestCase):
    def test_groups_batches_into_ranges(self):
        from anibot.plugins.livechartme import _episode_messages

        raw = [
            (["Show A", "12"], "u12"), (["Show A", "11"], "u11"), (["Show A", "10"], "u10"),
            (["Show B", "3"], "b3"), (["Movie C"], "c"), (["Show D", "SP"], "d2"), (["Show D", "OVA"], "d1"),
        ]
        self.assertEqual(_episode_messages(raw), [
            ("Movie C just aired", "c"),
            ("\nEpisode 10 - 12 of Show A just aired", "u12"),
            ("\nEpisode 3 of Show B just aired", "b3"),
            ("\nEpisode OVA - SP of Show D just aired", "d2"),
        ])


def _signed_init_data(signing_key, user, auth_date, **extra):
    import hashlib
    import hmac
    from urllib.parse import urlencode

    fields = {"auth_date": str(auth_date), "user": json.dumps(user), **extra}
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", signing_key.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class TestWebApp(unittest.TestCase):
    SIGNING_KEY = "123:" + "fake-signing-key"  # stands in for the bot token in these tests

    def setUp(self):
        from anibot import webapp

        self.wa = webapp
        self.wa._calls.clear()
        self.wa._last_sweep["at"] = float("-inf")
        self.wa.clear_taxonomy_cache()
        self.now = 1_800_000_000
        self.init = _signed_init_data(self.SIGNING_KEY, {"id": 42, "first_name": "A"}, self.now, query_id="q")

    class FakePrefs:
        def __init__(self, data=None):
            self.data = dict(data or {})

        async def get(self, user_id):
            return dict(self.data.get(user_id, {}))

        async def set(self, user_id, prefs):
            self.data[user_id] = dict(prefs)

    def call(self, op, body, query, linked=False, init=None, prefs=None):
        async def is_linked(_uid):
            return linked

        with mock.patch.object(self.wa.time, "time", return_value=self.now + 5):
            return _drive(self.wa.handle_api_call(op, init or self.init, body, self.SIGNING_KEY, query, is_linked, prefs))

    def test_init_data_verification(self):
        verify = self.wa.verify_init_data
        self.assertEqual(verify(self.init, self.SIGNING_KEY, now=self.now + 60)["id"], 42)
        self.assertIsNone(verify(self.init, "other:token", now=self.now))
        self.assertIsNone(verify(self.init.replace("q", "x"), self.SIGNING_KEY, now=self.now))
        self.assertIsNone(verify(self.init, self.SIGNING_KEY, now=self.now + 2 * 86400))
        self.assertIsNone(verify("", self.SIGNING_KEY))
        self.assertIsNone(verify("auth_date=1", self.SIGNING_KEY))
        future = _signed_init_data(self.SIGNING_KEY, {"id": 42}, self.now + 3600)
        self.assertIsNone(verify(future, self.SIGNING_KEY, now=self.now))
        self.assertEqual(verify(future, self.SIGNING_KEY, now=self.now + 3500)["id"], 42)

    def test_banned_user_is_refused_before_any_query(self):
        query = mock.AsyncMock()
        banned = mock.AsyncMock(return_value=True)
        with mock.patch.object(self.wa.time, "time", return_value=self.now + 5):
            result = _drive(self.wa.handle_api_call(
                "search", self.init, {}, self.SIGNING_KEY, query, mock.AsyncMock(), None, banned
            ))
        self.assertEqual(result, (403, {"error": "Forbidden"}))
        banned.assert_awaited_once_with(42)
        query.assert_not_awaited()

    def test_required_ids_and_non_finite_numbers_are_rejected(self):
        query = mock.AsyncMock()
        self.assertEqual(self.call("media", {}, query), (400, {"error": "Invalid id"}))
        self.assertEqual(self.call("character", {}, query), (400, {"error": "Invalid id"}))
        self.assertEqual(
            self.call("save", {"status": "CURRENT"}, query, linked=True),
            (400, {"error": "Invalid mediaId"}),
        )
        self.assertEqual(self.call("media", {"id": float("inf")}, query), (400, {"error": "Invalid id"}))
        query.assert_not_awaited()

    def test_anilist_outage_is_a_json_502(self):
        import aiohttp

        query = mock.AsyncMock(side_effect=aiohttp.ClientError())
        self.assertEqual(
            self.call("media", {"id": 1}, query),
            (502, {"error": "AniList is temporarily unreachable."}),
        )

    def test_media_does_not_fall_back_on_other_errors(self):
        query = mock.AsyncMock(return_value={"errors": [{"message": "Internal Server Error"}], "data": None})
        self.assertEqual(self.call("media", {"id": 1}, query)[0], 502)
        query.assert_awaited_once()

    def test_rejects_unsigned_unknown_and_malformed_calls(self):
        query = mock.AsyncMock()
        self.assertEqual(self.call("search", {}, query, init="hash=abc")[0], 401)
        self.assertEqual(self.call("graphql", {}, query)[0], 404)
        self.assertEqual(self.call("search", [], query)[0], 400)
        self.assertEqual(self.call("search", {"type": "NOVEL"}, query), (400, {"error": "Invalid type"}))
        self.assertEqual(self.call("search", {"genres": ["x"] * 26}, query)[0], 400)
        query.assert_not_awaited()

    def test_search_builds_multi_genre_tag_query(self):
        page = {"data": {"Page": {"pageInfo": {"hasNextPage": True}, "media": [{"id": 1}]}}}
        query = mock.AsyncMock(return_value=page)
        status, body = self.call("search", {
            "genres": ["Action", "Romance"], "excludeTags": ["Harem"], "format": "TV",
            "yearFrom": 2015, "yearTo": 2020, "minScore": 75,
        }, query)
        self.assertEqual((status, body), (200, {"items": [{"id": 1}], "hasNextPage": True}))
        variables = query.await_args.args[1]
        self.assertEqual(variables["genres"], ["Action", "Romance"])
        self.assertEqual(variables["excludeTags"], ["Harem"])
        self.assertEqual(variables["yearFrom"], 20141231)
        self.assertEqual(variables["yearTo"], 20210000)
        self.assertEqual(variables["sort"], ["POPULARITY_DESC"])
        self.assertNotIn("search", variables)
        self.assertIs(variables["isAdult"], False)
        self.assertEqual(variables["minScore"], 74)  # inclusive minimum over a strict filter

        query.reset_mock()
        self.call("search", {"minScore": 0}, query)
        self.assertNotIn("minScore", query.await_args.args[1])

        query.reset_mock()
        self.call("search", {"search": "frieren"}, query)
        self.assertEqual(query.await_args.args[1]["sort"], ["SEARCH_MATCH"])

    def test_media_hides_adult_titles_and_recommendations(self):
        media = {"id": 5, "isAdult": False, "recommendations": {"nodes": [
            {"mediaRecommendation": {"id": 6, "isAdult": True}},
            {"mediaRecommendation": {"id": 7, "isAdult": False}},
            {"mediaRecommendation": None},
        ]}}
        query = mock.AsyncMock(return_value={"data": {"Media": media}})
        status, body = self.call("media", {"id": 5}, query)
        self.assertEqual(status, 200)
        self.assertEqual([r["id"] for r in body["media"]["recommendations"]], [7])
        self.assertEqual(query.await_args.kwargs, {"auth": True, "user": 42})

        media = {"id": 5, "isAdult": False,
                 "tags": [{"name": "Magic"}, {"name": "Nudity", "isAdult": True}],
                 "relations": {"edges": [{"node": {"id": 1}}, {"node": {"id": 2, "isAdult": True}}]}}
        status, body = self.call("media", {"id": 5}, mock.AsyncMock(return_value={"data": {"Media": dict(media)}}))
        self.assertEqual(status, 200)
        self.assertEqual([t["name"] for t in body["media"]["tags"]], ["Magic"])
        self.assertEqual([e["node"]["id"] for e in body["media"]["relations"]["edges"]], [1])
        query = mock.AsyncMock(return_value={"data": {"Media": dict(media)}})
        status, body = self.call("media", {"id": 5}, query, prefs=self.FakePrefs({42: {"adult": True}}))
        self.assertEqual((status, len(body["media"]["tags"]), len(body["media"]["relations"]["edges"])), (200, 2, 2))
        query = mock.AsyncMock(return_value={"data": {"Media": media}})
        self.call("media", {"id": 5}, query)
        self.assertEqual(query.await_args.kwargs, {"auth": True, "user": 42})

        adult = mock.AsyncMock(return_value={"data": {"Media": {"id": 9, "isAdult": True}}})
        self.assertEqual(self.call("media", {"id": 9}, adult)[0], 403)
        missing = mock.AsyncMock(return_value={"errors": [{"message": "Not Found."}], "data": None})
        self.assertEqual(self.call("media", {"id": 9}, missing), (502, {"error": "AniList: Not Found."}))

    def test_account_ops_need_a_linked_account(self):
        query = mock.AsyncMock()
        self.assertEqual(self.call("me", {}, query), (200, {"viewer": None}))
        self.assertEqual(self.call("list", {}, query)[0], 401)
        self.assertEqual(self.call("save", {"mediaId": 1, "progress": 2}, query)[0], 401)
        query.assert_not_awaited()

    def test_save_scales_score_and_validates(self):
        query = mock.AsyncMock(return_value={"data": {"SaveMediaListEntry": {"id": 1, "progress": 3}}})
        status, body = self.call("save", {"mediaId": 10, "status": "CURRENT", "progress": 3, "score": 8.5}, query, linked=True)
        self.assertEqual((status, body), (200, {"entry": {"id": 1, "progress": 3}}))
        self.assertEqual(query.await_args.args[1], {"mediaId": 10, "status": "CURRENT", "progress": 3, "scoreRaw": 85})
        self.assertEqual(self.call("save", {"mediaId": 10}, query, linked=True)[0], 400)
        self.assertEqual(self.call("save", {"mediaId": 10, "score": 11}, query, linked=True)[0], 400)
        self.assertEqual(self.call("save", {"mediaId": 10, "status": "WATCHING"}, query, linked=True)[0], 400)

        failed = mock.AsyncMock(return_value={
            "data": {"SaveMediaListEntry": None}, "errors": [{"message": "Invalid token"}]})
        self.assertEqual(self.call("save", {"mediaId": 10, "progress": 1}, failed, linked=True),
                         (502, {"error": "AniList: Invalid token"}))

    def test_list_uses_viewer_id(self):
        responses = [
            {"data": {"Viewer": {"id": 77, "name": "n"}}},
            {"data": {"MediaListCollection": {"lists": [{"entries": [{"id": 1}]}, {"entries": [{"id": 2}]}]}}},
        ]
        query = mock.AsyncMock(side_effect=responses)
        status, body = self.call("list", {"type": "MANGA"}, query, linked=True)
        self.assertEqual((status, body), (200, {"entries": [{"id": 1}, {"id": 2}]}))
        # No status key at all: AniList answers an explicit null status with no lists.
        self.assertEqual(query.await_args.args[1], {"userId": 77, "type": "MANGA"})

    def test_list_all_merges_dedupes_and_sorts(self):
        responses = [
            {"data": {"Viewer": {"id": 77, "name": "n"}}},
            {"data": {"MediaListCollection": {"lists": [
                {"entries": [{"id": 1, "updatedAt": 10}, {"id": 2, "updatedAt": 30}]},
                {"entries": [{"id": 3, "updatedAt": 20}, None]},
                {"entries": [{"id": 2, "updatedAt": 30}]},  # same entry again, from a custom list
            ]}}},
        ]
        query = mock.AsyncMock(side_effect=responses)
        status, body = self.call("list", {"status": None}, query, linked=True)
        self.assertNotIn("status", query.await_args.args[1])
        self.assertEqual((status, [e["id"] for e in body["entries"]]), (200, [2, 3, 1]))

        responses[1] = {"data": {"MediaListCollection": {"lists": []}}}
        query = mock.AsyncMock(side_effect=responses)
        self.call("list", {"status": "PLANNING"}, query, linked=True)
        self.assertEqual(query.await_args.args[1]["status"], "PLANNING")
        self.assertEqual(self.call("list", {"status": "WATCHING"}, mock.AsyncMock(side_effect=responses), linked=True)[0], 400)

    def test_delete_removes_entry_and_validates(self):
        query = mock.AsyncMock(return_value={"data": {"DeleteMediaListEntry": {"deleted": True}}})
        self.assertEqual(self.call("delete", {"entryId": 55}, query)[0], 401)
        query.assert_not_awaited()
        self.assertEqual(self.call("delete", {"entryId": 55}, query, linked=True), (200, {"deleted": True}))
        self.assertIn("DeleteMediaListEntry", query.await_args.args[0])
        self.assertEqual(query.await_args.args[1], {"id": 55})
        self.assertEqual(query.await_args.kwargs, {"auth": True, "user": 42})
        for bad in ({}, {"entryId": 0}, {"entryId": "x"}, {"entryId": True}):
            self.assertEqual(self.call("delete", bad, query, linked=True)[0], 400)

        not_deleted = mock.AsyncMock(return_value={"data": {"DeleteMediaListEntry": {"deleted": False}}})
        self.assertEqual(self.call("delete", {"entryId": 55}, not_deleted, linked=True)[0], 502)
        failed = mock.AsyncMock(return_value={
            "data": {"DeleteMediaListEntry": None}, "errors": [{"message": "Record not found"}]})
        self.assertEqual(self.call("delete", {"entryId": 55}, failed, linked=True),
                         (502, {"error": "AniList: Record not found"}))

    def test_taxonomy_cached_for_eight_hours(self):
        tax = {"data": {"GenreCollection": ["Action"], "MediaTagCollection": []}}
        query = mock.AsyncMock(return_value=tax)
        with mock.patch.object(self.wa.time, "monotonic", return_value=1000.0):
            self.assertEqual(self.call("taxonomy", {}, query)[0], 200)
            self.assertEqual(self.call("taxonomy", {}, query)[0], 200)
        self.assertEqual(query.await_count, 1)
        with mock.patch.object(self.wa.time, "monotonic", return_value=1000.0 + 8 * 3600 + 1):
            self.call("taxonomy", {}, query)
        self.assertEqual(query.await_count, 2)
        error = mock.AsyncMock(return_value={"errors": [{"message": "down"}], "data": {"GenreCollection": None}})
        self.wa.clear_taxonomy_cache()
        self.assertEqual(self.call("taxonomy", {}, error)[0], 502)
        self.assertIsNone(self.wa._taxonomy_cache["data"])

    def test_schedule_and_taxonomy_drop_adult_content(self):
        sched = {"data": {"Page": {"pageInfo": {"hasNextPage": False}, "airingSchedules": [
            {"media": {"id": 1}}, {"media": {"id": 2, "isAdult": True}}]}}}
        query = mock.AsyncMock(return_value=sched)
        status, body = self.call("schedule", {"start": 1_800_000_000}, query)
        self.assertEqual(status, 200)
        self.assertEqual([i["media"]["id"] for i in body["items"]], [1])
        self.assertEqual(query.await_args.args[1]["end"], 1_800_086_400)
        self.call("schedule", {"start": 1_800_000_000, "end": 1_800_082_800}, query)  # 23-hour DST day
        self.assertEqual(query.await_args.args[1]["end"], 1_800_082_800)
        self.call("schedule", {"start": 1_800_000_000, "end": None}, query)
        self.assertEqual(query.await_args.args[1]["end"], 1_800_086_400)
        self.assertEqual(self.call("schedule", {}, query), (400, {"error": "Invalid start"}))
        self.assertEqual(self.call("schedule", {"start": 1_800_000_000, "end": 1_700_000_000}, query)[0], 400)
        tax = {"data": {"GenreCollection": ["Action", "Hentai"], "MediaTagCollection": [
            {"name": "Isekai", "category": "Setting"}, {"name": "Nudity", "isAdult": True}]}}
        status, body = self.call("taxonomy", {}, mock.AsyncMock(return_value=tax))
        self.assertEqual(status, 200)
        self.assertEqual(body, {"genres": ["Action"], "tags": [{"name": "Isekai", "category": "Setting", "adult": False}]})

    def test_settings_persist_and_unlock_adult_content(self):
        prefs = self.FakePrefs()
        query = mock.AsyncMock()
        # Spoiler 18+ images is on by default.
        self.assertEqual(self.call("settings", {}, query, prefs=prefs),
                         (200, {"settings": {"adult": False, "spoiler": True}}))
        self.assertEqual(self.call("set_settings", {"adult": "yes"}, query, prefs=prefs)[0], 400)
        self.assertEqual(self.call("set_settings", {}, query, prefs=prefs)[0], 400)
        self.assertEqual(self.call("set_settings", {"adult": True}, query, prefs=prefs),
                         (200, {"settings": {"adult": True, "spoiler": True}}))
        self.assertEqual(self.call("set_settings", {"spoiler": False}, query, prefs=prefs),
                         (200, {"settings": {"adult": True, "spoiler": False}}))
        self.assertEqual(prefs.data, {42: {"adult": True, "spoiler": False}})
        self.assertEqual(self.call("set_settings", {"adult": True}, query, prefs=None)[0], 503)
        query.assert_not_awaited()

        page = {"data": {"Page": {"pageInfo": {"hasNextPage": False}, "media": []}}}
        search = mock.AsyncMock(return_value=page)
        self.call("search", {}, search, prefs=prefs)
        self.assertNotIn("isAdult", search.await_args.args[1])

        media = mock.AsyncMock(return_value={"data": {"Media": {"id": 9, "isAdult": True, "recommendations": {
            "nodes": [{"mediaRecommendation": {"id": 6, "isAdult": True}}]}}}})
        status, body = self.call("media", {"id": 9}, media, prefs=prefs)
        self.assertEqual(status, 200)
        self.assertEqual([r["id"] for r in body["media"]["recommendations"]], [6])

        tax = {"data": {"GenreCollection": ["Action", "Hentai"], "MediaTagCollection": [
            {"name": "Nudity", "category": "Sexual Content", "isAdult": True}]}}
        _status, body = self.call("taxonomy", {}, mock.AsyncMock(return_value=tax), prefs=prefs)
        self.assertEqual(body["genres"], ["Action", "Hentai"])
        self.assertEqual(body["tags"], [{"name": "Nudity", "category": "Sexual Content", "adult": True}])

        # Another user's opt-in doesn't leak.
        other = self.FakePrefs({7: {"adult": True}})
        self.assertEqual(self.call("media", {"id": 9}, media, prefs=other)[0], 403)

    def test_rate_limit(self):
        self.assertFalse(any(self.wa._rate_limited(1, now=100.0) for _ in range(20)))
        self.assertTrue(self.wa._rate_limited(1, now=100.5))
        self.assertFalse(self.wa._rate_limited(1, now=111.0))

    def test_rate_limit_is_enforced_on_api_calls_and_forgets_idle_users(self):
        query = mock.AsyncMock(return_value={"data": {"GenreCollection": [], "MediaTagCollection": []}})
        statuses = [self.call("taxonomy", {}, query)[0] for _ in range(21)]
        self.assertEqual(statuses[:20], [200] * 20)
        self.assertEqual(statuses[20], 429)

        self.wa._calls.clear()
        for uid in range(self.wa._SWEEP_AT):
            self.wa._rate_limited(uid, now=100.0)
        self.wa._rate_limited(-1, now=200.0)
        self.assertEqual(list(self.wa._calls), [-1])
        for uid in range(self.wa._SWEEP_AT):
            self.wa._rate_limited(uid, now=201.0)
        self.wa._rate_limited(-2, now=205.0)  # within a window of the last sweep: no sweep
        self.assertEqual(len(self.wa._calls), self.wa._SWEEP_AT + 2)

    def test_index_page_never_injects_html_from_data(self):
        page = Path("anibot/webapp/index.html").read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", page)
        for sink in ("insertAdjacentHTML", "outerHTML", "document.write", "createContextualFragment", "DOMParser"):
            self.assertNotIn(sink, page)
        self.assertIn('fetch("/app/api/"', page)


# ---------------------------------------------------------------------------
# Self-update (scripts/self_update.py, /git, /gitpull) and /generatesession
# ---------------------------------------------------------------------------


def _load_self_update():
    spec = importlib.util.spec_from_file_location("self_update_under_test", PROJECT_ROOT / "scripts" / "self_update.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _process_gone(pid, wait=5.0):
    """True once pid has exited (or is a zombie waiting for init to reap it)."""
    import time

    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            if "\tZ" in Path(f"/proc/{pid}/status").read_text().split("State:")[1][:4]:
                return True
        except (OSError, IndexError):
            return True
        time.sleep(0.1)
    return False


def _git(cwd, *args):
    import subprocess

    inherited = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env = {**inherited, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True)


class TestSelfUpdate(unittest.TestCase):
    def setUp(self):
        self.su = _load_self_update()

    def test_normalize_repo(self):
        self.assertEqual(self.su.normalize_repo("lostb053/ani-info"), "https://github.com/lostb053/ani-info.git")
        self.assertEqual(self.su.normalize_repo("https://github.com/a/b.git"), "https://github.com/a/b.git")
        self.assertEqual(self.su.normalize_repo(""), "")
        for bad in ("https://user:tok@github.com/a/b", "git@github.com:a/b.git", "http://github.com/a/b"):
            with self.subTest(bad=bad), self.assertRaises(self.su.UpdateError):
                self.su.normalize_repo(bad)

    def test_token_goes_in_env_header_not_argv(self):
        env = self.su.git_auth_env("secret-token")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertNotIn("secret-token", " ".join(env.values()))
        self.assertTrue(env["GIT_CONFIG_VALUE_0"].startswith("AUTHORIZATION: basic "))
        self.assertNotIn("GIT_CONFIG_COUNT", self.su.git_auth_env(""))

    def test_pull_into_folder_without_git_then_update(self):

        with tempfile.TemporaryDirectory() as tmp:
            src, app = Path(tmp, "src"), Path(tmp, "app")
            src.mkdir()
            app.mkdir()
            _git(src, "init", "-q", "-b", "main")
            Path(src, "f.txt").write_text("one")
            _git(src, "add", ".")
            _git(src, "commit", "-qm", "first")
            Path(app, "f.txt").write_text("one")  # the image's copy, no .git
            updater = self.su.Updater(app, "", f"file://{src}", "main")
            changed, summary = updater.pull()
            self.assertTrue(changed, summary)
            changed, summary = self.su.Updater(app, "", "", "main").pull()
            self.assertFalse(changed)
            self.assertIn("Already up to date", summary)
            Path(src, "f.txt").write_text("two")
            _git(src, "commit", "-qam", "second")
            changed, summary = self.su.Updater(app, "", "", "main").pull()
            self.assertTrue(changed)
            self.assertIn("second", summary)
            self.assertEqual(Path(app, "f.txt").read_text(), "two")
            # Local edits to tracked files are never overwritten.
            Path(app, "f.txt").write_text("local edit")
            Path(src, "f.txt").write_text("three")
            _git(src, "commit", "-qam", "third")
            with self.assertRaises(self.su.UpdateError):
                self.su.Updater(app, "", "", "main").pull()
            self.assertEqual(Path(app, "f.txt").read_text(), "local edit")

    def test_requirements_reinstall_only_when_changed(self):

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"VIRTUAL_ENV": tmp}):
            repo = Path(tmp)
            Path(repo, "requirements.txt").write_text("natsort\n")
            ok = SimpleNamespace(returncode=0, stdout="", stderr="")
            with mock.patch.object(self.su, "run_in_group", return_value=ok) as run:
                self.assertEqual(self.su.sync_requirements(repo)[0], True)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(self.su.sync_requirements(repo), (False, "Requirements unchanged."))
                self.assertEqual(run.call_count, 1)
                Path(repo, "requirements.txt").write_text("natsort\npsutil\n")
                self.su.sync_requirements(repo)
                self.assertEqual(run.call_count, 2)
            # A failed install keeps the old stamp, so the next run retries.
            Path(repo, "requirements.txt").write_text("natsort\npsutil\naiohttp\n")
            failed = SimpleNamespace(returncode=1, stdout="", stderr="boom")
            with mock.patch.object(self.su, "run_in_group", return_value=failed), \
                    self.assertRaises(self.su.UpdateError):
                self.su.sync_requirements(repo)
            with mock.patch.object(self.su, "run_in_group", return_value=ok):
                self.assertTrue(self.su.sync_requirements(repo)[0])

    @staticmethod
    def _shallow_setup(tmp):
        src, app = Path(tmp, "src"), Path(tmp, "app")
        src.mkdir()
        app.mkdir()
        _git(src, "init", "-q", "-b", "main")
        Path(src, "anibot").mkdir()
        Path(src, "anibot", "kept.py").write_text("one")
        _git(src, "add", ".")
        _git(src, "commit", "-qm", "first")
        return src, app

    def test_fresh_checkout_drops_files_the_repo_deleted(self):

        with tempfile.TemporaryDirectory() as tmp:
            src, app = self._shallow_setup(tmp)
            Path(app, "anibot").mkdir()
            Path(app, "anibot", "kept.py").write_text("one")
            Path(app, "anibot", "removed_plugin.py").write_text("old")
            Path(app, ".gitignore").write_text("data.txt\n")  # the image's .gitignore
            Path(app, "data.txt").write_text("keep me")
            self.su.Updater(app, "", f"file://{src}", "main").pull()
            self.assertFalse(Path(app, "anibot", "removed_plugin.py").exists())
            self.assertTrue(Path(app, "data.txt").exists())

    def test_shallow_checkout_keeps_local_commit(self):

        with tempfile.TemporaryDirectory() as tmp:
            src, app = self._shallow_setup(tmp)
            self.su.Updater(app, "", f"file://{src}", "main").pull()
            Path(app, "anibot", "kept.py").write_text("local work")
            _git(app, "commit", "-qam", "local")
            Path(src, "anibot", "kept.py").write_text("two")
            _git(src, "commit", "-qam", "second")
            with self.assertRaises(self.su.UpdateError):
                self.su.Updater(app, "", "", "main").pull()
            self.assertEqual(Path(app, "anibot", "kept.py").read_text(), "local work")

    def test_refused_update_can_run_once_the_edit_is_gone(self):

        with tempfile.TemporaryDirectory() as tmp:
            src, app = self._shallow_setup(tmp)
            self.su.Updater(app, "", f"file://{src}", "main").pull()
            Path(src, "anibot", "kept.py").write_text("two")
            _git(src, "commit", "-qam", "second")
            Path(app, "anibot", "kept.py").write_text("local edit")
            with self.assertRaises(self.su.UpdateError):
                self.su.Updater(app, "", "", "main").pull()
            _git(app, "checkout", "--", "anibot/kept.py")
            changed, _ = self.su.Updater(app, "", "", "main").pull()
            self.assertTrue(changed)
            self.assertEqual(Path(app, "anibot", "kept.py").read_text(), "two")

    def test_failed_install_rolls_back_and_next_run_retries(self):

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"VIRTUAL_ENV": tmp, "GIT_TOKEN": "", "GIT_BRANCH": "main", "AUTO_UPDATE": "true"}
        ):
            src, app = self._shallow_setup(tmp)
            Path(src, "requirements.txt").write_text("a\n")
            _git(src, "add", ".")
            _git(src, "commit", "-qm", "reqs")
            with mock.patch.dict(os.environ, {"GIT_REPO": f"file://{src}"}), \
                    mock.patch.object(self.su, "load_stored_git_config", return_value={}), \
                    mock.patch.object(self.su, "normalize_repo", side_effect=lambda v: v), \
                    contextlib.redirect_stdout(io.StringIO()):
                with mock.patch.object(self.su, "sync_requirements", return_value=(True, "ok")):
                    self.assertEqual(self.su.main([str(app)]), self.su.EXIT_UPDATED)
                first = Path(app, "requirements.txt").read_text()
                Path(src, "requirements.txt").write_text("a\nb\n")
                _git(src, "commit", "-qam", "new dependency")
                calls = []

                def failing_install(repo_dir, force=False):
                    calls.append((Path(repo_dir, "requirements.txt").read_text(), force))
                    if not force:
                        raise self.su.UpdateError("pip")
                    return True, "ok"

                with mock.patch.object(self.su, "sync_requirements", side_effect=failing_install):
                    self.assertEqual(self.su.main([str(app)]), self.su.EXIT_FAILED)
                self.assertEqual(Path(app, "requirements.txt").read_text(), first)  # rolled back
                # ...and the old requirements were reinstalled over any partial upgrade.
                self.assertEqual(calls, [("a\nb\n", False), (first, True)])
                with mock.patch.object(self.su, "sync_requirements", return_value=(True, "ok")):
                    self.assertEqual(self.su.main([str(app)]), self.su.EXIT_UPDATED)
                self.assertEqual(Path(app, "requirements.txt").read_text(), "a\nb\n")

    def test_failed_first_install_restores_the_image_code(self):

        with tempfile.TemporaryDirectory() as tmp:
            src, app = self._shallow_setup(tmp)
            Path(src, "anibot", "kept.py").write_text("needs a new package")
            _git(src, "commit", "-qam", "second")
            Path(app, "anibot").mkdir()
            Path(app, "anibot", "kept.py").write_text("image code")
            updater = self.su.Updater(app, "", f"file://{src}", "main")
            self.assertTrue(updater.pull()[0])
            self.assertEqual(Path(app, "anibot", "kept.py").read_text(), "needs a new package")
            updater.rollback()
            self.assertEqual(Path(app, "anibot", "kept.py").read_text(), "image code")
            # The baseline counts as ours, so the next run updates normally.
            self.assertTrue(self.su.Updater(app, "", "", "main").pull()[0])

    def test_inherited_git_dir_is_ignored(self):

        with tempfile.TemporaryDirectory() as tmp:
            src, app = self._shallow_setup(tmp)
            other = Path(tmp, "other")
            other.mkdir()
            _git(other, "init", "-q")
            with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}):
                self.su.Updater(app, "", f"file://{src}", "main").pull()
            self.assertTrue(Path(app, ".git").is_dir())
            self.assertEqual(Path(app, "anibot", "kept.py").read_text(), "one")

    def test_branch_names_are_validated(self):

        with tempfile.TemporaryDirectory() as tmp:
            src, app = self._shallow_setup(tmp)
            for bad in ("--upload-pack=touch x", "a..b", "-x"):
                with self.subTest(bad=bad), self.assertRaises(self.su.UpdateError):
                    self.su.Updater(app, "", f"file://{src}", bad).pull()

    def test_bad_branch_leaves_folder_alone_and_retry_keeps_baseline(self):

        with tempfile.TemporaryDirectory() as tmp:
            src, app = Path(tmp, "src"), Path(tmp, "app")
            src.mkdir()
            app.mkdir()
            _git(src, "init", "-q", "-b", "main")
            Path(src, "f.txt").write_text("one")
            _git(src, "add", ".")
            _git(src, "commit", "-qm", "first")
            Path(app, "f.txt").write_text("image")
            with self.assertRaises(self.su.UpdateError):
                self.su.Updater(app, "", f"file://{src}", "a..b").pull()
            self.assertFalse(Path(app, ".git").exists())
            # An interrupted first run (git init done, no commit yet) still records a baseline.
            _git(app, "init", "-q")
            _git(app, "remote", "add", "origin", f"file://{src}")
            updater = self.su.Updater(app, "", "", "main")
            self.assertTrue(updater.pull()[0])
            self.assertTrue(updater.previous)
            updater.rollback()
            self.assertEqual(Path(app, "f.txt").read_text(), "image")

    def test_baseline_without_its_ref_still_counts_as_ours(self):

        with tempfile.TemporaryDirectory() as tmp:
            src, app = self._shallow_setup(tmp)
            Path(app, "anibot").mkdir()
            Path(app, "anibot", "kept.py").write_text("image code")
            updater = self.su.Updater(app, "", f"file://{src}", "main")
            updater._prepare_repo()
            updater._commit_baseline()
            # Simulate a crash before the deployed ref was written.
            for ref in _git(app, "for-each-ref", "--format=%(refname)", "refs/anibot").stdout.split():
                _git(app, "update-ref", "-d", ref)
            self.assertTrue(self.su.Updater(app, "", "", "main").pull()[0])
            self.assertEqual(Path(app, "anibot", "kept.py").read_text(), "one")

    @unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc")
    def test_timeout_kills_the_whole_process_group(self):

        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp, "child.pid")
            code = (
                "import subprocess, sys, time;"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
                f"open({str(pid_file)!r}, 'w').write(str(p.pid));"
                "time.sleep(60)"
            )
            with self.assertRaises(self.su.subprocess.TimeoutExpired):
                self.su.run_in_group([sys.executable, "-c", code], Path(tmp), 2)
            self.assertTrue(_process_gone(int(pid_file.read_text())), "pip's child survived the timeout")

    @unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc")
    def test_outer_killpg_on_the_updater_also_stops_pip(self):
        import signal
        import subprocess
        import time

        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp, "child.pid")
            pip_like = (
                "import subprocess, sys, time;"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
                f"open({str(pid_file)!r}, 'w').write(str(p.pid));"
                "time.sleep(60)"
            )
            updater_like = (
                "import importlib.util, sys;"
                f"spec = importlib.util.spec_from_file_location('su', {str(PROJECT_ROOT / "scripts" / "self_update.py")!r});"
                "su = importlib.util.module_from_spec(spec); spec.loader.exec_module(su);"
                f"su.run_in_group([sys.executable, '-c', {pip_like!r}], su.Path({tmp!r}), 120)"
            )
            # The bot starts the updater in its own session and kills that group on timeout.
            updater = subprocess.Popen([sys.executable, "-c", updater_like], start_new_session=True)
            for _ in range(100):
                if pid_file.exists() and pid_file.read_text():
                    break
                time.sleep(0.1)
            os.killpg(updater.pid, signal.SIGKILL)
            updater.wait()
            self.assertTrue(_process_gone(int(pid_file.read_text())), "pip's child survived the outer kill")

    def test_env_overrides_stored_settings(self):
        stored = {"token": "db-token", "repo": "a/db", "branch": "dev"}
        with mock.patch.dict(os.environ, {"GIT_TOKEN": "", "GIT_REPO": "", "GIT_BRANCH": ""}):
            self.assertEqual(self.su.resolve_settings(stored), ("db-token", "https://github.com/a/db.git", "dev"))
        with mock.patch.dict(os.environ, {"GIT_TOKEN": "env", "GIT_REPO": "a/env", "GIT_BRANCH": "x"}):
            self.assertEqual(self.su.resolve_settings(stored), ("env", "https://github.com/a/env.git", "x"))


class TestGitCommand(unittest.TestCase):
    def setUp(self):
        from pyrogram.enums import ChatType

        from anibot.plugins import gitpull

        self.gitpull = gitpull
        self.handler = inspect.unwrap(gitpull.git_cmd)
        self.message = mock.MagicMock()
        self.message.reply_text = mock.AsyncMock()
        self.message.delete = mock.AsyncMock()
        self.message.chat = SimpleNamespace(id=12345, type=ChatType.PRIVATE)
        self.ChatType = ChatType

    def _run(self, text, **patches):

        self.message.text = text
        set_config = mock.AsyncMock()
        with mock.patch.object(self.gitpull, "set_config", set_config), \
                mock.patch.object(self.gitpull, "get_config", mock.AsyncMock(return_value={})):
            _drive(self.handler(None, self.message))
        return set_config

    def test_token_is_saved_and_message_deleted(self):
        set_config = self._run("/git token ghp_secret")
        self.message.delete.assert_awaited_once()
        set_config.assert_awaited_once_with("git", token="ghp_secret")
        self.assertNotIn("ghp_secret", str(self.message.reply_text.await_args))

    def test_repo_and_help(self):
        set_config = self._run("/git repo lostb053/ani-info")
        set_config.assert_awaited_once_with("git", repo="https://github.com/lostb053/ani-info.git")
        self._run("/git")
        self.assertIn("/git token TOKEN", self.message.reply_text.await_args.args[0])
        self.message.delete.assert_not_awaited()


class TestGenerateSession(unittest.TestCase):
    def setUp(self):
        from pyrogram.enums import ChatType

        from anibot.plugins import session

        self.session = session
        self.ChatType = ChatType
        session._LOGINS.clear()

    def tearDown(self):
        self.session._LOGINS.clear()

    def _message(self, text):
        msg = mock.MagicMock()
        msg.text = text
        msg.from_user.id = 12345
        msg.chat = SimpleNamespace(id=12345, type=self.ChatType.PRIVATE)
        msg.reply_text = mock.AsyncMock()
        msg.delete = mock.AsyncMock()
        return msg

    def test_failed_answer_of_a_replaced_login_spares_the_new_one(self):
        from pyrogram.errors import RPCError

        old_client, new_client = mock.AsyncMock(), mock.AsyncMock()
        old = self.session.LoginState(client=old_client)
        new = self.session.LoginState(client=new_client)
        self.session._LOGINS[12345] = old

        async def flow():
            msg = self._message("+49 170 1234567")

            async def delete():
                # A second /generatesession replaces the login while this delete is pending.
                self.session._LOGINS[12345] = new
                raise RPCError()

            msg.delete.side_effect = delete
            await self.session.login_reply(None, msg)

        _drive(flow())
        self.assertIs(self.session._LOGINS[12345], new)
        new_client.disconnect.assert_not_awaited()
        old_client.disconnect.assert_awaited()

    def test_code_cleanup(self):
        self.assertEqual(self.session.clean_code("1 2 3 4 5"), "12345")
        self.assertEqual(self.session.clean_code("1-2-3"), "123")
        self.assertEqual(self.session.clean_phone("+49 170 123-45 67"), "+491701234567")

    def test_full_login_with_password_saves_session_and_restarts(self):

        from pyrogram.errors import SessionPasswordNeeded

        login_client = mock.AsyncMock()
        login_client.send_code.return_value = SimpleNamespace(phone_code_hash="hash")
        login_client.sign_in.side_effect = SessionPasswordNeeded()
        login_client.get_me.return_value = SimpleNamespace(id=7, username="me")
        login_client.export_session_string.return_value = "SESSION-STRING"
        set_config = mock.AsyncMock()

        async def flow():
            state = self.session.LoginState(client=login_client)
            self.session._LOGINS[12345] = state
            for text in ("+49 170 1234567", "1 2 3 4 5", " /hunter2 "):
                msg = self._message(text)
                await self.session.login_reply(None, msg)
                msg.delete.assert_awaited_once()
            return msg

        with mock.patch.object(self.session, "set_config", set_config), \
                mock.patch.object(self.session, "_restart", mock.AsyncMock()) as restart, \
                self.assertLogs(self.session.logger, "INFO") as logs:
            last = _drive(flow())
        login_client.send_code.assert_awaited_once_with("+491701234567")
        login_client.sign_in.assert_awaited_once_with("+491701234567", "hash", "12345")
        login_client.check_password.assert_awaited_once_with(" /hunter2 ")
        set_config.assert_awaited_once_with("user_session", session="SESSION-STRING", account="@me", user_id=7)
        restart.assert_awaited_once()
        self.assertEqual(self.session._LOGINS, {})
        login_client.disconnect.assert_awaited()
        joined = "\n".join(logs.output) + str(last.reply_text.await_args_list)
        for secret in ("SESSION-STRING", "hunter2", "12345\"", "1701234567"):
            self.assertNotIn(secret, joined)

    def test_undeletable_answer_stops_login(self):

        from pyrogram.errors import RPCError

        login_client = mock.AsyncMock()

        async def flow():
            self.session._LOGINS[12345] = self.session.LoginState(client=login_client)
            msg = self._message("+49 170 1234567")
            msg.delete.side_effect = RPCError()
            await self.session.login_reply(None, msg)
            return msg

        msg = _drive(flow())
        self.assertEqual(self.session._LOGINS, {})
        login_client.send_code.assert_not_awaited()
        self.assertIn("could not delete", msg.reply_text.await_args.args[0])

    def test_cancel_during_sign_in_wins_over_saving(self):

        login_client = mock.AsyncMock()
        set_config = mock.AsyncMock()

        async def flow():
            state = self.session.LoginState(client=login_client, step=self.session.STEP_CODE)
            self.session._LOGINS[12345] = state

            async def sign_in(*args):
                # /cancel lands while Telegram is still checking the code.
                await self.session.login_reply(None, self._message("/cancel"))
                return SimpleNamespace(id=7)

            login_client.sign_in.side_effect = sign_in
            await self.session.login_reply(None, self._message("1 2 3 4 5"))

        with mock.patch.object(self.session, "set_config", set_config), \
                mock.patch.object(self.session, "_restart", mock.AsyncMock()) as restart:
            _drive(flow())
        set_config.assert_not_awaited()
        restart.assert_not_awaited()
        login_client.export_session_string.assert_not_awaited()

    def test_cancel_and_other_commands(self):

        login_client = mock.AsyncMock()

        async def flow():
            self.session._LOGINS[12345] = self.session.LoginState(client=login_client)
            other = self._message("/anime naruto")
            await self.session.login_reply(None, other)
            other.delete.assert_not_awaited()
            self.assertIn(12345, self.session._LOGINS)
            await self.session.login_reply(None, self._message("/cancel"))

        _drive(flow())
        self.assertEqual(self.session._LOGINS, {})
        login_client.disconnect.assert_awaited()


class TestUserSessionChoice(unittest.TestCase):
    def test_stored_session_wins_and_bad_one_falls_back_to_env(self):

        import anibot.__main__ as main_mod

        started = []

        def build(session_string):
            client = mock.AsyncMock()
            if session_string == "stored-bad":
                client.start.side_effect = RuntimeError("revoked")
            client.start.side_effect = client.start.side_effect or (lambda: started.append(session_string))
            return client

        for stored, env, expected in (
            ("stored-ok", "env", ["stored-ok"]),
            ("stored-bad", "env", ["env"]),
            ("", "env", ["env"]),
            ("", "", []),
        ):
            started.clear()
            with self.subTest(stored=stored, env=env), \
                    mock.patch.object(main_mod, "get_stored_user_session", mock.AsyncMock(return_value=stored)), \
                    mock.patch.object(main_mod, "ENV_USER_SESSION", env), \
                    mock.patch.object(main_mod, "build_user_client", side_effect=build), \
                    mock.patch.object(main_mod.anibot, "user_client", None):
                client = _drive(main_mod._start_user_client())
                self.assertEqual(started, expected)
                self.assertIs(main_mod.anibot.user_client, client)
                self.assertEqual(client is None, not expected)


@unittest.skipUnless(_REAL_PYROGRAM, "needs kurigram's HTML parser and TL objects")
class TestRichMessages(unittest.TestCase):
    """Rich message layouts (Bot API 10.1+) and their plain-text fallback."""

    def setUp(self):
        from anibot.utils import rich

        self.rich = rich
        patcher = mock.patch.object(rich, "RICH_ENABLED", True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_input_peer_raises_value_error_when_the_chat_cannot_resolve(self):
        client = SimpleNamespace(resolve_peer=mock.AsyncMock(side_effect=["peer", None]))
        self.assertEqual(_drive(self.rich.input_peer(client, 5)), "peer")
        with self.assertRaises(ValueError):
            _drive(self.rich.input_peer(client, 5))
        with self.assertRaises(ValueError):
            _drive(self.rich.input_peer(client, None))
        self.assertEqual(client.resolve_peer.await_count, 2)

    def test_adult_cards_blur_their_media(self):
        from anibot.utils.data_parser import _core

        self.assertEqual(self.rich.image("https://e.com/a.jpg", spoiler=True), '<img src="https://e.com/a.jpg" tg-spoiler/>')
        self.assertEqual(self.rich.video("https://e.com/v.mp4", spoiler=True), '<video src="https://e.com/v.mp4" tg-spoiler></video>')
        _core.store_card_extras({"id": 424242, "isAdult": True}, "anime")
        self.addCleanup(_core.ADULT_MEDIA.pop, "424242", None)
        self.addCleanup(_core.CARD_EXTRAS.pop, "424242", None)
        self.assertTrue(_core.is_adult_card_image("https://img.anili.st/media/424242"))
        _core.store_card_extras({"id": 424242, "isAdult": False}, "anime")
        self.assertFalse(_core.is_adult_card_image("https://img.anili.st/media/424242"))
        layouts = _drive(self.rich.card_layouts("https://img.anili.st/media/1", "**Title**", spoiler=True))
        self.assertIn("tg-spoiler/>", layouts[0])

    def test_reverse_spoilers_the_adult_clip_but_never_the_searched_frame(self):
        from anibot.plugins import tracemoepy as tm

        entry = {"anilist": {"id": 1, "title": {"romaji": "X"}, "isAdult": True}, "video": "https://e.com/v.mp4"}
        kwargs = {"is_nsfw_blocked": False, "page_idx": 0, "total_results": 1, "frame_idx": 0, "total_frames": 1, "has_frame": True}
        with_clip = tm._trace_rich_layouts(entry, spoiler=True, **kwargs)[0]
        self.assertIn('<video src="https://e.com/v.mp4" tg-spoiler>', with_clip)
        self.assertRegex(with_clip, r'<img src="tg://photo\?id=[^"]+"/>')
        unspoiled = tm._trace_rich_layouts(entry, **kwargs)[0]
        self.assertNotIn(" tg-spoiler", unspoiled)

    def test_close_keeps_the_picker_when_restoring_the_cards_buttons_fails(self):
        from anibot.plugins import anilist_progress as anilist

        cq = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=-100), id=7))
        rows = ["card rows"]
        swap = mock.AsyncMock(side_effect=[None, ["picker rows"]])
        with _patch_anilist("_card_picker_state", mock.AsyncMock(return_value={"rows": rows})), \
                _patch_anilist("_forget_card_picker", mock.AsyncMock()) as forget, \
                mock.patch.object(anilist.rich, "swap_buttons", swap), \
                mock.patch.object(anilist, "edit_markup_safe", mock.AsyncMock()) as edit_markup:
            _drive(anilist._close_progress_picker(cq, "Closed."))  # restore fails: nothing removed
            forget.assert_not_awaited()
            edit_markup.assert_not_awaited()
            self.assertEqual(swap.await_count, 1)
            _drive(anilist._close_progress_picker(cq, "Closed."))  # the retry restores the card
        forget.assert_awaited_once()
        swap.assert_awaited_with(cq, raw_rows=rows)

    @staticmethod
    def test_close_never_deletes_a_rich_card_when_picker_state_is_gone():
        from anibot.plugins import anilist_progress as anilist

        message = SimpleNamespace(delete=mock.AsyncMock(), chat=SimpleNamespace(id=-100), id=7)
        cq = SimpleNamespace(message=message)
        with _patch_anilist("_restore_card_picker", mock.AsyncMock(return_value=None)), \
                mock.patch.object(anilist.rich, "is_rich", return_value=True), \
                mock.patch.object(anilist.rich, "swap_buttons", mock.AsyncMock(return_value=None)) as swap, \
                mock.patch.object(anilist, "edit_markup_safe", mock.AsyncMock()) as edit_markup:
            _drive(anilist._close_progress_picker(cq, "Closed."))
        message.delete.assert_not_awaited()
        swap.assert_awaited_once_with(cq)
        edit_markup.assert_awaited_once_with(cq, None)

    def test_reverse_looks_up_adult_flag_by_id_when_trace_omits_it(self):
        from anibot.plugins import tracemoepy as tm

        lookup = mock.AsyncMock(return_value="True")
        with mock.patch.object(tm, "check_if_adult", lookup):
            self.assertTrue(_drive(tm._match_is_adult(21, None)))
            self.assertFalse(_drive(tm._match_is_adult(21, False)))
            self.assertFalse(_drive(tm._match_is_adult(None, None)))
        lookup.assert_awaited_once_with(21, fail_closed=True)

    def test_airing_and_section_banners_remember_adult_media(self):
        from anibot.utils.data_parser import _core

        _core.remember_adult_media(777001, True)
        self.addCleanup(_core.ADULT_MEDIA.pop, "777001", None)
        self.assertTrue(_core.is_adult_card_image("https://img.anili.st/media/777001"))
        _core.remember_adult_media(777001, False)
        self.assertFalse(_core.is_adult_card_image("https://img.anili.st/media/777001"))

    def test_raw_rows_round_trip_back_to_a_keyboard(self):
        from pyrogram.enums import ButtonStyle
        from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("Fav", callback_data="fav_1", style=ButtonStyle.PRIMARY),
             InlineKeyboardButton("Site", url="https://anilist.co/anime/1")],
            [InlineKeyboardButton("Next", callback_data="page_ANIME_k_2_True_5")],
        ])
        back = self.rich.raw_rows_to_markup(self.rich.markup_to_raw_rows(markup))
        rows = [[(b.text, b.callback_data, b.url) for b in row] for row in back.inline_keyboard]
        self.assertEqual(rows, [[("Fav", "fav_1", None), ("Site", None, "https://anilist.co/anime/1")],
                                [("Next", "page_ANIME_k_2_True_5", None)]])
        self.assertEqual(back.inline_keyboard[0][0].style, ButtonStyle.PRIMARY)

    def test_save_in_a_picker_refetches_once_and_keeps_the_cards_buttons(self):
        from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        from anibot.plugins import anilist_progress_card as anilist

        rows = self.rich.markup_to_raw_rows(
            InlineKeyboardMarkup([
                [InlineKeyboardButton("Add to Favs", callback_data="fav_MANGA_9_k_2_5"),
                 InlineKeyboardButton("Add to List", callback_data="lsadd_MANGA_9_k_2_5")],
                [InlineKeyboardButton("Next", callback_data="page_MANGA_k_2_True_5")],
            ])
        )
        cq = SimpleNamespace(from_user=SimpleNamespace(id=5), message=SimpleNamespace(chat=SimpleNamespace(id=-100)))
        meta = [9, True, 77, False, "False"]
        manga = mock.AsyncMock(return_value=("https://img.anili.st/media/9", ["fresh caption", False], meta))
        with _patch_anilist("_card_picker_state", mock.AsyncMock(return_value={"rows": rows})), \
                _patch_anilist("_resolve_auth_user", mock.AsyncMock(return_value=5)), \
                _patch_anilist("is_sfw_chat", mock.AsyncMock(return_value=False)), \
                _patch_anilist("get_manga", manga), \
                _patch_anilist("_edit_media_safe", mock.AsyncMock()) as edit:
            self.assertTrue(_drive(anilist._redraw_saved_card(cq, "MANGA", 9, 5)))
        manga.assert_awaited_once_with("", 1, auth=True, user=5, media_id=9)
        args, kwargs = edit.await_args
        self.assertEqual(args[1:], ("https://img.anili.st/media/9", "fresh caption"))
        keyboard = kwargs["reply_markup"].inline_keyboard
        # The list row follows the fresh entry (now listed: Update and Score), keeping key and page.
        self.assertEqual(
            [(b.text, b.callback_data) for b in keyboard[0]],
            [("Add to Favs", "fav_MANGA_9_k_2_5"), ("Update in List", "lsupdt_MANGA_9_77_k_2_5"),
             ("Progress", "progmenu_MANGA_9_5"), ("Score", "scoremenu_MANGA_9_5")],
        )
        self.assertEqual(keyboard[1][0].callback_data, "page_MANGA_k_2_True_5")
        with _patch_anilist("_card_picker_state", mock.AsyncMock(return_value=None)):
            self.assertFalse(_drive(anilist._redraw_saved_card(cq, "MANGA", 9, 5)))

    def test_save_in_a_picker_honours_filter_nsfw(self):
        from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        from anibot.plugins import anilist_progress_card as anilist

        rows = self.rich.markup_to_raw_rows(
            InlineKeyboardMarkup([[InlineKeyboardButton("Add to Favs", callback_data="fav_MANGA_9_5")]])
        )
        cq = SimpleNamespace(from_user=SimpleNamespace(id=5), message=SimpleNamespace(chat=SimpleNamespace(id=-100)))
        manga = mock.AsyncMock(return_value=("pic", ["adult caption", False], [9, True, 77, False, "True"]))
        with _patch_anilist("_card_picker_state", mock.AsyncMock(return_value={"rows": rows})), \
                _patch_anilist("_resolve_auth_user", mock.AsyncMock(return_value=5)), \
                _patch_anilist("is_sfw_chat", mock.AsyncMock(return_value=True)), \
                _patch_anilist("get_manga", manga), \
                _patch_anilist("_edit_media_safe", mock.AsyncMock()) as edit:
            self.assertTrue(_drive(anilist._redraw_saved_card(cq, "MANGA", 9, 5)))
        self.assertIn("18+", edit.await_args.args[2])
        self.assertNotIn("reply_markup", edit.await_args.kwargs)

    def test_rich_trim_never_splits_a_spoiler(self):
        from anibot.plugins import anilist_info as anilist

        text, _ = anilist._fit_info_text("A" * 3300 + "~!" + "S" * 400 + "!~", "ANI", "1", "desc", rich_card=True)
        self.assertEqual(text, "A" * 3300 + "...")

    def test_md_to_html_converts_bot_markdown_and_escapes_the_rest(self):
        html_out = self.rich.md_to_html("**Bold** __it__ `a<b` [x & y](https://e.com/?a=1&b=2) <tag>")
        self.assertEqual(
            html_out,
            '<b>Bold</b> <i>it</i> <code>a&lt;b</code> '
            '<a href="https://e.com/?a=1&amp;b=2">x &amp; y</a> &lt;tag&gt;',
        )

    def test_listing_to_rich_builds_heading_list_and_footer(self):
        html_out = self.rich.listing_to_rich("Top animes:\n\n⚬ `One`\n⚬ `Two`\n\nTotal available animes: `2`")
        self.assertEqual(
            html_out,
            "<h3>Top animes</h3><ul><li><code>One</code></li><li><code>Two</code></li></ul>"
            "<footer>Total available animes: <code>2</code></footer>",
        )
        numbered = self.rich.listing_to_rich("Watch order:\n\n3. `A`\n4. `B`\n")
        self.assertIn('<ol start="3"><li><code>A</code></li><li><code>B</code></li></ol>', numbered)

    def test_reply_rich_falls_back_to_plain_text_when_refused(self):
        rpc_error = sys.modules["pyrogram.errors"].RPCError
        message = SimpleNamespace(
            reply_rich=mock.AsyncMock(side_effect=rpc_error()),
            reply_text=mock.AsyncMock(return_value="plain"),
        )
        sent = _drive(self.rich.reply_rich(message, ["<b>a</b>", "<b>b</b>"], "fallback"))
        self.assertEqual(sent, "plain")
        self.assertEqual(message.reply_rich.await_count, 2)  # every layout was tried first
        self.assertEqual(message.reply_text.await_args.args[0], "fallback")

    def test_rich_messages_can_be_switched_off(self):
        message = SimpleNamespace(reply_rich=mock.AsyncMock(), reply_text=mock.AsyncMock())
        with mock.patch.object(self.rich, "RICH_ENABLED", False):
            _drive(self.rich.reply_rich(message, "<b>a</b>", "fallback"))
        message.reply_rich.assert_not_awaited()
        message.reply_text.assert_awaited_once()

    def test_first_photo_file_id_searches_nested_blocks(self):
        photo_block = SimpleNamespace(photo=SimpleNamespace(file_id="FID"))
        details = SimpleNamespace(blocks=[photo_block])
        sent = SimpleNamespace(rich_message=SimpleNamespace(blocks=[SimpleNamespace(), details]))
        self.assertEqual(self.rich.first_photo_file_id(sent), "FID")
        self.assertIsNone(self.rich.first_photo_file_id(SimpleNamespace(rich_message=None)))

    def test_help_topic_becomes_heading_and_command_table(self):
        from anibot.plugins import bot_help

        html_out = bot_help._help_rich_html("**Other tools**\n\n/quote - A random quote.\n/watch `<anime>` - Watch order.\n\nA note.")
        self.assertTrue(html_out.startswith("<h3>Other tools</h3><table"))
        self.assertIn("<tr><td>/quote</td><td>A random quote.</td></tr>", html_out)
        self.assertIn("<tr><td>/watch <code>&lt;anime&gt;</code></td><td>Watch order.</td></tr>", html_out)
        self.assertTrue(html_out.endswith("<p>A note.</p>"))

    def test_trace_layout_has_preview_table_and_collapsible_frame(self):
        from anibot.plugins import tracemoepy as tm

        entry = {
            "anilist": {"id": 21, "title": {"english": "One Piece", "native": "ワンピース"}},
            "similarity": 0.9312, "episode": 5, "from": 723.4, "to": 728.1,
            "video": "https://api.trace.moe/video/21?t=1&now=2",
        }
        with mock.patch.object(tm, "BOT_NAME", "@bot"):
            with_video, without_video = tm._trace_rich_layouts(
                entry, is_nsfw_blocked=False, page_idx=0, total_results=3,
                frame_idx=1, total_frames=4, has_frame=True,
            )
        self.assertTrue(with_video.startswith('<video src="https://api.trace.moe/video/21?t=1&amp;now=2"></video>'))
        self.assertTrue(without_video.startswith(f'<img src="{tm.failed_pic}"/>'))
        self.assertIn('<a href="https://t.me/bot?start=anime_21">21</a>', with_video)
        self.assertIn("<td>12:03 – 12:08</td>", with_video)
        self.assertIn("<td>93.12%</td>", with_video)
        self.assertIn(
            '<details><summary>Searched frame · 2nd of 4</summary><img src="tg://photo?id=searched_frame"/></details>',
            with_video,
        )
        self.assertIn("<footer>Match 1 of 3 · trace.moe</footer>", with_video)

        blocked = tm._trace_rich_layouts(
            entry, is_nsfw_blocked=True, page_idx=0, total_results=3,
            frame_idx=0, total_frames=1, has_frame=True,
        )
        self.assertEqual(len(blocked), 1)
        self.assertNotIn("searched_frame", blocked[0])
        self.assertNotIn("One Piece", blocked[0])

    def test_trace_frame_media_only_for_uploaded_frames(self):
        from anibot.plugins import tracemoepy as tm

        self.assertIsNone(tm._frame_media(None, 0))
        self.assertIsNone(tm._frame_media(["a", None], 1))
        media = tm._frame_media(["a", "b"], 1)
        self.assertEqual(media[0].id, "searched_frame")
        self.assertEqual(media[0].media.media, "b")

    def test_archive_page_becomes_a_table(self):
        from anibot.plugins import anilist_archive as anilist

        text = (
            "**Archive: Spring 2020** (Page 1/5, Total: 50)\n"
            "1. [Kaguya-sama](https://t.me/bot?start=anime_1) — `TV` | `12 eps` | ⭐ `85%`\n"
            "2. [Tower of God](https://t.me/bot?start=anime_2) — `TV` | `? eps` | ⭐ `N/A`"
        )
        html_out = anilist._archive_rich_html(text)
        self.assertTrue(html_out.startswith("<h3>🗂 Archive: Spring 2020</h3><table"))
        self.assertIn('<td align="center">TV</td><td align="right">12</td><td align="right">85%</td>', html_out)
        self.assertIn("<footer>Page 1/5, Total: 50</footer>", html_out)
        self.assertIsNone(anilist._archive_rich_html("**Archive: X** (p)\nnot a row"))

    def test_tags_are_grouped_by_category_in_collapsible_sections(self):
        from anibot.utils import data_parser as dp

        taxonomy = {"data": {
            "GenreCollection": ["Action", "Comedy"],
            "MediaTagCollection": [
                {"name": "Magic", "category": "Theme-Fantasy", "isAdult": False},
                {"name": "Isekai", "category": "Theme-Fantasy", "isAdult": False},
                {"name": "Robots", "category": "Cast-Traits", "isAdult": False},
                {"name": "Nudity", "category": "Sexual Content", "isAdult": True},
            ],
        }}
        with _patch_dp("get_taxonomy_response", mock.AsyncMock(return_value=taxonomy)):
            tags = _drive(dp.get_taxonomy_rich("tags"))
            adult = _drive(dp.get_taxonomy_rich("tags", want_nsfw=True))
            genres = _drive(dp.get_taxonomy_rich("genres"))
        self.assertIn("<h3>🏷 AniList tags (3)</h3>", tags)
        self.assertIn(
            "<details><summary><b>Theme</b> · 2</summary><p><b>Fantasy</b>: "
            "<code>Isekai</code>, <code>Magic</code></p></details>",
            tags,
        )
        self.assertNotIn("Nudity", tags)
        self.assertIn("Nudity", adult)
        self.assertIn("<td><code>Action</code></td><td><code>Comedy</code></td>", genres)

    def test_inline_cards_are_rich_with_plain_fallback_kept(self):
        from anibot.plugins import anilist_inline

        item = {
            "id": 154587, "idMal": 52991, "title": {"romaji": "Sousou no Frieren", "english": "Frieren"},
            "format": "TV", "status": "FINISHED", "averageScore": 90, "episodes": 28,
            "genres": ["Adventure", "Drama"], "description": "An elf <br>mage.", "siteUrl": "https://anilist.co/anime/154587",
        }
        article = anilist_inline._media_inline_article(item, "ANIME", "bot")
        content = article.input_message_content
        self.assertIsInstance(content, anilist_inline.InputRichMessageContent)
        rich_html = content.rich_message.html
        self.assertTrue(rich_html.startswith('<img src="https://img.anili.st/media/154587"/><h3>'))
        self.assertIn("<tr><td><b>MAL ID</b></td><td><code>52991</code></td></tr>", rich_html)
        self.assertIn("<details><summary><b>Synopsis</b></summary><p>An elf <br>mage.</p></details>", rich_html)
        self.assertIn("Frieren", article.plain_fallback[0].message_text)

        with mock.patch.object(self.rich, "RICH_ENABLED", False):
            plain_article = anilist_inline._media_inline_article(item, "ANIME", "bot")
        self.assertNotIsInstance(plain_article.input_message_content, anilist_inline.InputRichMessageContent)
        self.assertFalse(hasattr(plain_article, "plain_fallback"))

    def test_inline_answer_retries_with_plain_fallback(self):
        from anibot.plugins import anilist_inline

        keyboard = SimpleNamespace(name="keyboard")
        plain_keyboard = SimpleNamespace(name="plain_keyboard")
        rich = SimpleNamespace(name="rich")
        plain = SimpleNamespace(name="plain")
        # No plain keyboard: the original one is kept. With one: it replaces the original.
        kept = SimpleNamespace(input_message_content=rich, reply_markup=keyboard, plain_fallback=(plain, None))
        swapped = SimpleNamespace(input_message_content=rich, reply_markup=None, plain_fallback=(plain, plain_keyboard))
        sent = []

        async def answer(results, cache_time, is_personal):
            # Capture at call time: the retry mutates the same article objects.
            sent.append(([(a.input_message_content, a.reply_markup) for a in results], cache_time, is_personal))
            if len(sent) == 1:
                raise anilist_inline.RPCError()

        query = SimpleNamespace(answer=answer)
        _drive(anilist_inline._answer_inline(query, [kept, swapped], 0, True))
        self.assertEqual(sent, [
            ([(rich, keyboard), (rich, None)], 0, True),
            ([(plain, keyboard), (plain, plain_keyboard)], 0, True),
        ])

    def test_user_stats_become_one_table_per_section(self):
        from anibot.plugins import anilist_inline

        html_out = anilist_inline._stats_md_to_rich(
            "\n**Anime Stats**:\n\nTotal Anime Watched: `12`\n\n**Manga Stats**:\n\nTotal Manga Read: `3`\n"
        )
        self.assertEqual(html_out.count("<table"), 2)
        self.assertIn("<caption>Anime Stats</caption>", html_out)
        self.assertIn("<tr><td><b>Total Manga Read</b></td><td>3</td></tr>", html_out)

    def test_sauce_layout_has_thumbnail_then_text_only_fallback(self):
        from anibot.plugins import saucenao

        payload = {
            "header": {"short_remaining": 3, "long_remaining": 90},
            "results": [{
                "header": {"similarity": "40.5", "index_name": "Pixiv", "thumbnail": "https://img/x.jpg"},
                "data": {"title": "Art", "member_name": "Painter"},
            }],
        }
        with_thumb, text_only = saucenao._sauce_rich_layouts(payload, 0)
        self.assertTrue(with_thumb.startswith('<img src="https://img/x.jpg"/><h3>Art</h3>'))
        self.assertIn("Low confidence match", text_only)
        self.assertIn("<tr><td><b>Author</b></td><td>Painter</td></tr>", text_only)
        self.assertIn("Match 1 of 1 · SauceNAO quota 3/30s, 90/24h", text_only)

    def test_sauce_frames_buttons_callbacks_and_frame_block(self):
        from anibot.plugins import saucenao

        payload = {"header": {}, "results": [
            {"header": {"similarity": "90"}, "data": {"title": "A"}},
            {"header": {"similarity": "80"}, "data": {"title": "B"}},
        ]}
        _, _, markup = saucenao._format_sauce_result(payload, 0, "abc", 42, 1, 3)
        datas = [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertEqual(datas, ["sauce_1_1_abc_42", "sauce_0_0_abc_42", "sauce_0_2_abc_42"])
        self.assertEqual(saucenao._parse_sauce_callback("sauce_1_abc_42"), ("1", "0", "abc", "42"))
        self.assertEqual(saucenao._parse_sauce_callback("sauce_1_2_abc_42"), ("1", "2", "abc", "42"))
        self.assertEqual(saucenao._pick_sauce_frames(list("abcdef")), ["a", "c", "f"])
        self.assertEqual(saucenao._pick_sauce_frames(["a", "b"]), ["a", "b"])
        (layout,) = saucenao._sauce_rich_layouts(payload, 0, frame=1, total_frames=3, has_frame=True)
        self.assertIn("<details><summary>Searched frame · 2nd of 3</summary>", layout)
        self.assertIn('<img src="tg://photo?id=searched_frame"/>', layout)
        (single,) = saucenao._sauce_rich_layouts(payload, 0, has_frame=True)
        self.assertIn("<summary>Searched image</summary>", single)

    def test_sauce_reads_frames_only_from_the_download_dir(self):
        from anibot.plugins import saucenao

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "downloads")
            root.mkdir()
            Path(root, "frame.jpg").write_bytes(b"img")
            Path(tmp, "secret.txt").write_bytes(b"nope")
            with mock.patch.object(saucenao, "DOWN_PATH", str(root) + os.sep):
                self.assertEqual(saucenao._read_file_bytes(str(Path(root, "frame.jpg"))), b"img")
                for bad in (Path(tmp, "secret.txt"), Path(root, "..", "secret.txt")):
                    with self.assertRaises(ValueError):
                        saucenao._read_file_bytes(str(bad))

    def test_top_and_browse_titles_link_to_the_bot(self):
        from anibot.utils.data_parser import _core

        with mock.patch.object(_core, "_bot_username", return_value="anibot"):
            self.assertEqual(
                _core._linked_title_md({"id": 5, "title": {"romaji": "A [B]"}}),
                "[A (B)](https://t.me/anibot?start=anime_5)",
            )
        self.assertEqual(_core._linked_title_md({"title": {"romaji": "C"}}), "`C`")
        html_out = self.rich.listing_to_rich("Top animes:\n\n⚬ [A](https://t.me/b?start=anime_5)")
        self.assertIn('<li><a href="https://t.me/b?start=anime_5">A</a></li>', html_out)

    def test_card_layouts_turn_a_caption_into_heading_tables_lists_and_links(self):
        caption = (
            "🇯🇵 **Frieren** (__Sousou__)\n\n**ID | MAL ID:** `1` | `2`\n➤ **Score:** `91%` 🌟\n\n"
            "🎬 <a href='https://youtu.be/x'>Trailer</a>\n📖 <a href=\"https://t.me/b\">Synopsis</a>\n\n"
            "**Prequel:** `A & B`\nPlain ||secret|| text"
        )
        with_pic, fallback_pic, text_only = _drive(
            self.rich.card_layouts("https://img/x.jpg", caption, fallback_photo="https://f/x.jpg")
        )
        self.assertTrue(with_pic.startswith('<img src="https://img/x.jpg"/><h3>🇯🇵 Frieren (<i>Sousou</i>)</h3>'))
        self.assertTrue(fallback_pic.startswith('<img src="https://f/x.jpg"/>'))
        self.assertIn("<tr><td><b>ID | MAL ID</b></td><td>1 | 2</td></tr>", text_only)
        self.assertIn("<tr><td><b>Score</b></td><td>91% 🌟</td></tr>", text_only)
        self.assertIn(
            '<p>🎬 <a href="https://youtu.be/x">Trailer</a> · 📖 <a href="https://t.me/b">Synopsis</a></p>',
            text_only,
        )
        self.assertIn("<td>A &amp; B</td>", text_only)
        self.assertIn("<p>Plain <tg-spoiler>secret</tg-spoiler> text</p>", text_only)

        stats = _drive(self.rich.card_layouts(None, "\n**Anime Stats**:\n\nTotal Anime Watched: `3`\n\n**Manga Stats**:\n\nRead: `2`"))
        self.assertEqual(
            stats,
            [("<h3>Anime Stats</h3><table bordered compact><tr><td><b>Total Anime Watched</b></td><td>3</td></tr></table>"
             "<h4>Manga Stats</h4><table bordered compact><tr><td><b>Read</b></td><td>2</td></tr></table>")],
        )
        activity = _drive(self.rich.card_layouts(None, "⚬ Watched 3 of [F](https://a)\n⚬ Completed **X**"))
        self.assertEqual(activity, ['<ul><li>Watched 3 of <a href="https://a">F</a></li><li>Completed <b>X</b></li></ul>'])
        with mock.patch.object(self.rich, "RICH_ENABLED", False):
            self.assertEqual(_drive(self.rich.card_layouts(None, "x")), [])

    def test_photo_card_reply_goes_rich_then_falls_back_to_photo(self):
        from anibot.plugins import anilist

        message = mock.MagicMock()
        sent = object()
        with mock.patch.object(anilist.rich, "try_reply_rich", mock.AsyncMock(return_value=sent)) as rich_reply:
            self.assertIs(_drive(anilist._reply_photo_safe(message, "https://img/x.jpg", "**T**\n\n**A:** `b`")), sent)
        layouts = rich_reply.await_args.args[1]
        self.assertTrue(layouts[0].startswith('<img src="https://img/x.jpg"/><h3>T</h3>'))
        message.reply_photo = mock.AsyncMock(return_value="photo")
        with mock.patch.object(anilist.rich, "try_reply_rich", mock.AsyncMock(return_value=None)):
            self.assertEqual(_drive(anilist._reply_photo_safe(message, "https://img/x.jpg", "x" * 2000)), "photo")
        self.assertEqual(len(message.reply_photo.await_args.kwargs["caption"]), 1024)

    def test_description_deeplink_sends_one_rich_card_with_tap_to_reveal_spoilers(self):
        from anibot.plugins import bot

        client, message = mock.MagicMock(), mock.MagicMock()
        client.send_message = mock.AsyncMock()
        message.reply_rich = mock.AsyncMock(return_value=object())
        info = ("https://img/c.jpg", "<b>Description</b>:\n\nIntro ~!twist!~ end")
        with mock.patch.object(bot, "get_additional_info", mock.AsyncMock(return_value=info)):
            _drive(bot._handle_start_deeplink(client, message, 7, "des_CHAR_9"))
        sent_html = message.reply_rich.await_args.args[0].html
        self.assertTrue(sent_html.startswith('<img src="https://img/c.jpg"/><h3>Description</h3>'))
        self.assertIn("<p>Intro <tg-spoiler>twist</tg-spoiler> end</p>", sent_html)
        client.send_message.assert_not_awaited()

    def test_card_layouts_give_multiline_and_long_values_their_own_section(self):
        caption = "**T**\n\n➤ **ID:** `1`\n\n**Description**: `• Bonus\n• Test & more`\n\n[More](https://a)"
        (html_out,) = _drive(self.rich.card_layouts(None, caption))
        self.assertIn("<tr><td><b>ID</b></td><td>1</td></tr></table>", html_out)
        self.assertIn("<h4>Description</h4><p>• Bonus<br>• Test &amp; more</p>", html_out)
        self.assertNotIn("<ul>", html_out)
        long_caption = "**T**\n\n**Bio:** " + "word " * 40
        (long_html,) = _drive(self.rich.card_layouts(None, long_caption))
        self.assertIn("<h4>Bio</h4><p>word word", long_html)

    def test_anime_card_gets_collapsible_external_links_with_two_subsections(self):
        from anibot.plugins import anilist
        from anibot.utils.data_parser import _core

        media = {
            "id": 5, "idMal": 9, "siteUrl": "https://anilist.co/anime/5",
            "externalLinks": [
                {"site": "Crunchyroll", "url": "https://cr/x", "type": "STREAMING", "language": "Japanese"},
                {"site": "Old", "url": "https://old/x", "type": "STREAMING", "isDisabled": True},
                {"site": "Twitter", "url": "https://x.com/a", "type": "SOCIAL"},
            ],
        }
        _core.store_card_extras(media, "anime")
        extras = _core.card_extras_for("https://img.anili.st/media/5")
        self.assertTrue(extras.startswith("<details><summary><b>🔗 External links</b> · 4</summary>"))
        self.assertIn('<h4>📺 Where to watch</h4>', extras)
        self.assertIn(
            '<tg-button-row align="left"><tg-button type="url" url="https://cr/x">Crunchyroll · Japanese</tg-button>'
            "</tg-button-row>",
            extras,
        )
        self.assertNotIn("old/x", extras)
        self.assertIn('<h4>🌐 Other links</h4>', extras)
        self.assertIn('<a href="https://myanimelist.net/anime/9">MyAnimeList</a>', extras)
        self.assertIn("<td>Social</td>", extras)
        self.assertIsNone(_core.card_extras_for("https://example.com/5"))
        _core.store_card_extras({"id": 6, "idMal": 1, "externalLinks": []}, "manga")
        self.assertIsNone(_core.card_extras_for("https://img.anili.st/media/6"))

        message = mock.MagicMock()
        caption = "**T**\n\n📺 <a href='https://t.me/b?start=watchlinks_5'>Where to watch</a>\n🔗 <a href='https://a'>Site</a>"
        with mock.patch.object(anilist.rich, "try_reply_rich", mock.AsyncMock(return_value=object())) as reply:
            _drive(anilist._reply_photo_safe(message, "https://img.anili.st/media/5", caption))
        layout = reply.await_args.args[1][0]
        self.assertNotIn("watchlinks_5", layout)
        self.assertTrue(layout.endswith(extras))

    def test_keyboards_move_inside_rich_messages(self):
        from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

        markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("Prev & back", callback_data="page_1_x"), InlineKeyboardButton("Site", url="https://a/?b=1&c=2")],
            [InlineKeyboardButton("App", web_app=WebAppInfo(url="https://app"))],
            [InlineKeyboardButton("Search", switch_inline_query_current_chat="anime ")],
        ])
        html_out = self.rich.markup_to_html(markup)
        self.assertEqual(
            html_out,
            '<tg-button-row align="center"><tg-button type="callback_data" data="page_1_x">Prev &amp; back</tg-button>'
            '<tg-button type="url" url="https://a/?b=1&amp;c=2">Site</tg-button></tg-button-row>'
            '<tg-button-row align="center"><tg-button type="web_app" url="https://app">App</tg-button></tg-button-row>'
            '<tg-button-row align="center"><tg-button type="switch_inline_query_current_chat" query="anime ">'
            "Search</tg-button></tg-button-row>",
        )
        self.assertEqual(self.rich.with_buttons(["<p>x</p>"], markup), (["<p>x</p>" + html_out], None))
        with mock.patch.object(self.rich, "RICH_BUTTONS", False):
            self.assertEqual(self.rich.with_buttons(["<p>x</p>"], markup), (["<p>x</p>"], markup))
        self.assertIsNone(self.rich.markup_to_html(None))

        message = mock.MagicMock()
        message.reply_rich = mock.AsyncMock(return_value=object())
        _drive(self.rich.try_reply_rich(message, "<p>x</p>", reply_markup=markup))
        self.assertIsNone(message.reply_rich.await_args.kwargs["reply_markup"])
        self.assertTrue(message.reply_rich.await_args.args[0].html.endswith("</tg-button-row>"))

    def test_list_status_picker_opens_inside_a_rich_card_else_redraws(self):
        from pyrogram import raw

        from anibot.plugins import anilist_common, anilist_list, anilist_progress

        for helper_name in ("cache_delete", "cache_get", "cache_set"):
            patcher = mock.patch.object(anilist_common, helper_name, mock.AsyncMock(return_value=None))
            patcher.start()
            self.addCleanup(patcher.stop)
        own_row = raw.types.PageBlockButtonRow(buttons=[])

        cq = mock.MagicMock()
        cq.data = "lsadd_ANIME_101_123"
        cq.answer = mock.AsyncMock()
        cq.message.rich_message = object()
        cq.message.chat.id, cq.message.id = -5, 77
        anilist_common._CARD_PICKERS.clear()
        with mock.patch.object(anilist_list.rich, "swap_buttons", mock.AsyncMock(return_value=[own_row])) as swap, \
                _patch_anilist("_fetch_media_result", mock.AsyncMock()) as fetch:
            _drive(anilist_list.list_update_anilist_btn.__wrapped__(None, cq))
        fetch.assert_not_awaited()
        rows = swap.await_args.args[1].inline_keyboard
        self.assertEqual(rows[0][0].text, "Pick a list status")
        self.assertIsNotNone(rows[0][0].disabled)
        self.assertTrue(rows[1][0].callback_data.startswith("lsas_"))
        self.assertEqual(rows[-1][0].callback_data, "progclose_123")
        self.assertEqual(anilist_common._CARD_PICKERS[(-5, 77)], {"rows": [own_row]})
        stored = anilist_common.cache_set.await_args.args[1]
        self.assertEqual([row.write() for row in anilist_list.rich.rows_from_bytes(stored["rows"])], [own_row.write()])

        # Close puts the card's own button rows back.
        cq.data = "progclose_123"
        with mock.patch.object(anilist_progress.rich, "swap_buttons", mock.AsyncMock(return_value=[])) as swap:
            _drive(anilist_progress.progress_btn_cb.__wrapped__(None, cq))
        self.assertEqual(swap.await_args.kwargs["raw_rows"], [own_row])
        self.assertNotIn((-5, 77), anilist_common._CARD_PICKERS)

        cq.data = "lsadd_ANIME_101_123"
        with mock.patch.object(anilist_list.rich, "swap_buttons", mock.AsyncMock(return_value=None)), \
                _patch_anilist("_fetch_media_result", mock.AsyncMock(return_value=("u", "c"))) as fetch, \
                _patch_anilist("_resolve_auth_user", mock.AsyncMock(return_value=9)), \
                _patch_anilist("_refresh_media_message", mock.AsyncMock()) as refresh:
            _drive(anilist_list.list_update_anilist_btn.__wrapped__(None, cq))
        fetch.assert_awaited_once_with("ANIME", 101, None, None, 9, 123)
        self.assertTrue(refresh.await_args.kwargs["buttons"].inline_keyboard[0][0].callback_data.startswith("lsas_"))

    def test_progress_picker_steps_inside_the_card_without_fetching(self):
        from pyrogram import raw

        from anibot.plugins import anilist_common
        from anibot.plugins import anilist_progress as anilist

        for helper_name in ("cache_delete", "cache_get", "cache_set"):
            patcher = mock.patch.object(anilist_common, helper_name, mock.AsyncMock(return_value=None))
            patcher.start()
            self.addCleanup(patcher.stop)
        own_row = raw.types.PageBlockButtonRow(buttons=[])

        cq = mock.MagicMock()
        cq.answer = mock.AsyncMock()
        cq.message.rich_message = object()
        cq.message.chat.id, cq.message.id = -5, 78
        anilist_common._CARD_PICKERS.clear()
        info = {"type": "ANIME", "progress": 10, "total": None, "aired": 10, "title": "T", "status": "CURRENT"}
        anilist_common._CARD_PICKERS[(-5, 78)] = {"rows": [own_row], "info": info}
        cq.data = "prog_ANIME_5_11_123"
        with mock.patch.object(anilist.rich, "swap_buttons", mock.AsyncMock(return_value=[])) as swap, \
                mock.patch.object(anilist, "get_media_progress", mock.AsyncMock()) as fetch:
            _drive(anilist.progress_btn_cb.__wrapped__(None, cq))
        fetch.assert_not_awaited()
        self.assertEqual(swap.await_args.args[1].inline_keyboard[0][0].text, "Episodes: 10 / ? (10 aired)")
        cq.answer.assert_awaited_with("Pending: 10")  # capped at the aired count
        self.assertEqual(anilist_common._CARD_PICKERS[(-5, 78)]["rows"], [own_row])

    def test_swap_buttons_sends_the_message_blocks_back_with_new_rows(self):
        from pyrogram import raw
        from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        text_block = raw.types.PageBlockParagraph(text=raw.types.TextPlain(text="hi"))
        old_row = raw.types.PageBlockButtonRow(buttons=[])
        photo = raw.types.Photo(id=1, access_hash=2, file_reference=b"r", date=0, sizes=[], dc_id=1)
        fresh = mock.MagicMock()
        fresh.raw.rich_message = raw.types.RichMessage(blocks=[text_block, old_row], photos=[photo], documents=[])
        client = mock.MagicMock()
        client.get_messages = mock.AsyncMock(return_value=fresh)
        client.resolve_peer = mock.AsyncMock(return_value="peer")
        client.invoke = mock.AsyncMock()
        cq = mock.MagicMock()
        cq.message._client = client
        cq.message.rich_message = object()
        cq.message.chat.id, cq.message.id = -5, 9
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("Go", callback_data="x_1")]])
        removed = _drive(self.rich.swap_buttons(cq, markup))
        self.assertEqual(removed, [old_row])
        sent = client.invoke.await_args.args[0]
        self.assertEqual(sent.id, 9)
        blocks = sent.rich_message.blocks
        self.assertIs(blocks[0], text_block)
        self.assertEqual(blocks[1].buttons[0].type.data, b"x_1")
        self.assertEqual(sent.rich_message.photos[0].id, 1)
        cq.message.rich_message = None
        self.assertIsNone(_drive(self.rich.swap_buttons(cq, markup)))


if __name__ == "__main__":
    unittest.main()
