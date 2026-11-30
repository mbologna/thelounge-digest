"""Tests for thelounge_digest.digest — run with: uv run pytest"""

import html.parser
import http.server
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import date, datetime, time
from unittest import mock

# The digest module reads no environment variable and opens no file at import
# time (main() does), so a plain import is safe.
from thelounge_digest import digest


def _make_db(test, rows):
    """Return an in-memory SQLite connection pre-populated with message rows,
    closed when test ends.

    rows: list of (id, network, channel, time_ms, type_, nick, text)
    """
    conn = sqlite3.connect(":memory:")
    test.addCleanup(conn.close)
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, network TEXT, channel TEXT, time INTEGER, type TEXT, msg TEXT)"
    )
    conn.executemany(
        "INSERT INTO messages VALUES (?,?,?,?,?,?)",
        [
            (r[0], r[1], r[2], r[3], r[4], json.dumps({"from": {"nick": r[5]}, "text": r[6], "self": False}))
            for r in rows
        ],
    )
    conn.commit()
    return conn


class TestFetchMessages(unittest.TestCase):
    _NET = "uuid-net"
    _CHAN = "#test"
    _BASE_MS = 1_700_000_000_000

    def _rows(self):
        return [
            # id, network, channel, time_ms, type, nick, text
            (1, self._NET, self._CHAN, self._BASE_MS - 10_000_000, "message", "alice", "old"),
            (2, self._NET, self._CHAN, self._BASE_MS - 1_000, "message", "bob", "recent"),
            (3, self._NET, self._CHAN, self._BASE_MS, "message", "carol", "newest"),
        ]

    def test_since_ms_filters_old_messages(self):
        conn = _make_db(self, self._rows())
        # Set since_ms between old and recent — should exclude id=1.
        cutoff = self._BASE_MS - 5_000_000
        msgs = digest.fetch_messages(conn, self._CHAN, 0, network_uuid=self._NET, since_ms=cutoff)
        ids = [m["id"] for m in msgs]
        self.assertNotIn(1, ids)
        self.assertIn(2, ids)
        self.assertIn(3, ids)

    def test_since_ms_zero_returns_all(self):
        conn = _make_db(self, self._rows())
        msgs = digest.fetch_messages(conn, self._CHAN, 0, network_uuid=self._NET, since_ms=0)
        self.assertEqual(len(msgs), 3)

    def test_last_id_still_respected_with_since_ms(self):
        conn = _make_db(self, self._rows())
        # last_id=1 + since_ms well in the past → only ids 2 and 3
        msgs = digest.fetch_messages(conn, self._CHAN, 1, network_uuid=self._NET, since_ms=0)
        ids = [m["id"] for m in msgs]
        self.assertNotIn(1, ids)
        self.assertIn(2, ids)


class TestMaxIdAfter(unittest.TestCase):
    _NET = "uuid-net"
    _CHAN = "#test"
    _BASE_MS = 1_700_000_000_000

    def _rows(self):
        return [
            (1, self._NET, self._CHAN, self._BASE_MS - 10_000_000, "message", "alice", "old"),
            (2, self._NET, self._CHAN, self._BASE_MS - 1_000, "message", "bob", "recent"),
            (3, self._NET, self._CHAN, self._BASE_MS, "message", "carol", "newest"),
        ]

    def test_returns_highest_id_regardless_of_time(self):
        conn = _make_db(self, self._rows())
        self.assertEqual(digest.max_id_after(conn, self._CHAN, 0, network_uuid=self._NET), 3)

    def test_respects_last_id_floor(self):
        conn = _make_db(self, self._rows())
        self.assertEqual(digest.max_id_after(conn, self._CHAN, 2, network_uuid=self._NET), 3)

    def test_none_when_nothing_after_last_id(self):
        conn = _make_db(self, self._rows())
        self.assertIsNone(digest.max_id_after(conn, self._CHAN, 3, network_uuid=self._NET))

    def test_falls_back_to_channel_only_without_uuid(self):
        conn = _make_db(self, self._rows())
        self.assertEqual(digest.max_id_after(conn, self._CHAN, 0), 3)


