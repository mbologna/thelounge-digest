#!/usr/bin/env python3
"""
thelounge-digest: IRC digest notifier for thelounge sqlite logs.

Reads new messages from configured channels since the last cursor position,
finds trending links (URLs seen in >=2 channels), keyword matches, and
POSTs a formatted digest to an Apprise endpoint.

TheLounge SQLite schema (logs/<user>.sqlite3):
  messages(id, network TEXT, channel TEXT, time INTEGER, type TEXT, msg TEXT)
  where msg is JSON: {"from": {"nick": "..."}, "text": "...", "self": bool, ...}
  network is a UUID assigned by TheLounge, not a human-readable name.
  UUID→name mapping is loaded from THELOUNGE_USERS_JSON (users/<user>.json)
  so that identically-named channels on different networks stay separate.
"""

import argparse
import html as html_module
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.parse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime

import apprise

# ---------------------------------------------------------------------------
# Configuration from environment variables
# ---------------------------------------------------------------------------


class ConfigError(ValueError):
    """A missing or invalid setting: main() prints it and exits 1."""


@dataclass(frozen=True)
class Config:
    """The run's settings, read from the environment by load_config()."""

    channels: list[tuple[str, str]]  # (network, channel) pairs
    keywords: list[str]
    bots: frozenset[str]
    apprise_url: str
    db: str
    users_json: str
    cursor_file: str
    lookback_hours: int
    post_delay_seconds: float


def _split_list(value):
    """The non-empty, stripped items of a comma-separated list."""
    return [item.strip() for item in value.split(",") if item.strip()]


def load_config(env):
    """Read the configuration from env (os.environ), raising ConfigError."""
    if not env.get("DIGEST_CHANNELS"):
        raise ConfigError("DIGEST_CHANNELS is not set")
    # "Network/#channel,Network2/#channel2"
    channels = []
    for pair in _split_list(env["DIGEST_CHANNELS"]):
        if "/" not in pair:
            print(f"Warning: skipping malformed channel pair: {pair!r}", file=sys.stderr)
            continue
        network, channel = pair.split("/", 1)
        channels.append((network.strip(), channel.strip()))
    if not channels:
        raise ConfigError("no valid channel pairs found in DIGEST_CHANNELS")

    # The Lounge user whose files are read, from The Lounge's home mounted on
    # /thelounge; THELOUNGE_DB and THELOUNGE_USERS_JSON override either path.
    user = env.get("THELOUNGE_USER", "")
    db = env.get("THELOUNGE_DB") or (f"/thelounge/logs/{user}.sqlite3" if user else "")
    users_json = env.get("THELOUNGE_USERS_JSON") or (f"/thelounge/users/{user}.json" if user else "")
    if not db or not users_json:
        raise ConfigError("set THELOUNGE_USER (or THELOUNGE_DB and THELOUNGE_USERS_JSON)")

    try:
        lookback_hours = int(env.get("DIGEST_LOOKBACK_HOURS", "24"))
    except ValueError:
        raise ConfigError("DIGEST_LOOKBACK_HOURS must be an integer") from None
    if lookback_hours <= 0:
        # A zero/negative window pushes the lookback floor to now-or-later,
        # silently excluding every message and making the digest look "empty"
        # with no error — fail loudly instead.
        raise ConfigError("DIGEST_LOOKBACK_HOURS must be a positive integer")
    try:
        # Delay between consecutive Apprise POSTs, so a large digest (many chunks)
        # doesn't trip Telegram's flood control mid-batch.
        post_delay_seconds = float(env.get("APPRISE_POST_DELAY_SECONDS", "1.5"))
    except ValueError:
        raise ConfigError("APPRISE_POST_DELAY_SECONDS must be a number") from None

    return Config(
        channels=channels,
        keywords=_split_list(env.get("DIGEST_KEYWORDS", "")),
        bots=frozenset(_split_list(env.get("DIGEST_BOTS", ""))),
        apprise_url=env.get("APPRISE_URL", ""),
        db=db,
        users_json=users_json,
        cursor_file=env.get("CURSOR_FILE", "/data/cursor.json"),
        lookback_hours=lookback_hours,
        post_delay_seconds=post_delay_seconds,
    )


