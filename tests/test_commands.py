"""Offline tests for bot, owner and process handlers that the core suite leaves uncovered."""

import inspect
import unittest
from types import SimpleNamespace
from unittest import mock

from test_core import async_test  # installs the offline dependency stubs first


class TestBotCommands(unittest.TestCase):
    def setUp(self):
        from anibot.plugins import bot, bot_groups, bot_maintenance

        self.bot = bot
        self.bot_groups = bot_groups
        self.bot_maintenance = bot_maintenance
        self.message = mock.MagicMock()
        self.message.reply_text = mock.AsyncMock()
        self.message.reply_to_message = None

    @async_test
    async def test_eval_reports_output_errors_and_long_results(self):
        eval_ = inspect.unwrap(self.bot_maintenance.eval_)
        status = mock.MagicMock(delete=mock.AsyncMock())
        cases = [
            ("print('UwU')", "UwU"),
            ("import sys\nprint('warn', file=sys.stderr)\nprint('out')", "warn"),
            ("raise ValueError('nope')", "ValueError: nope"),
            ("x = 1", "Success"),
        ]
        for code, expected in cases:
            with self.subTest(code=code):
                self.message.text = f"/eval {code}"
                self.message.reply_text = mock.AsyncMock(side_effect=[status, None])
                await eval_(None, self.message)
                html_out = self.message.reply_text.await_args.args[0]
                self.assertIn(expected, html_out.split("<b>OUTPUT</b>")[1])
        self.message.text = "/eval print('x' * 5000)"
        self.message.reply_text = mock.AsyncMock(return_value=status)
        self.message.reply_document = mock.AsyncMock()
        await eval_(None, self.message)
        self.assertEqual(self.message.reply_document.await_args.kwargs["document"].name, "eval.txt")
        self.message.text = "/eval   "
        self.message.reply_text = mock.AsyncMock()
        await eval_(None, self.message)
        self.message.reply_text.assert_awaited_once_with("Usage: `/eval print('UwU')`")

    @async_test
    async def test_start_in_private_and_in_groups(self):
        from pyrogram.enums import ChatType

        start = inspect.unwrap(self.bot.start_)
        client = mock.MagicMock(me=SimpleNamespace(first_name="Ani"))
        users, groups = mock.AsyncMock(), mock.AsyncMock()
        users.find_one.return_value = None
        groups.find_one.return_value = None
        self.message.from_user.id = 7
        self.message.chat = SimpleNamespace(id=7, type=ChatType.PRIVATE)
        with (
            mock.patch.object(self.bot, "USERS", users),
            mock.patch.object(self.bot, "GROUPS", groups),
            mock.patch.object(self.bot, "OWNER", set()),
            mock.patch.object(self.bot, "clog", mock.AsyncMock()),
            mock.patch.object(self.bot, "_handle_start_deeplink", mock.AsyncMock(side_effect=[True, False])) as deep,
        ):
            self.message.text = "/start help extra"
            await start(client, self.message)
            deep.assert_awaited_once_with(client, self.message, 7, "help")
            self.message.reply_text.assert_not_awaited()
            users.insert_one.assert_awaited_once()

            self.message.text = "/start nothing"
            await start(client, self.message)
            self.assertIn("I'm Ani bot", self.message.reply_text.await_args.args[0])

            self.message.chat = SimpleNamespace(id=-100, type=ChatType.SUPERGROUP, title="G")
            await start(client, self.message)
            groups.insert_one.assert_awaited_once()
            self.message.reply_text.assert_awaited_with("Bot seems online!!!")

    @async_test
    async def test_enable_and_disable_commands(self):
        toggle = inspect.unwrap(self.bot_groups.toggle_command_cmd)
        disabled = mock.AsyncMock()
        sent = []

        async def reply_temp(_message, text):
            sent.append(text)

        cases = [
            ("/disable", None, "No command specified to be disabled!!!"),
            ("/enable   ", None, "No command specified to be enabled!!!"),
            ("/disable notacommand", None, None),
            ("/enable anime", None, "Command already enabled!!!"),
            ("/disable anime anime", None, "Command disabled!!!"),
        ]
        for text, doc, expected in cases:
            with self.subTest(text=text):
                sent.clear()
                self.message.text = text
                self.message.reply_text = mock.AsyncMock()
                disabled.find_one.return_value = doc
                disabled.insert_one.reset_mock()
                with (
                    mock.patch.object(self.bot_groups, "_is_chat_admin", mock.AsyncMock(return_value=True)),
                    mock.patch.object(self.bot_groups, "DISABLED_CMDS", disabled),
                    mock.patch.object(self.bot_groups, "reply_temp", reply_temp),
                ):
                    await toggle(None, self.message)
                if expected is None:
                    self.message.reply_text.assert_awaited_once_with("Hee, is that a command?!")
                else:
                    self.assertEqual(sent, [expected])
        disabled.insert_one.assert_awaited_once()
        self.assertEqual(disabled.insert_one.await_args.args[0]["cmd_list"], "anime")
        with (
            mock.patch.object(self.bot_groups, "_is_chat_admin", mock.AsyncMock(return_value=False)),
            mock.patch.object(self.bot_groups, "DISABLED_CMDS", disabled),
        ):
            disabled.find_one.reset_mock()
            await toggle(None, self.message)
        disabled.find_one.assert_not_awaited()