class TestExtractUrls(unittest.TestCase):
    def test_plain_url(self):
        self.assertEqual(digest.extract_urls("https://example.com"), ["https://example.com"])

    def test_url_mid_sentence(self):
        self.assertEqual(
            digest.extract_urls("check https://example.com out"),
            ["https://example.com"],
        )

    def test_multiple_urls(self):
        result = digest.extract_urls("https://a.com and http://b.org/path")
        self.assertEqual(result, ["https://a.com", "http://b.org/path"])

    def test_non_http_scheme_ignored(self):
        self.assertEqual(digest.extract_urls("ftp://example.com"), [])

    def test_empty_string(self):
        self.assertEqual(digest.extract_urls(""), [])

    def test_trailing_period_stripped(self):
        self.assertEqual(digest.extract_urls("See https://example.com."), ["https://example.com"])

    def test_trailing_punctuation_variants(self):
        cases = [
            ("https://example.com,", "https://example.com"),
            ("https://example.com!", "https://example.com"),
            ("(https://example.com)", "https://example.com"),
            ("https://example.com/path?q=1.", "https://example.com/path?q=1"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(digest.extract_urls(raw), [expected])


class TestStripIrcFormatting(unittest.TestCase):
    def test_bold(self):
        self.assertEqual(digest.strip_irc_formatting("\x02bold\x02"), "bold")

    def test_color_code_no_params(self):
        self.assertEqual(digest.strip_irc_formatting("\x03text"), "text")

    def test_color_code_with_fg(self):
        self.assertEqual(digest.strip_irc_formatting("\x034red\x03"), "red")

    def test_color_code_with_fg_and_bg(self):
        self.assertEqual(digest.strip_irc_formatting("\x034,8text\x03"), "text")

    def test_reset(self):
        self.assertEqual(digest.strip_irc_formatting("a\x0fb"), "ab")

    def test_italic(self):
        self.assertEqual(digest.strip_irc_formatting("\x1ditalic\x1d"), "italic")

    def test_mixed(self):
        self.assertEqual(
            digest.strip_irc_formatting("\x02\x034,2hello\x03 world\x0f"),
            "hello world",
        )

    def test_plain_text_unchanged(self):
        self.assertEqual(digest.strip_irc_formatting("hello world"), "hello world")


class TestNickColor(unittest.TestCase):
    def test_palette_has_32_entries(self):
        self.assertEqual(len(digest._NICK_COLORS), 32)

    def test_matches_thelounge_color_classes(self):
        # The Lounge's color-N is 1 + sum of char codes % 32: alice sums to 510.
        self.assertEqual(digest.nick_color_index("alice"), 30)
        self.assertEqual(digest.nick_color_index(" "), 0)


class TestBuildNickColors(unittest.TestCase):
    def _run(self, nicks, bots=frozenset()):
        """Helper: build color map for a list of nicks via a fake channel."""
        channel_messages = {"Net/#ch": [{"nick": n} for n in nicks]}
        return digest.build_nick_colors([("Net", "#ch")], channel_messages, bots)

    def test_single_nick_gets_a_color(self):
        colors = self._run(["alice"])
        self.assertIn("alice", colors)
        self.assertIn(colors["alice"], digest._NICK_COLORS)

    def test_same_nick_same_color_across_calls(self):
        c1 = self._run(["bob"])
        c2 = self._run(["bob"])
        self.assertEqual(c1["bob"], c2["bob"])

    def test_many_nicks_all_get_colors(self):
        nicks = [f"user{i}" for i in range(50)]
        colors = self._run(nicks)
        self.assertEqual(set(colors.keys()), set(nicks))
        for nick in nicks:
            self.assertIn(colors[nick], digest._NICK_COLORS)

    def test_colliding_nicks_get_different_colors(self):
        # Both hash to the same _NICK_COLORS index (verified empirically).
        colors = self._run(["Bucciarati", "michele"])
        self.assertNotEqual(colors["Bucciarati"], colors["michele"])

    def test_32_colliding_nicks_all_get_distinct_colors(self):
        # Pad each distinct "user{i}" nick with one extra char so every
        # nick's char-sum % 32 == 0 (all collide on the same preferred slot).
        nicks = []
        for i in range(32):
            base = f"user{i}"
            pad = (-sum(ord(c) for c in base)) % 32
            nicks.append(base + chr(32 + pad))
        self.assertEqual(len({sum(ord(c) for c in n) % 32 for n in nicks}), 1)
        colors = self._run(nicks)
        self.assertEqual(len(set(colors.values())), 32)

    def test_more_nicks_than_palette_does_not_raise(self):
        nicks = [f"user{i}" for i in range(33)]
        colors = self._run(nicks)
        self.assertEqual(set(colors.keys()), set(nicks))
        for nick in nicks:
            self.assertIn(colors[nick], digest._NICK_COLORS)

    def test_bots_excluded(self):
        colors = self._run(["alice", "botty"], bots={"botty"})
        self.assertNotIn("botty", colors)
        self.assertIn("alice", colors)


class TestChunkSections(unittest.TestCase):
    def _channel(self, name, n, width=60):
        lines = [f"<b>📢 Net/{name}</b> · <i>{n} messages · 10:00–11:00</i>", ""]
        for i in range(n):
            lines += [f"🔴 <b>nick{i}</b> · <code>10:00</code>", "y" * width, ""]
        return "\n".join(lines).rstrip()

    def test_short_digest_is_one_chunk_with_blank_lines_between_sections(self):
        self.assertEqual(digest.chunk_sections(["summary", "<b>A</b>\nline"]), ["summary\n\n<b>A</b>\nline"])

    def test_long_plain_section_splits_on_newline(self):
        body = "\n".join(["x" * 100] * 10)  # 1009 chars
        chunks = digest.chunk_sections([body], max_len=300)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 300)
        self.assertEqual("\n".join(chunks), body)

    def test_single_long_line_stays_together(self):
        line = "x" * 5000
        self.assertEqual(digest.chunk_sections([line], max_len=4000), [line])

    def test_exact_limit_is_single_chunk(self):
        self.assertEqual(len(digest.chunk_sections(["a" * 4000], max_len=4000)), 1)

    def test_split_channel_repeats_its_title_as_continued(self):
        chunks = digest.chunk_sections([self._channel("#one", 30)], max_len=800)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(chunks[0].startswith("<b>📢 Net/#one</b> · <i>30 messages"))
        for chunk in chunks[1:]:
            self.assertTrue(chunk.startswith("<b>📢 Net/#one</b> · <i>continued</i>\n\n🔴"), chunk[:80])
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 800)
            self.assertNotIn("\n\n\n", chunk)
            parser = _TagBalance()
            parser.feed(chunk)
            self.assertEqual(parser.stack, [])

    def test_a_title_never_ends_a_chunk_alone(self):
        first = "z" * 700
        chunks = digest.chunk_sections([first, self._channel("#two", 3)], max_len=760)
        self.assertEqual(chunks[0], first)
        self.assertTrue(chunks[1].startswith("<b>📢 Net/#two</b> · <i>3 messages"))
        self.assertNotIn("continued", chunks[1])

    def test_a_group_is_never_split_from_its_nick(self):
        chunks = digest.chunk_sections([self._channel("#one", 30)], max_len=800)
        for chunk in chunks:
            body = chunk.split("\n")[2:]
            self.assertTrue(body[0].startswith("🔴 <b>nick"), body[0])

    def test_an_oversized_block_splits_between_lines_with_continued(self):
        section = "<b>🔗 Trending links</b>\n" + "\n".join(f"• https://example.com/{i:03d}" for i in range(60))
        chunks = digest.chunk_sections([section], max_len=600)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks[1:]:
            self.assertTrue(chunk.startswith("<b>🔗 Trending links</b> · <i>continued</i>\n•"), chunk[:60])
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 600)

    def test_no_chunk_is_only_a_continued_title(self):
        section = "<b>🔗 Trending links</b>\n" + "• short\n" + "• " + "x" * 900
        chunks = digest.chunk_sections([section], max_len=500)
        self.assertEqual(len(chunks), 2)
        self.assertTrue(chunks[1].startswith("<b>🔗 Trending links</b> · <i>continued</i>\n• xxx"))

    def test_every_line_is_kept(self):
        sections = [self._channel("#one", 20), self._channel("#two", 20)]
        chunks = digest.chunk_sections(sections, max_len=700)
        kept = [line for c in chunks for line in c.split("\n") if "continued" not in line and line]
        expected = [line for sec in sections for line in sec.split("\n") if line]
        self.assertEqual(kept, expected)