def load_network_uuids(path):
    """
    Read users/<user>.json (path) and return a dict mapping network name → UUID.

    TheLounge stores messages with the UUID in the `network` column, not the
    human-readable name. We need this mapping to filter by (uuid, channel)
    so that two networks with identically-named channels (e.g. #linux on Libera
    AND on OFTC) stay separate.
    """
    try:
        with open(path) as f:
            data = json.load(f)
        return {n["name"]: n["uuid"] for n in data.get("networks", []) if "uuid" in n}
    except (OSError, json.JSONDecodeError, KeyError) as e:
        print(f"Warning: could not read network UUIDs from {path}: {e}", file=sys.stderr)
        return {}


def load_cursor(path):
    """Load the cursor dict from path, return {} if missing or invalid."""
    if os.path.exists(path):
        try:
            with open(path) as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            print(f"Warning: could not read cursor file {path}: {e}", file=sys.stderr)
    return {}


def save_cursor(path, cursor):
    """Atomically save the cursor dict to path."""
    cursor_dir = os.path.dirname(path) or "."
    os.makedirs(cursor_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=cursor_dir, prefix=".cursor_tmp_")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(cursor, f)
        os.rename(tmp_path, path)
        print(f"Cursor saved to {path}")
    except Exception as e:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise e


def snapshot_db(src_path):
    """
    Copy the live TheLounge DB to a private snapshot file and return its path.

    TheLounge keeps the DB in rollback-journal mode, so any read transaction on
    the live file blocks its writes ("database is locked" in TheLounge's log),
    and blocked writes queue up in TheLounge's heap until it OOMs. A digest run
    holds its connection open for minutes (Apprise POSTs included), so querying
    the live file directly starves TheLounge for the whole run. The sqlite
    backup API instead holds the read lock only for the copy itself (seconds),
    after which all queries hit the snapshot and the live DB is untouched.
    """
    fd, snap_path = tempfile.mkstemp(prefix="thelounge-snapshot-", suffix=".sqlite3")
    os.close(fd)
    try:
        with (
            closing(sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=30)) as src,
            closing(sqlite3.connect(snap_path)) as dst,
        ):
            src.backup(dst)
    except BaseException:
        os.unlink(snap_path)
        raise
    return snap_path


# The message types a digest shows; the cursor moves only past these.
_DIGEST_TYPES = "type IN ('message','notice','action','topic','kick')"


def _channel_filter(channel, network_uuid):
    """The WHERE condition and parameters selecting a channel's digest messages:
    on (network, channel) when the network UUID is known, else on the channel
    name alone."""
    if network_uuid:
        return f"network=? AND channel=? AND {_DIGEST_TYPES}", (network_uuid, channel)
    return f"channel=? AND {_DIGEST_TYPES}", (channel,)


def fetch_messages(conn, channel, last_id, network_uuid=None, since_ms=0):
    """
    Fetch new messages for a channel since last_id.

    If network_uuid is provided (looked up from users/<user>.json), filters by
    both (network, channel) so that identically-named channels on different networks
    are kept separate (e.g. #linux on Libera vs #linux on OFTC).
    Falls back to channel-only filtering when the UUID is unknown.
    since_ms: optional millisecond timestamp floor — messages older than this are
    excluded even if their id > last_id. Used to cap how much backlog a single
    run can pull per channel (DIGEST_LOOKBACK_HOURS). Pass 0 to disable (fetch
    all since last_id).
    Returns all messages including own (self=True) — digest shows full context.
    A kick keeps the kicked nick (msg.target, a user object) as "kicked"; its
    text is the kick reason.
    """
    where, params = _channel_filter(channel, network_uuid)
    # nosec B608 below: the SQL is constant, the values are parameters.
    rows = conn.execute(
        f"SELECT id, time, type, channel, msg FROM messages WHERE {where} "  # nosec B608
        "AND id > ? AND time > ? ORDER BY id ASC",
        (*params, last_id, since_ms),
    ).fetchall()
    result = []
    for row in rows:
        try:
            msg_data = json.loads(row[4])
        except (json.JSONDecodeError, TypeError) as e:
            print(f"Warning: skipping message id={row[0]} with invalid JSON: {e}", file=sys.stderr)
            continue
        result.append(
            {
                "id": row[0],
                "time": row[1],
                "type": row[2],
                "target": row[3],
                "nick": msg_data.get("from", {}).get("nick", "?"),
                "text": strip_irc_formatting(msg_data.get("text", "")),
                "self": msg_data.get("self", False),
                "kicked": (msg_data.get("target") or {}).get("nick", "?") if row[2] == "kick" else None,
            }
        )
    return result