class TestTerminal(unittest.TestCase):
    def setUp(self):
        from anibot.plugins import bot_owner

        self.bo = bot_owner
        self.handler = inspect.unwrap(bot_owner.terminal)

    @staticmethod
    def _message(text):
        return SimpleNamespace(text=text, caption=None, reply_text=mock.AsyncMock())

    @async_test
    async def test_usage(self):
        for text, usage in (("/term", "term"), ("/termwait@bot   ", "termwait")):
            message = self._message(text)
            await self.handler(None, message)
            message.reply_text.assert_awaited_once_with(f"Usage: `/{usage} echo owo`")

    @async_test
    async def test_timeout_and_spawn_error(self):
        proc = mock.MagicMock(communicate=mock.MagicMock())
        for stopped, outcome in ((True, "was terminated"), (False, "may still be running")):
            message = self._message("/term sleep 999")
            with (
                mock.patch.object(self.bo.asyncio, "create_subprocess_shell", mock.AsyncMock(return_value=proc)),
                mock.patch.object(self.bo.asyncio, "wait_for", mock.AsyncMock(side_effect=TimeoutError)),
                mock.patch.object(self.bo, "_stop_process_group", mock.AsyncMock(return_value=stopped)),
            ):
                await self.handler(None, message)
            self.assertIn(outcome, message.reply_text.await_args.args[0])
        message = self._message("/term ls")
        with mock.patch.object(self.bo.asyncio, "create_subprocess_shell", mock.AsyncMock(side_effect=OSError("no sh"))):
            await self.handler(None, message)
        self.assertIn("OSError: no sh", message.reply_text.await_args.args[0])

    def test_live_process_check_without_proc(self):
        with mock.patch.object(self.bo, "Path") as path:
            path.return_value.glob.return_value = []
            for error, alive in ((None, True), (ProcessLookupError(), False), (PermissionError(), True)):
                with mock.patch.object(self.bo.os, "killpg", side_effect=error):
                    self.assertEqual(self.bo._group_has_live_process(123), alive)

    def test_live_process_check_reads_proc_stat(self):
        def stat(text):
            return SimpleNamespace(read_text=mock.MagicMock(return_value=text))

        broken = SimpleNamespace(read_text=mock.MagicMock(side_effect=OSError))
        cases = (
            ([stat("1 (sh) S 1 123 123"), broken], True),
            ([stat("1 (sh) Z 1 123 123"), stat("2 (a b) S 1 9 9")], False),
            ([stat("garbage")], False),
        )
        for stats, alive in cases:
            with mock.patch.object(self.bo, "Path") as path:
                path.return_value.glob.return_value = stats
                self.assertEqual(self.bo._group_has_live_process(123), alive)