class _StubApprise:
    """A local Apprise API stand-in answering every POST with one status (after
    `delay` seconds); records the requests."""

    def __init__(self, status, delay=0.0):
        calls = self.calls = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("content-length", 0))
                calls.append((self.path, self.headers.get("content-type"), json.loads(self.rfile.read(length))))
                threading.Event().wait(delay)  # `time` here is datetime.time
                self.send_response(status)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/notify/digest-key"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class TestPostToApprise(unittest.TestCase):
    """post_to_apprise tries the URLs in order through apprise: first delivery wins."""

    def setUp(self):
        patch = mock.patch.object(digest, "_APPRISE_RETRY_WAIT_SECONDS", 0)
        patch.start()
        self.addCleanup(patch.stop)

    def stub(self, status, delay=0.0):
        server = _StubApprise(status, delay)
        self.addCleanup(server.close)
        return server

    def test_sends_an_html_info_notification_as_json_to_the_key(self):
        ok = self.stub(200)
        self.assertTrue(digest.post_to_apprise(ok.url, "t", "<b>b</b>"))
        self.assertEqual(
            ok.calls,
            [
                (
                    "/notify/digest-key",
                    "application/json",
                    {"title": "t", "body": "<b>b</b>", "type": "info", "format": "html"},
                )
            ],
        )

    def test_a_failing_url_is_retried_once_then_the_next_delivers(self):
        down, ok = self.stub(500), self.stub(200)
        self.assertTrue(digest.post_to_apprise(f"{down.url} {ok.url}", "t", "b"))
        self.assertEqual((len(down.calls), len(ok.calls)), (2, 1))

    def test_no_configuration_204_counts_as_not_delivered(self):
        empty, ok = self.stub(204), self.stub(200)
        self.assertTrue(digest.post_to_apprise(f"{empty.url} {ok.url}", "t", "b"))
        self.assertEqual(len(ok.calls), 1)

    def test_first_delivery_wins(self):
        ok, other = self.stub(200), self.stub(200)
        self.assertTrue(digest.post_to_apprise(f"{ok.url} {other.url}", "t", "b"))
        self.assertEqual((len(ok.calls), len(other.calls)), (1, 0))

    def test_every_url_failing_returns_false(self):
        a, b = self.stub(500), self.stub(500)
        self.assertFalse(digest.post_to_apprise(f"{a.url} {b.url}", "t", "b"))
        self.assertEqual((len(a.calls), len(b.calls)), (2, 2))

    def test_no_url_returns_false(self):
        self.assertFalse(digest.post_to_apprise("", "t", "b"))

    def test_a_reply_slower_than_the_timeout_is_not_delivered(self):
        real = digest.apprise_api_url
        slow = self.stub(200, delay=1.0)
        with mock.patch.object(digest, "apprise_api_url", lambda url: real(url, timeout=0.2)):
            self.assertFalse(digest.post_to_apprise(slow.url, "t", "b"))


class TestAppriseApiUrl(unittest.TestCase):
    def test_http_endpoint(self):
        self.assertEqual(
            digest.apprise_api_url("http://apprise-hotel.tail.ts.net:8000/notify/thelounge", timeout=90),
            "apprise://apprise-hotel.tail.ts.net:8000/thelounge?method=json&version=1&retry=1&wait=1&cto=90&rto=90",
        )

    def test_https_and_a_path_prefix(self):
        self.assertEqual(
            digest.apprise_api_url("https://example.org/apprise/notify/k?preview=no", timeout=5),
            "apprises://example.org/apprise/k?method=json&version=1&retry=1&wait=1&cto=5&rto=5",
        )


class TestFormatSpan(unittest.TestCase):
    # Anchored to local noon (not a fixed epoch) so a +1h same-day check
    # can't flake across machines in different timezones near midnight.
    _NOW_MS = int(datetime.combine(date.today(), time(12, 0)).timestamp() * 1000)

    def test_same_day_shows_hh_mm_range(self):
        span = digest.format_span(self._NOW_MS, self._NOW_MS + 3_600_000)
        self.assertIn("–", span)
        self.assertNotRegex(span, r"\d{2} \w{3}")  # no date component

    def test_equal_times_show_single_value(self):
        span = digest.format_span(self._NOW_MS, self._NOW_MS)
        self.assertNotIn("–", span)

    def test_different_days_include_dates(self):
        two_weeks_ms = 14 * 24 * 3_600_000
        span = digest.format_span(self._NOW_MS, self._NOW_MS + two_weeks_ms)
        self.assertRegex(span, r"\d{2} \w{3} \d{2}:\d{2}–\d{2} \w{3} \d{2}:\d{2}")

    def test_cross_day_span_is_never_misread_as_reversed(self):
        # A first/last pair where the *later* timestamp happens to have an
        # earlier-looking HH:MM must still be presented unambiguously (i.e.
        # not just "14:01–13:56" with no date to disambiguate).
        first_ms = self._NOW_MS
        last_ms = self._NOW_MS + 14 * 24 * 3_600_000 - 5 * 60_000
        span = digest.format_span(first_ms, last_ms)
        self.assertRegex(span, r"\d{2} \w{3}")