def max_id_after(conn, channel, last_id, network_uuid=None):
    """
    Return the highest message id > last_id for a channel, ignoring the
    since_ms lookback floor. Used to advance the cursor past messages that
    fall outside the lookback window, so a stuck/late cursor catches up to
    the current head in one run instead of re-scanning a growing backlog
    (and re-chunking it into an ever-larger digest) every run.
    """
    where, params = _channel_filter(channel, network_uuid)
    return conn.execute(
        f"SELECT MAX(id) FROM messages WHERE {where} AND id > ?",  # nosec B608 - constant SQL
        (*params, last_id),
    ).fetchone()[0]


# One capture group, so split() leaves the URLs at the odd indexes.
_URL_RE = re.compile(r"(https?://\S+)")


def extract_urls(text):
    """Extract all http/https URLs from a string."""
    return [u.rstrip(".,;:!?)\"'") for u in _URL_RE.findall(text)]


def format_time(time_ms):
    """Convert millisecond timestamp to HH:MM string (TZ from environment)."""
    return datetime.fromtimestamp(time_ms / 1000).strftime("%H:%M")


def format_span(t_first_ms, t_last_ms):
    """
    Format a first–last time range, including the date whenever the range
    crosses a calendar day (otherwise "HH:MM–HH:MM" alone would misleadingly
    look reversed, e.g. an 18-day backlog showing as "14:01–13:56").
    """
    first_dt = datetime.fromtimestamp(t_first_ms / 1000)
    last_dt = datetime.fromtimestamp(t_last_ms / 1000)
    if first_dt.date() == last_dt.date():
        t_first, t_last = first_dt.strftime("%H:%M"), last_dt.strftime("%H:%M")
        return t_first if t_first == t_last else f"{t_first}–{t_last}"
    return f"{first_dt.strftime('%d %b %H:%M')}–{last_dt.strftime('%d %b %H:%M')}"


_NICK_COLORS = [
    # color-1…9   → circles
    "🔴",
    "🟠",
    "🟡",
    "🟢",
    "🔵",
    "🟣",
    "🟤",
    "⚫",
    "⚪",
    # color-10…18 → squares
    "🟥",
    "🟧",
    "🟨",
    "🟩",
    "🟦",
    "🟪",
    "🟫",
    "⬛",
    "⬜",
    # color-19…30 → hearts (all 12 distinct heart emoji)
    "❤️",
    "🧡",
    "💛",
    "💚",
    "💙",
    "💜",
    "🖤",
    "🤍",
    "🤎",
    "🩷",
    "🩵",
    "🩶",
    # color-31…32 → diamonds
    "🔶",
    "🔷",
]
_GAP_MS = 10 * 60 * 1000  # repeat timestamp after 10-minute gap within a group

_IRC_CTRL = re.compile(r"\x03(?:\d{1,2}(?:,\d{1,2})?)?|[\x02\x0f\x11\x1d\x1e\x1f]")


def strip_irc_formatting(text):
    """Remove IRC formatting control characters (bold, colour, italic, etc.)."""
    return _IRC_CTRL.sub("", text)