class TestProcessLifecycle(unittest.TestCase):
    @async_test
    async def test_main_shuts_everything_down_even_when_steps_fail(self):
        import anibot.__main__ as entry

        runner = mock.MagicMock(cleanup=mock.AsyncMock(side_effect=RuntimeError("cleanup")))
        user = mock.MagicMock(stop=mock.AsyncMock(side_effect=ConnectionError()))
        with (
            mock.patch.object(entry, "init_db", mock.AsyncMock()),
            mock.patch.object(entry, "_start_oauth_server", mock.AsyncMock(return_value=runner)),
            mock.patch.object(entry.anibot, "start", mock.AsyncMock(), create=True),
            mock.patch.object(entry.anibot, "stop", mock.AsyncMock(side_effect=RuntimeError("stop")), create=True)
            as bot_stop,
            mock.patch.object(entry, "_start_user_client", mock.AsyncMock(return_value=user)),
            mock.patch.object(entry, "start_helper_scheduler"),
            mock.patch.object(entry, "start_livechart_scheduler"),
            mock.patch.object(entry, "stop_helper_scheduler") as stop_helper,
            mock.patch.object(entry, "stop_livechart_scheduler") as stop_feeds,
            mock.patch.object(entry, "idle", mock.AsyncMock(side_effect=KeyboardInterrupt)),
            mock.patch.object(entry, "close_session", mock.AsyncMock(side_effect=RuntimeError("http"))) as close,
            mock.patch.object(entry, "_close_db", side_effect=RuntimeError("db")) as close_db,
            self.assertLogs(entry.logger, "ERROR") as logs,
            self.assertRaises(KeyboardInterrupt),
        ):
            await entry.main()
        stop_helper.assert_called_once()
        stop_feeds.assert_called_once()
        runner.cleanup.assert_awaited_once()
        user.stop.assert_awaited_once()
        bot_stop.assert_awaited_once()
        close.assert_awaited_once()
        close_db.assert_called_once()
        self.assertEqual(len(logs.records), 4)  # the lost user connection is not an error

    @async_test
    async def test_main_skips_what_never_started(self):
        import anibot.__main__ as entry

        with (
            mock.patch.object(entry, "init_db", mock.AsyncMock(side_effect=RuntimeError("no db"))),
            mock.patch.object(entry.anibot, "stop", mock.AsyncMock(), create=True) as bot_stop,
            mock.patch.object(entry, "stop_helper_scheduler"),
            mock.patch.object(entry, "stop_livechart_scheduler"),
            mock.patch.object(entry, "close_session", mock.AsyncMock()),
            mock.patch.object(entry, "_close_db"),
            self.assertRaises(RuntimeError),
        ):
            await entry.main()
        bot_stop.assert_not_awaited()

    def test_restart_updates_requirements_and_closes_handles(self):
        from anibot.utils import misc

        handles = [SimpleNamespace(fd=1), SimpleNamespace(fd=7), SimpleNamespace(fd=8), SimpleNamespace()]
        proc = mock.MagicMock()
        proc.open_files.return_value = handles[:2]
        proc.net_connections.side_effect = misc.psutil.Error()
        with (
            mock.patch.object(misc.subprocess, "run") as run,
            mock.patch.object(misc.psutil, "Process", return_value=proc),
            mock.patch.object(misc.os, "close", side_effect=OSError) as close,
            mock.patch.object(misc.os, "execl") as execl,
        ):
            misc.restart_anibot(update_req=True)
        self.assertEqual(run.call_count, 2)
        close.assert_called_once_with(7)
        self.assertEqual(execl.call_args.args[-2:], ("-m", "anibot"))
        with mock.patch.object(misc.os, "kill") as kill, mock.patch.object(misc.os, "execl") as execl:
            misc.restart_anibot(hard=True)
        kill.assert_called_once()
        execl.assert_not_called()


class _JsonResponse:
    def __init__(self, status=200, body=None, error=None):
        self.status = status
        self._body = body
        self._error = error

    async def json(self, content_type=None):
        if self._error:
            raise self._error
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class TestAnimeQuotes(unittest.TestCase):
    @async_test
    async def test_fetch_quote_shapes(self):
        from anibot.plugins import animequotes

        good = {"data": {"content": " Hi ", "character": {"name": "Rin"}, "anime": {"name": None}}}
        cases = [
            (_JsonResponse(body=good), {"quote": "Hi", "character": "Rin", "anime": "Unknown"}),
            (_JsonResponse(body={"data": {"content": "x", "character": "?", "anime": {"name": "A"}}}),
             {"quote": "x", "character": "Unknown", "anime": "A"}),
            (_JsonResponse(status=429), None),
            (_JsonResponse(error=ValueError()), None),
            (_JsonResponse(body=["not", "a", "dict"]), None),
            (_JsonResponse(body={"data": "nope"}), None),
            (_JsonResponse(body={"data": {"content": "  "}}), None),
        ]
        for response, expected in cases:
            session = SimpleNamespace(get=mock.MagicMock(return_value=response))
            with self.subTest(expected=expected), \
                    mock.patch.object(animequotes, "get_session", mock.AsyncMock(return_value=session)):
                self.assertEqual(await animequotes._fetch_quote(), expected)


class TestProgressAndInitData(unittest.TestCase):
    def test_progress_status_transitions(self):
        from anibot.utils.data_parser import users

        cases = [
            ((None, 12, 0), "CURRENT"),
            (("PLANNING", 12, 0), "PLANNING"),
            (("PLANNING", 12, 3), "CURRENT"),
            (("PAUSED", 12, 3), "PAUSED"),
            (("CURRENT", 12, 12), "COMPLETED"),
            (("CURRENT", 0, 5), "CURRENT"),
            (("REPEATING", None, 99), "REPEATING"),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(users._status_for_progress(*args), expected)

    def test_init_data_user_fields(self):
        from anibot import webapp

        cases = [
            ({"auth_date": "5", "user": '{"id": 7}'}, (5, {"id": 7})),
            ({"user": '{"id": 7}'}, (0, {"id": 7})),
            ({"auth_date": "soon", "user": '{"id": 7}'}, None),
            ({"auth_date": "5", "user": "{not json"}, None),
            ({"auth_date": "5"}, None),
            ({"auth_date": "5", "user": '{"id": "7"}'}, None),
            ({"auth_date": "5", "user": "[7]"}, None),
        ]
        for fields, expected in cases:
            with self.subTest(fields=fields):
                self.assertEqual(webapp._auth_date_and_user(fields), expected)


if __name__ == "__main__":
    unittest.main()