class TestFormatChannelSection(unittest.TestCase):
    _NOW_MS = 1_700_000_000_000  # fixed base timestamp

    def _msg(self, nick="alice", text="hello", type_="message", self_=False, offset_ms=0):
        return {
            "id": 1,
            "time": self._NOW_MS + offset_ms,
            "type": type_,
            "target": "#test",
            "nick": nick,
            "text": text,
            "self": self_,
        }

    def _render(self, messages, nick_colors=None, bots=frozenset()):
        if nick_colors is None:
            nick_colors = {"alice": "🔴", "bob": "🟢"}
        return digest.format_channel_section("Net", "#test", messages, nick_colors, bots)

    def test_regular_message_contains_nick_and_text(self):
        out = self._render([self._msg()])
        self.assertIn("<b>alice</b>", out)
        self.assertIn("hello", out)

    def test_action_is_italicised(self):
        out = self._render([self._msg(type_="action", text="waves")])
        self.assertIn("<i>", out)
        self.assertIn("waves", out)

    def test_notice_is_italicised(self):
        out = self._render([self._msg(type_="notice", text="system notice")])
        self.assertIn("<i>", out)
        self.assertIn("system notice", out)

    def test_notice_nick_is_bold(self):
        out = self._render([self._msg(type_="notice")])
        self.assertIn("<b>alice</b>", out)

    def test_channel_header_has_time_range(self):
        msgs = [
            self._msg(text="first", offset_ms=0),
            self._msg(text="last", offset_ms=3_600_000),  # 1 hour later
        ]
        out = self._render(msgs)
        # Header must contain an en-dash span (two different times)
        self.assertIn("–", out)

    def test_channel_header_single_time_when_equal(self):
        out = self._render([self._msg(text="only")])
        # Only one timestamp value (no en-dash span needed)
        self.assertNotIn("–", out)

    def test_topic_shows_pin_emoji(self):
        out = self._render([self._msg(type_="topic", text="new topic")])
        self.assertIn("📌", out)
        self.assertIn("new topic", out)

    def test_kick_names_the_kicked_nick_and_the_reason(self):
        msg = self._msg(type_="kick", text="spamming")
        msg["kicked"] = "baduser"
        out = self._render([msg])
        self.assertIn("👢 <b>alice</b> kicked <b>baduser</b>", out)
        self.assertIn("<i>spamming</i>", out)

    def test_kick_without_reason_has_no_reason_line(self):
        msg = self._msg(type_="kick", text="")
        msg["kicked"] = "baduser"
        out = self._render([msg])
        self.assertIn("kicked <b>baduser</b>", out)
        self.assertTrue(out.endswith("</code>"), out)

    def test_self_message_has_arrow(self):
        out = self._render([self._msg(self_=True)])
        self.assertIn("→", out)

    def test_html_special_chars_escaped(self):
        out = self._render([self._msg(text="<script>alert(1)</script>")])
        self.assertNotIn("<script>", out)
        self.assertIn("&lt;script&gt;", out)

    def test_gap_repeats_timestamp(self):
        gap = digest._GAP_MS + 1
        msgs = [
            self._msg(text="first"),
            self._msg(text="second", offset_ms=gap),
        ]
        out = self._render(msgs)
        # The timestamp line appears for both the group header and the gap.
        self.assertGreaterEqual(out.count("<code>"), 2)

    def test_no_gap_no_extra_timestamp(self):
        msgs = [
            self._msg(text="first"),
            self._msg(text="second", offset_ms=60_000),  # 1 minute — no gap
        ]
        out = self._render(msgs)
        # Only one timestamp in the group header.
        self.assertEqual(out.count("<code>"), 1)

    def test_bot_uses_robot_emoji_and_code_nick(self):
        out = self._render([self._msg(nick="mybot", text="I am a bot")], bots={"mybot"})
        self.assertIn("🤖", out)
        self.assertIn("<code>mybot</code>", out)
        # Bot nick must NOT be bold
        self.assertNotIn("<b>mybot</b>", out)

    def test_bot_body_is_italic(self):
        out = self._render([self._msg(nick="mybot", text="bot output")], bots={"mybot"})
        self.assertIn("<i>bot output</i>", out)


class _TagBalance(html.parser.HTMLParser):
    """Fails on a closing tag that doesn't match the open one; leaves the
    unclosed tags in .stack."""

    def __init__(self):
        super().__init__()
        self.stack = []

    def handle_starttag(self, tag, attrs):
        self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack and self.stack.pop() == tag, f"unbalanced </{tag}>"


class TestFormatTrendingSection(unittest.TestCase):
    def test_href_is_escaped(self):
        out = digest.format_trending_section({'https://x.com/?a=1&b="2"': {"Net/#a", "Net/#b"}})
        self.assertIn('href="https://x.com/?a=1&amp;b=&quot;2&quot;"', out)

    def test_single_url_rendered_as_link(self):
        out = digest.format_trending_section({"https://example.com": {"Net/#a", "Net/#b"}})
        self.assertIn('<a href="https://example.com">https://example.com</a>', out)
        self.assertIn("#a", out)
        self.assertIn("#b", out)

    def test_channel_names_are_sorted(self):
        out = digest.format_trending_section({"https://example.com": {"Net/#z", "Net/#a"}})
        a_pos, z_pos = out.index("#a"), out.index("#z")
        self.assertLess(a_pos, z_pos)

    def test_shows_how_many_channels_shared_the_link(self):
        out = digest.format_trending_section({"https://example.com": {"Net/#a", "Net/#b"}})
        self.assertIn("· <i>2 channels: Net/#a, Net/#b</i>", out)

    def test_links_shared_in_more_channels_come_first(self):
        out = digest.format_trending_section(
            {
                "https://a.com": {"Net/#a", "Net/#b"},
                "https://z.com": {"Net/#a", "Net/#b", "Net/#c"},
            }
        )
        self.assertLess(out.index("z.com"), out.index("a.com"))

    def test_urls_with_equal_counts_are_sorted(self):
        out = digest.format_trending_section(
            {
                "https://z.com": {"Net/#a", "Net/#b"},
                "https://a.com": {"Net/#a", "Net/#b"},
            }
        )
        self.assertLess(out.index("a.com"), out.index("z.com"))