def nick_color_index(nick):
    """The index into _NICK_COLORS of nick's colour, mirroring TheLounge's color-1…32.

    TheLounge: 1 + (sum_of_charCodes % 32)  (client/js/helpers/colorClass.ts)
    Python:    sum(ord(c) for c in nick) % 32  → index into _NICK_COLORS
    For ASCII nicks (standard IRC), ord() == charCodeAt() exactly.
    """
    return sum(ord(c) for c in nick) % len(_NICK_COLORS)


def build_nick_colors(channel_pairs, channel_messages, bots):
    """Build nick→emoji map for all non-bot nicks seen across channels.

    Each nick prefers the emoji given by its TheLounge-parity hash
    (nick_color_index), but if that slot is already taken by another nick in this
    digest, the next free slot in _NICK_COLORS is used instead so that no two
    nicks share an emoji (unless there are more than 32 distinct nicks).
    """
    colors = {}
    used_indices = set()
    palette_size = len(_NICK_COLORS)
    for network, channel in channel_pairs:
        for msg in channel_messages.get(f"{network}/{channel}", []):
            nick = msg["nick"]
            if nick in colors or nick in bots:
                continue
            preferred = nick_color_index(nick)
            index = preferred
            for _ in range(palette_size):
                if index not in used_indices:
                    break
                index = (index + 1) % palette_size
            else:
                index = preferred
            used_indices.add(index)
            colors[nick] = _NICK_COLORS[index]
    return colors


def find_trending_urls(channel_messages, bots, min_channels=2):
    """
    Return {url: {channel_keys}} for URLs seen in >=min_channels channels.

    Excludes own messages and bot accounts (bots, DIGEST_BOTS): a link posted by a
    bot into several channels (e.g. a now-playing/relay bot) isn't organic
    cross-channel interest, just the same bot posting in both.
    """
    url_channels = {}
    for key, msgs in channel_messages.items():
        for msg in msgs:
            if msg["self"] or msg["nick"] in bots:
                continue
            for url in extract_urls(msg["text"]):
                url_channels.setdefault(url, set()).add(key)
    return {url: channels for url, channels in url_channels.items() if len(channels) >= min_channels}


def format_summary_line(channel_messages, trending_urls, keyword_matches):
    """
    Build an at-a-glance "N messages across M channels" summary line.

    Returns "" when there's only one active channel — that channel's own
    header already shows its count and time span, so a summary would be
    redundant.
    """
    active_channels = sum(1 for msgs in channel_messages.values() if msgs)
    if active_channels < 2:
        return ""
    total_messages = sum(len(msgs) for msgs in channel_messages.values())
    summary = f"📊 {total_messages} message{'s' if total_messages != 1 else ''} across {active_channels} channels"
    if trending_urls:
        summary += f" · 🔗 {len(trending_urls)} trending"
    if keyword_matches:
        summary += f" · 🔍 {len(keyword_matches)} keyword match{'es' if len(keyword_matches) != 1 else ''}"
    return summary


def format_link(url):
    """An <a> for url. The href is escaped too: a " or & in a URL would
    otherwise break the attribute, and Telegram rejects the message."""
    escaped = html_module.escape(url)
    return f'<a href="{escaped}">{escaped}</a>'


def sorted_trending(trending_urls):
    """The (url, channel_keys) pairs of {url: {channel_keys}}, the links shared
    in the most channels first, then by URL."""
    return sorted(trending_urls.items(), key=lambda item: (-len(item[1]), item[0]))


def format_trending_section(trending_urls):
    """Format the "Trending links" section from {url: {channel_keys}}, in
    sorted_trending() order."""
    lines = ["<b>🔗 Trending links</b>"]
    for url, chans in sorted_trending(trending_urls):
        chan_names = html_module.escape(", ".join(sorted(chans)))
        lines.append(f"• {format_link(url)} · <i>{len(chans)} channels: {chan_names}</i>")
    return "\n".join(lines)


def format_keyword_matches_section(keyword_matches, keywords, nick_colors):
    """Format the "Keyword matches" section, reusing each nick's channel avatar for consistency."""
    lines = ["<b>🔍 Keyword matches</b>"]
    for msg in keyword_matches:
        time_str = format_time(msg["time"])
        target = html_module.escape(msg["target"])
        nick = html_module.escape(msg["nick"])
        avatar = nick_colors.get(msg["nick"], "⚪")
        text = highlight_keywords(msg["text"], keywords)
        lines.append(f"<code>[{target} {time_str}]</code> {avatar} <b>{nick}</b> {text}")
    return "\n".join(lines)


# Keywords match as whole words, with the boundaries The Lounge uses for its
# own custom highlights (compileHighlightRegex in server/client.ts): start or
# one of these characters before, end or one of the second set after.
_KW_BEFORE = r"(?<![^ .,+!?|/:<>(){}'\"@&~-])"
_KW_AFTER = r"(?![^ .,+!?|/:<>(){}'\"-])"


def keyword_pattern(keywords):
    """One case-insensitive regex matching any keyword as a whole word (longest
    first), or None. Only the keyword itself is captured."""
    if not keywords:
        return None
    alternatives = "|".join(re.escape(kw) for kw in sorted(keywords, key=len, reverse=True))
    return re.compile(f"{_KW_BEFORE}({alternatives}){_KW_AFTER}", re.IGNORECASE)


def has_keyword(text, pattern):
    """Whether keyword_pattern()'s pattern matches text outside its URLs."""
    return any(pattern.search(piece) for piece in _URL_RE.split(text)[::2])


def highlight_keywords(text, keywords):
    """HTML-escape text, bolding each whole-word keyword match (case-insensitive)
    outside URLs: "rust" in https://rust-lang.org is part of the address.

    Matches are found in the raw text and every piece is escaped on its own, so
    a keyword can never match inside an entity (&amp;) or inside the <b> added
    for another keyword: either would break the HTML and Telegram would reject
    the whole digest.
    """
    pattern = keyword_pattern(keywords)
    pieces = []
    for i, part in enumerate(_URL_RE.split(text)):
        if i % 2 or pattern is None:
            pieces.append(html_module.escape(part))
            continue
        # split() with one capture group: the odd pieces are the matches.
        pieces.extend(
            f"<b>{html_module.escape(piece)}</b>" if j % 2 else html_module.escape(piece)
            for j, piece in enumerate(pattern.split(part))
        )
    return "".join(pieces)


def _append_group_body(lines, group, italic):
    """Append a group's message lines, repeating the timestamp after a gap (see _GAP_MS)."""
    for i, msg in enumerate(group):
        if i > 0 and msg["time"] - group[i - 1]["time"] >= _GAP_MS:
            gap = f"<code>{format_time(msg['time'])}</code>"
            lines.append(f"<i>{gap}</i>" if italic else gap)
        text = html_module.escape(msg["text"])
        lines.append(f"<i>{text}</i>" if italic else text)


def format_channel_section(network, channel, messages, nick_colors, bots):
    """Format a channel's messages into an HTML section."""
    count = len(messages)
    span = format_span(min(m["time"] for m in messages), max(m["time"] for m in messages))
    header = f"<b>📢 {html_module.escape(network)}/{html_module.escape(channel)}</b> · <i>{count} message{'s' if count != 1 else ''} · {span}</i>"

    # Group consecutive messages from the same author/type into blocks
    groups = []
    for msg in messages:
        if (
            groups
            and groups[-1][0]["nick"] == msg["nick"]
            and groups[-1][0]["type"] == msg["type"]
            and groups[-1][0]["self"] == msg["self"]
        ):
            groups[-1].append(msg)
        else:
            groups.append([msg])

    lines = [header, ""]
    for group in groups:
        first = group[0]
        nick = html_module.escape(first["nick"])
        time_str = format_time(first["time"])

        is_bot = first["nick"] in bots
        avatar = nick_colors.get(first["nick"], "⚪")
        if first["type"] == "topic":
            for msg in group:
                t = format_time(msg["time"])
                lines.append(f"📌 <b>{nick}</b> set the topic · <code>{t}</code>")
                lines.append(html_module.escape(msg["text"]))
        elif first["type"] == "kick":
            for msg in group:
                t = format_time(msg["time"])
                kicked = html_module.escape(msg.get("kicked") or "?")
                lines.append(f"👢 <b>{nick}</b> kicked <b>{kicked}</b> · <code>{t}</code>")
                if msg["text"]:
                    lines.append(f"<i>{html_module.escape(msg['text'])}</i>")
        elif is_bot:
            # Bot messages: monospace nick (machine identity), italic body (automated output)
            lines.append(f"🤖 <code>{nick}</code> · <code>{time_str}</code>")
            _append_group_body(lines, group, italic=True)
        elif first["type"] == "action":
            lines.append(f"<i>{avatar} <b>* {nick}</b> · <code>{time_str}</code></i>")
            _append_group_body(lines, group, italic=True)
        elif first["type"] == "notice":
            lines.append(f"<i>{avatar} <b>{nick}</b> · <code>{time_str}</code></i>")
            _append_group_body(lines, group, italic=True)
        elif first["self"]:
            lines.append(f"{avatar} <b>→ {nick}</b> · <code>{time_str}</code>")
            _append_group_body(lines, group, italic=True)
        else:
            lines.append(f"{avatar} <b>{nick}</b> · <code>{time_str}</code>")
            _append_group_body(lines, group, italic=False)

        lines.append("")  # blank line between groups

    return "\n".join(lines).rstrip()