class TestFormatKeywordMatchesSection(unittest.TestCase):
    def _msg(self, nick="alice", text="hello python", target="#test", time_ms=1_700_000_000_000):
        return {"nick": nick, "text": text, "target": target, "time": time_ms}

    def test_includes_channel_nick_and_highlighted_keyword(self):
        out = digest.format_keyword_matches_section([self._msg()], ["python"], {"alice": "🔴"})
        self.assertIn("#test", out)
        self.assertIn("<b>alice</b>", out)
        self.assertIn("<b>python</b>", out)

    def test_uses_channel_avatar_for_consistency(self):
        out = digest.format_keyword_matches_section([self._msg(nick="bob")], ["python"], {"bob": "🟢"})
        self.assertIn("🟢", out)

    def test_falls_back_to_default_avatar_for_unknown_nick(self):
        out = digest.format_keyword_matches_section([self._msg(nick="ghost")], ["python"], {})
        self.assertIn("⚪", out)


class TestHighlightKeywords(unittest.TestCase):
    def test_single_keyword_bolded(self):
        result = digest.highlight_keywords("python is great", ["python"])
        self.assertEqual(result, "<b>python</b> is great")

    def test_case_insensitive(self):
        result = digest.highlight_keywords("Python is great", ["python"])
        self.assertEqual(result, "<b>Python</b> is great")

    def test_multiple_keywords(self):
        result = digest.highlight_keywords("foo and bar", ["foo", "bar"])
        self.assertEqual(result, "<b>foo</b> and <b>bar</b>")

    def test_no_match_unchanged(self):
        result = digest.highlight_keywords("hello world", ["python"])
        self.assertEqual(result, "hello world")

    def test_keyword_inside_a_word_is_not_highlighted(self):
        self.assertEqual(digest.highlight_keywords("foobar google", ["foo", "go"]), "foobar google")

    def test_keyword_next_to_punctuation_is_highlighted(self):
        result = digest.highlight_keywords("(go), go! @go", ["go"])
        self.assertEqual(result, "(<b>go</b>), <b>go</b>! @<b>go</b>")

    def test_keyword_with_special_chars_is_escaped_inside_the_bold(self):
        result = digest.highlight_keywords("say <hello>", ["<hello>"])
        self.assertEqual(result, "say <b>&lt;hello&gt;</b>")

    def test_text_is_escaped_without_keywords(self):
        self.assertEqual(digest.highlight_keywords("a & <b>", []), "a &amp; &lt;b&gt;")

    def test_keywords_never_match_inside_entities_or_tags(self):
        # "amp"/"lt" would break &amp;/&lt; and "b" the <b> of another keyword
        # if matching ran on the escaped text.
        result = digest.highlight_keywords("Tom & Jerry < amp b lt", ["amp", "b", "lt", "Tom"])
        self.assertEqual(result, "<b>Tom</b> &amp; Jerry &lt; <b>amp</b> <b>b</b> <b>lt</b>")
        parser = _TagBalance()
        parser.feed(result)
        self.assertEqual(parser.stack, [])

    def test_keyword_inside_a_url_is_not_highlighted(self):
        self.assertEqual(
            digest.highlight_keywords("kernel news https://kernel.org/kernel?q=a&b kernel", ["kernel"]),
            "<b>kernel</b> news https://kernel.org/kernel?q=a&amp;b <b>kernel</b>",
        )

    def test_has_keyword_ignores_urls(self):
        pattern = digest.keyword_pattern(["rust"])
        self.assertFalse(digest.has_keyword("see https://rust-lang.org/learn", pattern))
        self.assertTrue(digest.has_keyword("https://example.com is about rust", pattern))

    def test_longest_keyword_wins(self):
        self.assertEqual(digest.highlight_keywords("python3", ["python", "python3"]), "<b>python3</b>")


class TestFindTrendingUrls(unittest.TestCase):
    def _msg(self, nick, text, self_=False):
        return {"nick": nick, "text": text, "self": self_}

    def test_url_in_two_channels_is_trending(self):
        channel_messages = {
            "Net/#a": [self._msg("alice", "see https://example.com/x")],
            "Net/#b": [self._msg("bob", "see https://example.com/x")],
        }
        trending = digest.find_trending_urls(channel_messages, set())
        self.assertIn("https://example.com/x", trending)
        self.assertEqual(trending["https://example.com/x"], {"Net/#a", "Net/#b"})

    def test_url_in_one_channel_is_not_trending(self):
        channel_messages = {
            "Net/#a": [self._msg("alice", "see https://example.com/x")],
        }
        self.assertEqual(digest.find_trending_urls(channel_messages, set()), {})

    def test_own_messages_excluded(self):
        channel_messages = {
            "Net/#a": [self._msg("me", "https://example.com/x", self_=True)],
            "Net/#b": [self._msg("me", "https://example.com/x", self_=True)],
        }
        self.assertEqual(digest.find_trending_urls(channel_messages, set()), {})

    def test_bot_cross_posts_not_counted_as_trending(self):
        channel_messages = {
            "Net/#a": [self._msg("relaybot", "now playing https://example.com/track")],
            "Net/#b": [self._msg("relaybot", "now playing https://example.com/track")],
        }
        self.assertEqual(digest.find_trending_urls(channel_messages, {"relaybot"}), {})

    def test_bot_and_human_mix_only_human_channel_counted(self):
        # Bot posts in #a, a human independently posts the same link in #b —
        # still only one qualifying (non-bot) channel, so not trending.
        channel_messages = {
            "Net/#a": [self._msg("relaybot", "https://example.com/track")],
            "Net/#b": [self._msg("carol", "https://example.com/track")],
        }
        self.assertEqual(digest.find_trending_urls(channel_messages, {"relaybot"}), {})


class TestFormatSummaryLine(unittest.TestCase):
    def test_single_active_channel_returns_empty(self):
        channel_messages = {"Net/#a": [{"nick": "x"}], "Net/#b": []}
        self.assertEqual(digest.format_summary_line(channel_messages, {}, []), "")

    def test_two_active_channels_shows_total_and_count(self):
        channel_messages = {"Net/#a": [{"nick": "x"}, {"nick": "y"}], "Net/#b": [{"nick": "z"}]}
        summary = digest.format_summary_line(channel_messages, {}, [])
        self.assertIn("3 messages", summary)
        self.assertIn("2 channels", summary)

    def test_singular_message_count(self):
        channel_messages = {"Net/#a": [{"nick": "x"}], "Net/#b": [{"nick": "z"}]}
        summary = digest.format_summary_line(channel_messages, {}, [])
        self.assertIn("2 messages", summary)

    def test_includes_trending_count(self):
        channel_messages = {"Net/#a": [{"nick": "x"}], "Net/#b": [{"nick": "z"}]}
        summary = digest.format_summary_line(channel_messages, {"http://x": {"a", "b"}}, [])
        self.assertIn("1 trending", summary)

    def test_includes_keyword_match_count(self):
        channel_messages = {"Net/#a": [{"nick": "x"}], "Net/#b": [{"nick": "z"}]}
        summary = digest.format_summary_line(channel_messages, {}, [{"nick": "x"}, {"nick": "y"}])
        self.assertIn("2 keyword matches", summary)

    def test_single_keyword_match_is_singular(self):
        channel_messages = {"Net/#a": [{"nick": "x"}], "Net/#b": [{"nick": "z"}]}
        summary = digest.format_summary_line(channel_messages, {}, [{"nick": "x"}])
        self.assertIn("1 keyword match", summary)
        self.assertNotIn("1 keyword matches", summary)


class TestLoadConfig(unittest.TestCase):
    _BASE = {"DIGEST_CHANNELS": "Net/#chan", "THELOUNGE_USER": "alice"}

    def _load(self, **env):
        return digest.load_config({**self._BASE, **env})

    def _error(self, **env):
        with self.assertRaises(digest.ConfigError) as cm:
            digest.load_config(env)
        return str(cm.exception)

    def test_defaults(self):
        config = self._load()
        self.assertEqual(config.channels, [("Net", "#chan")])
        self.assertEqual((config.keywords, config.bots, config.apprise_url), ([], frozenset(), ""))
        self.assertEqual(config.cursor_file, "/data/cursor.json")
        self.assertEqual((config.lookback_hours, config.post_delay_seconds), (24, 1.5))

    def test_lists_are_split_and_stripped(self):
        config = self._load(
            DIGEST_CHANNELS=" Libera/#a , Libera/##b,, OFTC/#c/d ",
            DIGEST_KEYWORDS="kernel, rust ,",
            DIGEST_BOTS="botty, relay",
        )
        self.assertEqual(config.channels, [("Libera", "#a"), ("Libera", "##b"), ("OFTC", "#c/d")])
        self.assertEqual(config.keywords, ["kernel", "rust"])
        self.assertEqual(config.bots, {"botty", "relay"})

    def test_malformed_pair_is_skipped(self):
        with mock.patch("sys.stderr"):
            config = self._load(DIGEST_CHANNELS="bogus, Net/#ok")
        self.assertEqual(config.channels, [("Net", "#ok")])

    def test_missing_channels_is_an_error(self):
        self.assertIn("DIGEST_CHANNELS is not set", self._error(THELOUNGE_USER="alice"))

    def test_no_valid_channel_pair_is_an_error(self):
        with mock.patch("sys.stderr"):
            message = self._error(DIGEST_CHANNELS="bogus, ,", THELOUNGE_USER="alice")
        self.assertIn("no valid channel pairs", message)

    def test_paths_derive_from_the_user(self):
        config = self._load()
        self.assertEqual(
            (config.db, config.users_json), ("/thelounge/logs/alice.sqlite3", "/thelounge/users/alice.json")
        )

    def test_explicit_paths_win(self):
        config = self._load(THELOUNGE_DB="/x.db")
        self.assertEqual((config.db, config.users_json), ("/x.db", "/thelounge/users/alice.json"))

    def test_explicit_paths_need_no_user(self):
        config = digest.load_config({"DIGEST_CHANNELS": "Net/#c", "THELOUNGE_DB": "/x", "THELOUNGE_USERS_JSON": "/y"})
        self.assertEqual((config.db, config.users_json), ("/x", "/y"))

    def test_no_user_and_no_paths_is_an_error(self):
        self.assertIn("set THELOUNGE_USER", self._error(DIGEST_CHANNELS="Net/#c"))

    def test_lookback_hours(self):
        self.assertEqual(self._load(DIGEST_LOOKBACK_HOURS="48").lookback_hours, 48)
        for value, message in [("0", "positive"), ("-5", "positive"), ("x", "an integer")]:
            with self.subTest(value=value):
                self.assertIn(message, self._error(**self._BASE, DIGEST_LOOKBACK_HOURS=value))

    def test_post_delay(self):
        self.assertEqual(self._load(APPRISE_POST_DELAY_SECONDS="0").post_delay_seconds, 0)
        self.assertIn("must be a number", self._error(**self._BASE, APPRISE_POST_DELAY_SECONDS="soon"))