def chunk_sections(sections, max_len=4000):
    """Split the digest's sections into chunks of at most max_len characters,
    with a blank line between sections.

    Chunks break between blocks (the lines between blank lines: one author's
    group in a channel section), so a group's lines stay under its nick; only
    a block too long for a chunk of its own is split between lines. A title
    travels with the first block under it, and a section that runs on into the
    next chunk has its bold title repeated there, marked "continued", so every
    chunk says which channel its lines come from. A single line longer than
    max_len stays whole.
    """
    chunks, lines = [], []

    def fits(more):
        return len("\n".join(lines + more)) <= max_len

    def flush():
        while lines and not lines[-1]:
            lines.pop()
        chunks.append("\n".join(lines))
        lines.clear()

    for section in sections:
        blocks = [block.split("\n") for block in section.split("\n\n")]
        title = blocks[0][0]
        continued = []
        if title.startswith("<b>"):
            continued = [f"{title[: title.index('</b>') + 4]} · <i>continued</i>"]
        if len(blocks) > 1 and blocks[0] == [title]:
            # A channel section: blank line after the title, which travels
            # with the first group.
            blocks[:2] = [[title, "", *blocks[1]]]
            continued += [""] if continued else []
        for i, block in enumerate(blocks):
            sep = [""] if lines and lines[-1] else []
            if lines and not fits(sep + block):
                flush()
                if i > 0:
                    lines.extend(continued)
                sep = [""] if lines and lines[-1] else []
            if fits(sep + block):
                lines.extend(sep + block)
                continue
            # Too long for a chunk of its own: split it between lines.
            lines.extend(sep)
            for j, line in enumerate(block):
                if lines and lines != continued and not fits([line]):
                    flush()
                    if i > 0 or j > 0:
                        lines.extend(continued)
                if line or (lines and lines[-1]):
                    lines.append(line)
    if lines:
        flush()
    return chunks


# Generous: Apprise answers only once it has handed the digest to every service
# behind the tag, and the path to it may cross a cold tailnet link.
_APPRISE_POST_TIMEOUT_SECONDS = 90
# Seconds before the one retry of an Apprise URL.
_APPRISE_RETRY_WAIT_SECONDS = 1


def apprise_api_url(url, timeout=_APPRISE_POST_TIMEOUT_SECONDS):
    """The apprise library's URL for an Apprise API endpoint, http(s)://host:port/notify/<key>.

    JSON to /notify/<key> (version=1), as the relay and the other instance expect,
    with one retry. The timeout bounds the connect (cto) as well as each read
    (rto), as urllib's did: apprise's own connect timeout is 4 s. Any query on
    the URL is dropped."""
    parsed = urllib.parse.urlsplit(url)
    scheme = "apprises" if parsed.scheme == "https" else "apprise"
    prefix, _, key = parsed.path.rpartition("/notify/")
    path = f"{prefix.strip('/')}/{key}".lstrip("/")
    return (
        f"{scheme}://{parsed.netloc}/{path}?method=json&version=1"
        f"&retry=1&wait={_APPRISE_RETRY_WAIT_SECONDS}&cto={timeout}&rto={timeout}"
    )


def post_to_apprise(url, title, body):
    """POST digest to Apprise. Returns True on success.

    url may hold several whitespace-separated Apprise URLs serving the same tag (a
    second instance as the fallback). Each becomes its own apprise priority group,
    so they are tried in order: the first that delivers wins, and each is retried
    once before the next is tried. Failures are logged by apprise."""
    urls = url.split()
    print(f"POSTing digest to Apprise ({len(urls)} URL(s), tried in order) ...")
    notifier = apprise.Apprise()
    for priority, one in enumerate(urls, start=1):
        notifier.add(apprise_api_url(one), tag=f"{priority}:digest")
    if not len(notifier):
        return False
    return bool(notifier.notify(title=title, body=body, notify_type="info", body_format="html", tag="digest"))


def parse_args(argv):
    """The command-line flags; argparse exits 2 on an unknown one, so a typo
    can't send a digest meant as a dry run."""
    parser = argparse.ArgumentParser(
        prog="thelounge-digest",
        description="Send a digest of The Lounge's IRC logs through Apprise; configured with environment variables.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--init", action="store_true", help="set every channel's cursor to its newest message and send nothing"
    )
    mode.add_argument("--dry-run", action="store_true", help="print the digest without sending it or saving the cursor")
    return parser.parse_args(argv)