class TestSnapshotDb(unittest.TestCase):
    def test_snapshot_is_independent_copy(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            live_path = os.path.join(tmpdir, "live.sqlite3")
            live = sqlite3.connect(live_path)
            live.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, msg TEXT)")
            live.execute("INSERT INTO messages VALUES (1, 'hello')")
            live.commit()

            snap_path = digest.snapshot_db(live_path)
            try:
                # Rows written after the snapshot must not appear in it
                live.execute("INSERT INTO messages VALUES (2, 'after snapshot')")
                live.commit()
                live.close()

                snap = sqlite3.connect(snap_path)
                rows = snap.execute("SELECT id, msg FROM messages ORDER BY id").fetchall()
                snap.close()
                self.assertEqual(rows, [(1, "hello")])
            finally:
                os.unlink(snap_path)

    def test_missing_db_raises_and_leaves_no_snapshot(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = os.path.join(tmpdir, "does-not-exist.sqlite3")
            snapshots = os.path.join(tmpdir, "tmp")
            os.mkdir(snapshots)
            with mock.patch.object(tempfile, "tempdir", snapshots), self.assertRaises(sqlite3.OperationalError):
                digest.snapshot_db(missing)
            self.assertEqual(os.listdir(snapshots), [])


class TestNetworkUuids(unittest.TestCase):
    def test_maps_names_to_uuids(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "user.json")
            with open(path, "w") as f:
                json.dump({"networks": [{"name": "Net", "uuid": "u-1"}, {"name": "NoUuid"}]}, f)
            self.assertEqual(digest.load_network_uuids(path), {"Net": "u-1"})

    def test_unreadable_file_gives_empty_map(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = os.path.join(tmpdir, "missing.json")
            with mock.patch("sys.stderr"):
                self.assertEqual(digest.load_network_uuids(missing), {})


class TestCursor(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "sub", "cursor.json")
            with mock.patch("sys.stdout"):
                self.assertEqual(digest.load_cursor(path), {})
                digest.save_cursor(path, {"Net/#chan": 7})
                self.assertEqual(digest.load_cursor(path), {"Net/#chan": 7})
            self.assertEqual(os.listdir(os.path.dirname(path)), ["cursor.json"])

    def test_invalid_json_gives_empty_cursor(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "cursor.json")
            with open(path, "w") as f:
                f.write("{not json")
            with mock.patch("sys.stderr"):
                self.assertEqual(digest.load_cursor(path), {})

    def test_failed_write_removes_temp_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "cursor.json")
            with self.assertRaises(TypeError):
                digest.save_cursor(path, {"bad": object()})
            self.assertEqual(os.listdir(tmpdir), [])


class TestFetchKick(unittest.TestCase):
    def test_kick_keeps_the_kicked_nick_from_target(self):
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE messages (id INTEGER PRIMARY KEY, network TEXT, channel TEXT, time INTEGER, type TEXT, msg TEXT)"
        )
        msg = {"from": {"nick": "op"}, "target": {"nick": "victim", "mode": ""}, "text": "bye"}
        conn.execute("INSERT INTO messages VALUES (1, 'u', '#c', 1, 'kick', ?)", (json.dumps(msg),))
        (kick,) = digest.fetch_messages(conn, "#c", 0, network_uuid="u")
        conn.close()
        self.assertEqual((kick["nick"], kick["kicked"], kick["text"]), ("op", "victim", "bye"))


class TestFetchMessagesChannelOnly(unittest.TestCase):
    def test_without_uuid_filters_by_channel_and_skips_bad_json(self):
        conn = _make_db(self, [(1, "u-1", "#chan", 1000, "message", "alice", "hi")])
        conn.execute("INSERT INTO messages VALUES (2, 'u-2', '#chan', 2000, 'message', 'not json')")
        with mock.patch("sys.stderr"):
            msgs = digest.fetch_messages(conn, "#chan", 0)
        self.assertEqual([m["id"] for m in msgs], [1])
        self.assertEqual(msgs[0]["nick"], "alice")