def main(argv=None, env=None):
    """Run the digest with the flags in argv and the configuration in env
    (default sys.argv[1:] and os.environ)."""
    args = parse_args(argv)
    dry_run, init_mode = args.dry_run, args.init

    # --- Parse configuration ---
    try:
        config = load_config(os.environ if env is None else env)
    except ConfigError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    if not config.apprise_url and not init_mode and not dry_run:
        print("Error: APPRISE_URL is not set", file=sys.stderr)
        sys.exit(1)
    channel_pairs, keywords = config.channels, config.keywords
    print(f"Configured channels: {channel_pairs}")
    print(f"Keywords: {keywords}")

    # --- Load network UUID map ---
    network_uuids = load_network_uuids(config.users_json)
    print(f"Network UUIDs loaded: {list(network_uuids.keys())}")

    # --- Load cursor ---
    cursor = load_cursor(config.cursor_file)
    print(f"Loaded cursor: {cursor}")

    # --- Snapshot DB and open the snapshot read-only ---
    print(f"Snapshotting database: {config.db}")
    try:
        snap_path = snapshot_db(config.db)
    except sqlite3.OperationalError as e:
        print(f"Error: cannot snapshot database {config.db}: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"Snapshot ready: {snap_path}")
    conn = sqlite3.connect(f"file:{snap_path}?mode=ro", uri=True)

    try:
        new_cursor = dict(cursor)  # will be updated on success

        # --- Init mode: prime cursor to current head without sending anything ---
        if init_mode:
            print("Init mode: setting cursor to current head for all channels.")
            for network, channel in channel_pairs:
                key = f"{network}/{channel}"
                max_id = max_id_after(conn, channel, 0, network_uuid=network_uuids.get(network)) or 0
                new_cursor[key] = max_id
                print(f"  {key}: cursor → {max_id}")
            save_cursor(config.cursor_file, new_cursor)
            print("Done. Next run will start from current position.")
            return

        # --- Fetch messages per channel ---
        channel_messages = {}  # key: "Network/channel", value: list of msg dicts

        # Lookback floor: always applied, so a channel can never dump more than
        # DIGEST_LOOKBACK_HOURS worth of backlog into a single digest — whether
        # that's a brand-new channel's whole history, or a cursor that fell
        # behind because past runs kept failing to deliver (e.g. hit Apprise/
        # Telegram flood limits mid-batch). Anything older than the window is
        # silently skipped and the cursor still advances past it below.
        _lookback_ms = int(datetime.now().timestamp() * 1000) - config.lookback_hours * 3600 * 1000

        for network, channel in channel_pairs:
            key = f"{network}/{channel}"
            last_id = cursor.get(key, 0)
            uuid = network_uuids.get(network)
            if not uuid:
                print(
                    f"  Warning: no UUID found for network {network!r}, falling back to channel-only filter",
                    file=sys.stderr,
                )
            print(
                f"Fetching {key} (channel={channel!r}, uuid={uuid}) since id={last_id}, lookback {config.lookback_hours}h ..."
            )
            msgs = fetch_messages(conn, channel, last_id, network_uuid=uuid, since_ms=_lookback_ms)
            print(f"  → {len(msgs)} new messages")
            channel_messages[key] = msgs
            ceiling_id = max_id_after(conn, channel, last_id, network_uuid=uuid)
            if ceiling_id is not None:
                if ceiling_id > (msgs[-1]["id"] if msgs else 0):
                    print(f"  → older-than-lookback backlog present, cursor advances to {ceiling_id}")
                new_cursor[key] = ceiling_id

        # --- Link deduplication (trending) ---
        trending_urls = find_trending_urls(channel_messages, config.bots)

        # --- Keyword matching ---
        keyword_matches = []
        pattern = keyword_pattern(keywords)
        if pattern:
            keyword_matches = [
                msg for msgs in channel_messages.values() for msg in msgs if has_keyword(msg["text"], pattern)
            ]

        # --- Check if there's anything to report ---
        if not any(channel_messages.values()):
            print("Nothing new, skipping")
            # The cursor still moves past messages older than the lookback window.
            if new_cursor != cursor and not dry_run:
                save_cursor(config.cursor_file, new_cursor)
            sys.exit(0)

        # --- Format digest body ---
        nick_colors = build_nick_colors(channel_pairs, channel_messages, config.bots)
        sections = []

        summary = format_summary_line(channel_messages, trending_urls, keyword_matches)
        if summary:
            sections.append(summary)

        for network, channel in channel_pairs:
            key = f"{network}/{channel}"
            msgs = channel_messages.get(key, [])
            if msgs:
                sections.append(format_channel_section(network, channel, msgs, nick_colors, config.bots))

        if trending_urls:
            sections.append(format_trending_section(trending_urls))

        if keyword_matches:
            sections.append(format_keyword_matches_section(keyword_matches, keywords, nick_colors))

        body = "\n\n".join(sections)
        print("--- Digest body ---")
        print(body)
        print("-------------------")

        # --- POST to Apprise (skipped in dry-run mode) ---
        if dry_run:
            print("Dry-run mode: digest not sent and cursor not updated.")
            return

        # The digest, then one message per trending link, so each link is the
        # message's first and Telegram can preview it.
        body_chunks = chunk_sections(sections)
        for i, chunk in enumerate(body_chunks):
            if i > 0:
                time.sleep(config.post_delay_seconds)
            chunk_title = (
                "The Lounge Digest" if len(body_chunks) == 1 else f"The Lounge Digest ({i + 1}/{len(body_chunks)})"
            )
            success = post_to_apprise(config.apprise_url, chunk_title, chunk)
            if not success:
                print("Error: failed to deliver digest", file=sys.stderr)
                sys.exit(1)

        for url, chans in sorted_trending(trending_urls):
            time.sleep(config.post_delay_seconds)
            chan_names = ", ".join(sorted(chans))
            preview_body = f"{format_link(url)}\n<i>({html_module.escape(chan_names)})</i>"
            preview_success = post_to_apprise(config.apprise_url, "Trending link", preview_body)
            if not preview_success:
                print(f"Warning: failed to deliver trending link preview for {url}", file=sys.stderr)

        # --- Update cursor only on success ---
        save_cursor(config.cursor_file, new_cursor)
        print("Done.")

    finally:
        conn.close()
        try:
            os.unlink(snap_path)
        except OSError:
            pass


if __name__ == "__main__":
    main()