class TestMain(unittest.TestCase):
    """main() end to end against a throwaway database, with delivery stubbed."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmpdir = self._tmp.name
        self.db_path = os.path.join(tmpdir, "logs.sqlite3")
        self.users_path = os.path.join(tmpdir, "user.json")
        self.cursor_path = os.path.join(tmpdir, "data", "cursor.json")
        with open(self.users_path, "w") as f:
            json.dump({"networks": [{"name": "Net", "uuid": "u-1"}]}, f)
        now_ms = int(datetime.now().timestamp() * 1000)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE messages (id INTEGER PRIMARY KEY, network TEXT, channel TEXT, "
            "time INTEGER, type TEXT, msg TEXT)"
        )
        rows = [
            (1, "u-1", "#one", now_ms - 1000, "message", "alice", "see https://example.com/a"),
            (2, "u-1", "#two", now_ms - 900, "message", "bob", "also https://example.com/a here"),
            (3, "u-1", "#two", now_ms - 800, "message", "carol", "the Kernel release is out"),
            (4, "u-9", "#other", now_ms - 700, "message", "dave", "hello"),
        ]
        conn.executemany(
            "INSERT INTO messages VALUES (?,?,?,?,?,?)",
            [(r[0], r[1], r[2], r[3], r[4], json.dumps({"from": {"nick": r[5]}, "text": r[6]})) for r in rows],
        )
        conn.commit()
        conn.close()
        self.env = {
            "THELOUNGE_DB": self.db_path,
            "THELOUNGE_USERS_JSON": self.users_path,
            "CURSOR_FILE": self.cursor_path,
            "DIGEST_CHANNELS": "Net/#one, Net/#two, Other/#other, bogus",
            "DIGEST_KEYWORDS": "kernel",
            "APPRISE_URL": "http://apprise.invalid/notify/x",
            "APPRISE_POST_DELAY_SECONDS": "0",
        }
        self._patches = [mock.patch("sys.stdout"), mock.patch("sys.stderr")]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _run(self, *args, **env):
        digest.main(list(args), {**self.env, **env})

    def _cursor(self):
        with open(self.cursor_path) as f:
            return json.load(f)

    def test_sends_digest_then_trending_link_and_saves_cursor(self):
        with mock.patch.object(digest, "post_to_apprise", return_value=True) as post:
            self._run()
        titles = [c.args[1] for c in post.call_args_list]
        self.assertEqual(titles, ["The Lounge Digest", "Trending link"])
        body = post.call_args_list[0].args[2]
        self.assertIn("Net/#one", body)
        self.assertIn("Keyword matches", body)
        self.assertEqual({c.args[0] for c in post.call_args_list}, {self.env["APPRISE_URL"]})
        self.assertEqual(self._cursor(), {"Net/#one": 1, "Net/#two": 3, "Other/#other": 4})

    def test_large_digest_is_sent_in_numbered_chunks(self):
        with (
            mock.patch.object(digest, "chunk_sections", return_value=["a", "b"]),
            mock.patch.object(digest, "post_to_apprise", return_value=True) as post,
        ):
            self._run()
        titles = [c.args[1] for c in post.call_args_list]
        self.assertEqual(titles[:2], ["The Lounge Digest (1/2)", "The Lounge Digest (2/2)"])

    def test_trending_links_follow_in_the_digest_order(self):
        with closing(sqlite3.connect(self.db_path)) as conn:
            for i, (channel, url) in enumerate(
                [("#one", "https://z.example"), ("#two", "https://z.example"), ("#other", "https://z.example")]
            ):
                conn.execute(
                    "INSERT INTO messages VALUES (?, ?, ?, ?, 'message', ?)",
                    (
                        10 + i,
                        "u-9" if channel == "#other" else "u-1",
                        channel,
                        int(datetime.now().timestamp() * 1000),
                        json.dumps({"from": {"nick": "zed"}, "text": url}),
                    ),
                )
            conn.commit()
        with mock.patch.object(digest, "post_to_apprise", return_value=True) as post:
            self._run()
        previews = [c.args[2] for c in post.call_args_list if c.args[1] == "Trending link"]
        self.assertEqual(len(previews), 2)
        self.assertIn("https://z.example", previews[0])  # three channels before two
        section = post.call_args_list[0].args[2].split("Trending links")[1]
        self.assertLess(section.index("https://z.example"), section.index("https://example.com/a"))

    def test_failed_delivery_exits_and_keeps_cursor(self):
        with mock.patch.object(digest, "post_to_apprise", return_value=False), self.assertRaises(SystemExit) as cm:
            self._run()
        self.assertEqual(cm.exception.code, 1)
        self.assertFalse(os.path.exists(self.cursor_path))

    def test_failed_preview_only_warns(self):
        with mock.patch.object(digest, "post_to_apprise", side_effect=[True, False]):
            self._run()
        self.assertTrue(os.path.exists(self.cursor_path))

    def test_keywords_match_whole_words_only(self):
        with mock.patch.object(digest, "post_to_apprise", return_value=True) as post:
            self._run(DIGEST_KEYWORDS="kern")
        self.assertNotIn("Keyword matches", post.call_args_list[0].args[2])

    def test_dry_run_sends_nothing(self):
        with mock.patch.object(digest, "post_to_apprise") as post:
            self._run("--dry-run")
        post.assert_not_called()
        self.assertFalse(os.path.exists(self.cursor_path))

    def test_init_primes_cursor_without_sending(self):
        with mock.patch.object(digest, "post_to_apprise") as post:
            self._run("--init")
        post.assert_not_called()
        self.assertEqual(self._cursor(), {"Net/#one": 1, "Net/#two": 3, "Other/#other": 4})

    def test_unknown_flag_sends_nothing(self):
        with mock.patch.object(digest, "post_to_apprise") as post, self.assertRaises(SystemExit) as cm:
            self._run("--dryrun")
        self.assertEqual(cm.exception.code, 2)
        post.assert_not_called()

    def test_init_and_dry_run_exclude_each_other(self):
        with self.assertRaises(SystemExit) as cm:
            self._run("--init", "--dry-run")
        self.assertEqual(cm.exception.code, 2)
        self.assertFalse(os.path.exists(self.cursor_path))

    def test_nothing_new_exits_cleanly(self):
        os.makedirs(os.path.dirname(self.cursor_path))
        with open(self.cursor_path, "w") as f:
            json.dump({"Net/#one": 1, "Net/#two": 3, "Other/#other": 4}, f)
        with mock.patch.object(digest, "post_to_apprise") as post, self.assertRaises(SystemExit) as cm:
            self._run()
        self.assertEqual(cm.exception.code, 0)
        post.assert_not_called()

    def test_invalid_configuration_is_an_error(self):
        with (
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
            self.assertRaises(SystemExit) as cm,
        ):
            self._run(THELOUNGE_DB="", THELOUNGE_USERS_JSON="")
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("Error: set THELOUNGE_USER", err.getvalue())

    def test_cursor_moves_past_an_old_backlog_with_nothing_new(self):
        os.makedirs(os.path.dirname(self.cursor_path))
        with open(self.cursor_path, "w") as f:
            json.dump({"Net/#one": 1, "Net/#two": 3, "Other/#other": 4}, f)
        old_ms = int(datetime.now().timestamp() * 1000) - 48 * 3_600_000
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "INSERT INTO messages VALUES (5, 'u-1', '#one', ?, 'message', ?)",
                (old_ms, json.dumps({"from": {"nick": "eve"}, "text": "old"})),
            )
            conn.commit()
        with mock.patch.object(digest, "post_to_apprise") as post, self.assertRaises(SystemExit) as cm:
            self._run()
        self.assertEqual(cm.exception.code, 0)
        post.assert_not_called()
        self.assertEqual(self._cursor()["Net/#one"], 5)

    def test_missing_apprise_url_is_an_error(self):
        with self.assertRaises(SystemExit) as cm:
            self._run(APPRISE_URL="")
        self.assertEqual(cm.exception.code, 1)

    def test_missing_apprise_url_is_fine_for_a_dry_run(self):
        self._run("--dry-run", APPRISE_URL="")

    def test_unreadable_database_is_an_error(self):
        with self.assertRaises(SystemExit) as cm:
            self._run(THELOUNGE_DB=self.db_path + ".missing")
        self.assertEqual(cm.exception.code, 1)


if __name__ == "__main__":
    unittest.main()
