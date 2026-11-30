#!/usr/bin/env python3
"""Wrapped by Adam, "maximum trust": clean the text of your last 7 days of coding-agent sessions.

Python 3.8+, standard library only. It sends nothing; it has no network code at all.
FULL.md explains the whole procedure. The steps, in order:

  python3 full_logs.py extract --out full-logs [--days 7] [--max-mb 25]
      Finds this machine's Claude Code and Codex session logs, keeps what happened in the last
      7 local days (never more), newest first, up to 25 MB of text, and writes one JSON-lines file per
      session to full-logs/sessions/. Automated runs (codex exec, claude -p) only with --include-automated.
      Each file holds:
      your prompts, the agents' replies, tool calls (tool name and arguments, cut at 2,000 characters)
      and tool results reduced to ok/error and a size. A deterministic scrub runs on all text first:
      keys and tokens, emails, phone numbers, IP addresses, your user name, home folder, host name,
      git name and email, absolute paths (only the last part is kept), card numbers, street addresses.
  python3 full_logs.py chunks full-logs
      Splits the sessions into review chunks of about 40k tokens (full-logs/chunks/) and writes
      full-logs/REVIEW_PLAN.json. Your agent then has cheap subagents read one chunk each
      (FULL_REVIEW.md) and write full-logs/findings/<chunk>.json.
  python3 full_logs.py pending full-logs
      Lists the chunks that still have no valid findings file (to start or retry their reviewers).
  python3 full_logs.py apply full-logs [--drop-unreviewed]
      Applies every findings file to every session and writes the result to full-logs/clean/.
  python3 full_logs.py verify full-logs
      Prints PASS or FAIL. Counts only, never the text it found.
  python3 full_logs.py preview full-logs --n 3
      Prints three short cleaned excerpts.
  python3 full_logs.py pack full-logs
      After verify passes: writes full-logs/full-logs.zip and full-logs/manifest.json.

Reads: Claude Code transcripts (~/.claude/projects, ~/.config/claude/projects, or $CLAUDE_CONFIG_DIR/projects),
Codex rollouts (~/.codex/sessions and ~/.codex/archived_sessions, or $CODEX_HOME), the hashing key in
~/.config/agent-usage-export/salt (created if missing, the same key collect.py uses, so session ids here
match the session column of events.csv), and this machine's user name, full name, home folder, host
names and global git name and email, only to remove them.
Writes: only inside the --out folder (and the salt file, if it did not exist).
"""
import argparse
import calendar
import collections
import datetime as D
import getpass
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import zipfile

sys.dont_write_bytecode = True

VERSION = "full_logs.py 1"
SCHEMA = 1
MAX_DAYS = 120
DEFAULT_MAX_MB = 25
ARG_CAP = 2000             # characters per tool call's arguments
AGENT_PROMPT_CAP = 2000    # characters per prompt written by another agent (it repeats the tool call that sent it)
PROMPT_CAP = 20000         # characters per prompt: longer ones are pasted logs or prompts a program built
CHUNK_TOKENS = 40000
CHARS_PER_TOKEN = 2.0      # chunk text as a reviewer reads it (ids, code, line numbers): 1.9 measured on Haiku 5.5
WRAP = 240                 # chunk line width, so an agent's file reader never cuts a line
SALT_FILE = "~/.config/agent-usage-export/salt"
HOME = os.path.expanduser("~")

CATEGORIES = ["person_name", "company", "project", "address", "account_id", "health", "money", "legal",
              "credential", "internal_url", "other"]

SALT = b""


def hid(kind, value, n=16):
    """Salted one-way id, identical to collect.py's hid(), so a session here joins to events.csv."""
    return hmac.new(SALT, ("%s:%s" % (kind, value)).encode("utf-8", "ignore"), hashlib.sha256).hexdigest()[:n]


def load_salt(path=SALT_FILE):
    """Same rules as collect.py's load_salt: reuse the key if present, else create it."""
    path = os.path.expanduser(path)
    try:
        with open(path, "rb") as fh:
            salt = fh.read().strip()
        if len(salt) >= 32:
            return salt
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    salt = hashlib.sha256(os.urandom(64)).hexdigest().encode()
    with open(path, "wb") as fh:
        fh.write(salt)
    os.chmod(path, 0o600)
    return salt


# --------------------------------------------------------------------------
# Time
# --------------------------------------------------------------------------

ISO_MS_RE = re.compile(r"^(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$")


def to_ms(value):
    """ISO text or epoch number to epoch milliseconds, None when unreadable (as in collect.py)."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            v = float(value)
            if v > 1e14:
                v /= 1e3
            elif v < 1e11:
                v *= 1e3
            return int(v)
        m = ISO_MS_RE.match(str(value).strip())
        if not m:
            return None
        y, mo, d, h, mi, sec, frac, tz = m.groups()
        out = calendar.timegm((int(y), int(mo), int(d), int(h), int(mi), int(sec), 0, 0, 0)) * 1000
        out += int(((frac or "") + "000")[:3])
        if tz and tz != "Z":
            sign = 1 if tz[0] == "+" else -1
            out -= sign * (int(tz[1:3]) * 60 + int(tz[-2:])) * 60000
        return out
    except (ValueError, OverflowError, TypeError):
        return None


def ms_iso(ms):
    return D.datetime.fromtimestamp(ms / 1000.0, D.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ms else ""


def window_start_ms(days):
    """Local midnight at the start of the window: today counts as day 1."""
    start = D.date.today() - D.timedelta(days=days - 1)
    return int(time.mktime(D.datetime.combine(start, D.time.min).timetuple()) * 1000)


CODEX_TS_RE = re.compile(rb'^\{"timestamp":"([^"]{19,40})"')


def line_ms(head):
    m = CODEX_TS_RE.match(head)
    return to_ms(m.group(1).decode("ascii", "ignore")) if m else None


# --------------------------------------------------------------------------
# This machine's identity: searched for and removed, never written anywhere
# --------------------------------------------------------------------------

# Identity strings that are also ordinary words are removed only as whole words.
COMMON_WORDS = set("""
the and for are but not you all any can had her was one our out day get has him his how man new now old see two way
who boy did its let put say she too use admin user root guest test demo dev max pi mac mini home owner runner ubuntu
vagrant work main code data info mail team build local server host desktop laptop studio office linux
""".split())


# Host names that identify nobody (macOS names a machine "Mac" by default); removing them would only damage text.
GENERIC_HOSTS = set("""mac macbook macbook-pro macbook-air imac mac-mini mac-studio mac-pro mini localhost ubuntu debian
fedora raspberrypi desktop laptop pc server workstation linux windows computer home""".split())


def identity():
    """{kind: set of lowercase strings} for this machine and its owner."""
    found = collections.defaultdict(set)

    def add(kind, value, parts=False):
        value = (value or "").strip()
        if len(value) >= 3:
            found[kind].add(value.lower())
        if parts:
            for p in re.split(r"[\s,]+", value):
                p = p.strip(".'\u2019")
                if len(p) >= 3:
                    found[kind].add(p.lower())

    def run(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:
            return ""

    try:
        add("user name", getpass.getuser())
    except Exception:
        pass
    found["home path"].add(HOME.lower())
    try:
        import pwd
        add("full name", (pwd.getpwuid(os.getuid()).pw_gecos or "").split(",")[0], parts=True)
    except Exception:
        pass
    if sys.platform == "darwin":
        add("full name", run(["id", "-F"]), parts=True)
    hosts = {socket.gethostname()}
    try:
        hosts.add(socket.getfqdn())
    except Exception:
        pass
    if sys.platform == "darwin":
        for key in ("ComputerName", "LocalHostName", "HostName"):
            hosts.add(run(["scutil", "--get", key]))
    for h in hosts:
        h = (h or "").strip()
        if not h or h.lower() in ("localhost", "localhost.localdomain"):
            continue
        add("host name", h)
        add("host name", h.split(".")[0])
        add("host name", h.replace("\u2019", "'"))
        add("host name", re.sub(r"[\s'\u2019]+", "-", h).strip("-"))
        add("host name", re.sub(r"['\u2019]", "", h))
        add("host name", re.sub(r"[\s'\u2019]+", "-", re.sub(r"['\u2019]", "", h)).strip("-"))
    found["host name"] = {v for v in found["host name"] if v not in GENERIC_HOSTS}
    add("git name", run(["git", "config", "--global", "user.name"]), parts=True)
    email = run(["git", "config", "--global", "user.email"])
    add("git email", email)
    if "@" in email:
        add("git name", email.split("@")[0])
    return {k: sorted(v) for k, v in found.items()}


def identity_patterns(ident):
    """[(kind, compiled regex)]: substring match for distinctive strings, whole word for ordinary words."""
    out = []
    seen = set()
    order = ["home path", "git email", "host name", "full name", "git name", "user name"]
    for kind in order:
        for value in sorted(ident.get(kind, ()), key=len, reverse=True):
            if value in seen:
                continue
            seen.add(value)
            esc = re.escape(value)
            if kind == "home path":
                rx = re.compile(esc + r"(?=[/\\]|\b|$)", re.I)
            elif value in COMMON_WORDS or len(value) < 4:
                rx = re.compile(r"(?<![A-Za-z0-9])" + esc + r"(?![A-Za-z0-9])", re.I)
            else:
                rx = re.compile(r"[\w\-]*" + esc + r"[\w\-]*", re.I)    # the whole token: @handle, name-project
            out.append((kind, rx))
    return out


# --------------------------------------------------------------------------
# The deterministic scrub
# --------------------------------------------------------------------------

def entropy(s):
    counts = collections.Counter(s)
    n = float(len(s))
    return -sum(c / n * math.log2(c / n) for c in counts.values())


def luhn(digits):
    total, alt = 0, False
    for ch in reversed(digits):
        d = ord(ch) - 48
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


PLACEHOLDER_VALUES = set("""true false null none nil undefined required optional string str int integer number bool
boolean object array env xxx xxxx xxxxx redacted changeme placeholder example your_api_key your-api-key yourkey
password secret token none default empty unset include omit same-origin inherit auto hidden sha256 hmac utf-8 utf8
base64 hex json text bearer basic oauth jwt""".split())
NOT_SECRET_KEY = re.compile(r"(?i)(tokens|_count|count_|_limit|limit_|_type|type_|_name|name_|_url|url_|_file|"
                            r"file_|_path|path_|_len|length|expir|usage|budget|max_|_max|min_|_min|total|ttl|"
                            r"_ms|_s$|_at$|_id$|header|endpoint|provider|scope|_env$|_var$|prefix)")


def _secret_assignment(m):
    key, sep, value = m.group(1), m.group(2), m.group(3) or m.group(4) or m.group(5) or m.group(6) or ""
    low = value.lower().strip()
    if (low in PLACEHOLDER_VALUES or low.startswith(("$", "{{", "${", "process.env", "os.environ", "env.", "<", "[redacted",
                                                      "[removed", "...", "\u2026", "os.getenv", "getenv", "import.meta"))
            or NOT_SECRET_KEY.search(key) or (value.isdigit() and len(value) < 12) or "(" in value or re.fullmatch(r"[a-z]+(\.[a-z]+)+", low)
            or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\(.*", value) or len(set(value)) < 4
            or re.fullmatch(r"[a-z]+(?:[A-Z][a-z]*)+|[a-z]+(?:_[a-z]+)+|[A-Z][A-Z_]+|(?:self|this|cls|args|opts|config|ctx)\.[\w.]+", value)):
        return None
    q = m.group(0)[len(key) + len(sep)]
    q = q if q in "\"'`" else ""
    return "%s%s%s[REDACTED:secret_value]%s" % (key, sep, q, q)


def _url_creds(m):
    return m.group(1) + "[REDACTED:url_credentials]@"


def _auth_header(m):
    label, sep, scheme, value = m.group(1), m.group(2), m.group(3) or "", m.group(4)
    if not scheme and not (len(value) >= 12 and re.search(r"\d", value) and re.search(r"[A-Za-z]", value)):
        return None
    if value.startswith(("[REDACTED", "$", "{", "<", "\\$", "%", "process.", "os.")):
        return None
    return "%s%s%s[REDACTED:auth_header]" % (label, sep, scheme + " " if scheme else "")


def _bearer(m):
    v = m.group(2)
    if v.startswith(("[REDACTED", "$", "{", "<")) or not (re.search(r"\d", v) or len(v) >= 24):
        return None
    return m.group(1) + " [REDACTED:bearer_token]"


EMAIL_KEEP = re.compile(r"(?i)^(noreply@anthropic\.com|noreply@github\.com|git@github\.com|git@gitlab\.com|"
                        r"git@bitbucket\.org|git@ssh\.dev\.azure\.com|[^@]+@(example|test)\.(com|org|net))$")


def _cookie(m):
    value = m.group(2).strip()
    if value.startswith(("$", "{", "[REDACTED", "<", "`$")) or re.match(r"[\w.]+\(", value):
        return None
    if "=" not in value and not re.search(r"[A-Za-z0-9%_\-]{16,}", value):
        return None
    return m.group(1) + "[REDACTED:cookie]"


def _email(m):
    return None if EMAIL_KEEP.match(m.group(0)) else "[REDACTED:email]"


def _phone(m):
    digits = re.sub(r"\D", "", m.group(0))
    return "[REDACTED:phone]" if 10 <= len(digits) <= 15 else None


def _ipv4(m):
    ip = m.group(0)
    if ip.startswith("127.") or ip in ("0.0.0.0", "255.255.255.255") or ip.startswith("255.255."):
        return None
    return "[REDACTED:ip_address]"


def _ipv6(m):
    s = m.group(0)
    groups = [g for g in s.split(":") if g]
    if len(groups) < 3 or not any(len(g) == 4 for g in groups):
        return None
    return "[REDACTED:ip_address]"


def _card(m):
    digits = re.sub(r"\D", "", m.group(0))
    if 13 <= len(digits) <= 19 and digits[0] in "3456" and luhn(digits):
        return "[REDACTED:card_number]"
    return None


def _long_hex(m):
    s = m.group(0)
    return "[REDACTED:long_hex]" if re.search(r"\d", s) and re.search(r"[a-fA-F]", s) else None


PIECE_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")


def wordy(core):
    """True for identifiers, paths and names made of words: their letter runs are long. Random keys have short ones."""
    pieces = PIECE_RE.findall(core)
    return bool(pieces) and sum(len(p) for p in pieces) / float(len(pieces)) >= 3.0


def _high_entropy(m):
    s = m.group(0)
    core = s.rstrip("=")
    digits = sum(c.isdigit() for c in core)
    upper = sum(c.isupper() for c in core)
    lower = sum(c.islower() for c in core)
    if digits == 0 and upper == 0:
        return None                     # lowercase words joined by - or _ (an identifier)
    if wordy(core):
        return None
    e = entropy(core)
    if (len(core) >= 24 and e >= 4.0 and digits >= 2 and (upper + lower) >= 6) or (len(core) >= 40 and e >= 4.3):
        return "[REDACTED:high_entropy]"
    return None


def _path(m):
    p = m.group(0)
    sep = "\\" if "\\" in p and "/" not in p else "/"
    parts = [x for x in re.split(r"[\\/]+", p) if x]
    if p.startswith("~"):
        parts = parts[1:]
    if len(parts) < 2:
        return None
    return "\u2026" + sep + parts[-1]


R = re.compile
SEG = r"[^\s/\\'\"`<>|;,(){}\[\]*?=&:\u2026]+"
# (type, pattern, replacement: None = "[REDACTED:type]", or a function returning the text or None to keep it)
SCRUB_RULES = [
    ("private_key", R(r"-----BEGIN[A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END[A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----|\Z)"), None),
    ("url_credentials", R(r"(?i)\b([a-z][a-z0-9+.\-]{1,20}://)[^\s/@:'\"<>\[\]]{1,256}:[^\s/@'\"<>\[\]]{1,256}@"), _url_creds),
    ("auth_header", R(r"(?i)\b((?:proxy-)?authorization|x-api-key|x-auth-token|api-key|x-goog-api-key)([\"']?\s*[:=]\s*[\"']?)(?:(bearer|basic|token|bot|digest)\s+)?([^\s\"'<>,;]{6,})"), _auth_header),
    ("bearer_token", R(r"(?i)\b(bearer)\s+([A-Za-z0-9._~+/\-]{12,}=*)"), _bearer),
    ("cookie", R(r"(?i)\b((?:set-)?cookie[\"']?[ \t]*[:=][ \t]*[\"'`]?)([^\r\n\"'`]{12,})"), _cookie),
    ("jwt", R(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), None),
    ("anthropic_key", R(r"\bsk-ant-[A-Za-z0-9_\-]{20,}"), None),
    ("openai_key", R(r"\bsk-(?:proj|svcacct|admin|None)-[A-Za-z0-9_\-]{20,}|\bsk-[A-Za-z0-9]{20}T3BlbkFJ[A-Za-z0-9]{20}"), None),
    ("api_key", R(r"\bsk-or-v1-[A-Za-z0-9]{32,}|\bsk-[A-Za-z0-9_\-]{24,}"), None),
    ("github_token", R(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"), None),
    ("slack_token", R(r"\bxox[abposre]-[A-Za-z0-9\-]{10,}|\bxapp-\d-[A-Za-z0-9\-]{10,}|https://hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9/_\-]+"), None),
    ("stripe_key", R(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{10,}|\bwhsec_[A-Za-z0-9]{20,}"), None),
    ("aws_key", R(r"\b(?:AKIA|ASIA|ABIA|ACCA|AGPA|AIDA|AROA|ANPA|ANVA|AIPA)[A-Z0-9]{16}\b"), None),
    ("google_key", R(r"\bAIza[0-9A-Za-z_\-]{35}|\bya29\.[0-9A-Za-z_\-]{20,}|\bGOCSPX-[A-Za-z0-9_\-]{20,}|\b1//0[A-Za-z0-9_\-]{30,}|\b\d{6,}-[a-z0-9]{32}\.apps\.googleusercontent\.com"), None),
    ("api_key", R(r"\b(?:hf_[A-Za-z0-9]{30,}|npm_[A-Za-z0-9]{36}|glpat-[A-Za-z0-9_\-]{20,}|do[por]_v1_[a-f0-9]{64}|"
                  r"shp(?:at|ss|ca|pa)_[a-fA-F0-9]{32}|SG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}|gsk_[A-Za-z0-9]{40,}|"
                  r"xai-[A-Za-z0-9]{40,}|pplx-[A-Za-z0-9]{40,}|r8_[A-Za-z0-9]{30,}|lin_api_[A-Za-z0-9]{30,}|"
                  r"ntn_[A-Za-z0-9]{40,}|secret_[A-Za-z0-9]{40,}|ph[cx]_[A-Za-z0-9]{30,}|dckr_pat_[A-Za-z0-9_\-]{20,}|"
                  r"pypi-[A-Za-z0-9_\-]{50,}|AGE-SECRET-KEY-1[A-Z0-9]{50,}|key-[0-9a-f]{32}|sq0(?:atp|csp)-[0-9A-Za-z_\-]{22,}|"
                  r"EAA[A-Za-z0-9]{60,}|\d{8,10}:AA[0-9A-Za-z_\-]{33}|[MNO][A-Za-z\d_\-]{23,25}\.[A-Za-z\d_\-]{6}\.[A-Za-z\d_\-]{27,38})\b"), None),
    ("secret_value", R(r"(?i)(?<![A-Za-z0-9])((?:[A-Za-z0-9]+[_\-.])*(?:secret|token|passw(?:or)?d|pwd|api[_\-]?key|apikey|"
                       r"access[_\-]?key|private[_\-]?key|auth[_\-]?key|client[_\-]?secret|session[_\-]?(?:key|token)|"
                       r"credentials?|signature|passphrase)(?:[_\-.][A-Za-z0-9]+)*)"
                       r"([\"'`]?[ \t]*(?:=>|:=|[:=])[ \t]*)"
                       r"(?:\"([^\"\n]{4,300})\"|'([^'\n]{4,300})'|`([^`\n]{4,300})`|([^\s\"'`,;)}\]<>]{4,}))"), _secret_assignment),
    ("secret_value", R(r"(?i)([?&](?:access_token|refresh_token|id_token|token|api_key|apikey|key|secret|sig|signature|"
                       r"password|auth|client_secret|session|code)=)([^&#\s\"'<>\[\]]{6,})"),
     lambda m: None if m.group(2).startswith(("[REDACTED", "$", "{")) else m.group(1) + "[REDACTED:secret_value]"),
    ("email", R(r"(?<![\w.+\-])[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9\-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,62}[A-Za-z0-9])?)*\.[A-Za-z]{2,24}\b"), _email),
    # identity strings and paths are inserted here by scrubber()
    ("host", R(r"(?i)\b[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?(?:\.[a-z0-9\-]+)*\.(?:local|home\.arpa|ts\.net)\b|\b[a-z0-9\-]+\.[a-z0-9\-]+(?:\.[a-z0-9\-]+)*\.(?:lan|internal|intranet|corp)\b"), None),
    ("mac_address", R(r"(?i)(?<![\w:\-])(?:[0-9a-f]{2}[:\-]){5}[0-9a-f]{2}(?![\w:\-])"), None),
    ("ip_address", R(r"(?<![\w.])(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?![\w]|\.\d)"), _ipv4),
    ("ip_address", R(r"(?i)(?<![\w:])(?:(?:[0-9a-f]{1,4}:){7}[0-9a-f]{1,4}|(?:[0-9a-f]{1,4}:){1,6}:(?:[0-9a-f]{1,4}:){0,5}[0-9a-f]{1,4})(?![\w:])"), _ipv6),
    ("uuid", R(r"(?i)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![0-9a-f])"), None),  # no leading \b: ids arrive URL-encoded (%3A<uuid>)
    ("card_number", R(r"(?<![\d\-])(?:\d{13,19}|\d{4}([ \-])\d{4}\1\d{4}\1\d{1,7}|\d{4}([ \-])\d{6}\2\d{4,5})(?![\d\-])"), _card),
    ("phone", R(r"(?<![\w+.\-/:])(?:\+?1[\s.\-]?)?(?:\(\d{3}\)\s?\d{3}[\s.\-]\d{4}|\d{3}([\s.\-])\d{3}\1\d{4})(?![\w.\-/:])"), _phone),
    ("phone", R(r"(?<![\w.+])\+[1-9]\d{0,2}[\s.\-]?(?:\(?\d{1,4}\)?[\s.\-]?){2,5}\d{2,4}(?![\w])"), _phone),
    ("address", R(r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?(?:[A-Z][a-z]+\.?\s+){1,3}(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Boulevard|"
                  r"Ln|Lane|Dr|Drive|Way|Ct|Court|Pl|Place|Pkwy|Parkway|Hwy|Highway|Cir|Circle|Ter|Terrace|Trl|Trail)\b\.?"
                  r"(?:,?\s+(?:Apt|Suite|Ste|Unit|#)\.?\s*[A-Za-z0-9\-]+)?"), None),
    ("long_hex", R(r"(?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z])"), _long_hex),
    ("high_entropy", R(r"(?<![A-Za-z0-9+/_\-])[A-Za-z0-9+/_\-]{24,}={0,2}(?![A-Za-z0-9+/_\-=])"), _high_entropy),
]
PATH_RULES = [
    ("path", R(r"(?<![\w.~\u2026/\\:\]\)\-])/(?:" + SEG + r"/)+" + SEG + r"/?"), _path),
    ("path", R(r"(?<![\w.])~/(?:" + SEG + r"/)+" + SEG + r"/?"), _path),
    ("path", R(r"(?i)(?<![\w\\])[a-z]:(?:\\\\?|/)(?:[^\\/\s'\"<>|*?:()]{2,}(?:\\\\?|/))+[^\\/\s'\"<>|*?:()]{2,}"), _path),
]
IDENTITY_LABEL = {"home path": None, "user name": "user", "full name": "name", "git name": "name",
                  "git email": "email", "host name": "host"}
CREDENTIAL_TYPES = {"private_key", "url_credentials", "auth_header", "bearer_token", "cookie", "jwt", "anthropic_key",
                    "openai_key", "api_key", "github_token", "slack_token", "stripe_key", "aws_key", "google_key",
                    "secret_value", "long_hex", "high_entropy"}
MARKER_RE = re.compile(r"\[(?:REDACTED|REMOVED):[a-z_]+\]")


class Scrubber:
    def __init__(self, ident):
        self.rules = []
        idx = next(i for i, r in enumerate(SCRUB_RULES) if r[0] == "email") + 1
        id_rules = []
        for kind, rx in identity_patterns(ident):
            label = IDENTITY_LABEL.get(kind)
            id_rules.append(("home" if kind == "home path" else label, rx, "~" if kind == "home path" else None))
        home_rules = [r for r in id_rules if r[0] == "home"]
        other_id = [r for r in id_rules if r[0] != "home"]
        self.rules = SCRUB_RULES[:idx] + home_rules + PATH_RULES + other_id + SCRUB_RULES[idx:]

    def scrub(self, text, counts):
        """Returns the cleaned text; adds what it replaced, by type, to counts."""
        if not text:
            return text
        for kind, rx, repl in self.rules:
            if repl is None:
                marker = "[REDACTED:%s]" % kind
                text, n = rx.subn(marker, text)
                if n:
                    counts[kind] += n
            elif isinstance(repl, str):
                text, n = rx.subn(repl, text)
                if n:
                    counts[kind] += n
            else:
                hits = [0]

                def fn(m, repl=repl):
                    out = repl(m)
                    if out is None:
                        return m.group(0)
                    hits[0] += 1
                    return out
                text = rx.sub(fn, text)
                if hits[0]:
                    counts[kind] += hits[0]
        return text


# --------------------------------------------------------------------------
# Telling what the person typed from what a program wrote
# --------------------------------------------------------------------------

INJECTED_BLOCK_TAGS = ("system-reminder", "local-command-caveat", "local-command-stdout", "local-command-stderr",
                       "bash-stdout", "bash-stderr", "user-prompt-submit-hook", "environment_context",
                       "user_instructions", "INSTRUCTIONS", "heartbeat", "recommended_plugins", "turn_aborted",
                       "user_shell_command", "task-notification", "command-message", "ide_context", "skill",
                       "subagent_notification", "automation_context", "goal_context", "collaboration_mode",
                       "permissions instructions", "apps_instructions", "plugins_instructions", "skills_instructions")
BLOCK_RE = re.compile(r"<(%s)(?:\s[^>]*)?>[\s\S]*?</\1>" % "|".join(re.escape(t) for t in INJECTED_BLOCK_TAGS))
PASTED_RE = re.compile(r"<pasted_content[^>]*>([\s\S]*?)</pasted_content>")
T3_HEADER_RE = re.compile(r"^\s*\[T3 Code: ([^\]\n]{0,400})\]\s*")
FILE_REF_RE = re.compile(r"\[File: [^\]\n]{0,300}\]")
THREAD_REF_RE = re.compile(r"\[Thread: [^\]\n]{0,300}\]")
IMAGE_REF_RE = re.compile(r"\[Image(?: #\d+)?(?::[^\]\n]{0,300})?\]|</?image[^>\n]{0,200}>")
WHOLE_XML_RE = re.compile(r"^\s*<([A-Za-z][\w\-]{1,40})(?:\s[^>]*)?>[\s\S]*</\1>\s*$")
ONLY_MARKERS_RE = re.compile(r"^(?:\s*\[(?:injected: [^\]\n]{1,60}|attached file|thread reference|pasted text, \d+ chars)\]\s*)+$")
PROGRAM_PREFIXES = (("Context handoff (", "t3-handoff"), ("This session is being continued from a previous conversation", "compact-summary"))


def clean_prompt(text):
    """Collapse program-written parts inside a prompt to short markers. Returns (text, n_markers)."""
    n = [0]

    def mark(label):
        def fn(m):
            n[0] += 1
            return "[%s]" % label
        return fn
    text = BLOCK_RE.sub(lambda m: (n.__setitem__(0, n[0] + 1) or "[injected: %s]" % m.group(1)), text)
    text = PASTED_RE.sub(lambda m: (n.__setitem__(0, n[0] + 1) or "[pasted text, %d chars]" % len(m.group(1))), text)
    text = FILE_REF_RE.sub(mark("attached file"), text)
    text = THREAD_REF_RE.sub(mark("thread reference"), text)
    text = IMAGE_REF_RE.sub(mark("image"), text)
    return text.strip(), n[0]


def t3_header(text):
    """T3 Code puts '[T3 Code: ...]' in front of prompts it writes. Returns (by, rest) or (None, text)."""
    m = T3_HEADER_RE.match(text)
    if not m:
        return None, text
    head = m.group(1)
    if head.startswith("scheduled task"):
        return "schedule", text[m.end():]
    if "agent" in head or "thread" in head:
        return "agent", text[m.end():]
    return "program", text[m.end():]


def classify_claude_user(o, text, side, auto):
    """(kind, by_or_what, text). kind is 'prompt' or 'injected'."""
    s = text.lstrip()
    origin = o.get("origin") if isinstance(o.get("origin"), dict) else {}
    if o.get("isCompactSummary"):
        return "injected", "compact-summary", ""
    if (origin.get("kind") == "task-notification" or o.get("promptSource") == "system"
            or o.get("turnOrigin") in ("task_notification", "system") or s.startswith("<task-notification>")):
        return "injected", "task-notification", ""
    if o.get("isMeta"):
        if s.startswith("Base directory for this skill"):
            return "injected", "skill", ""
        if s.startswith("[Image"):
            return "injected", "image", ""
        if s.startswith("<local-command-caveat>"):
            return "injected", "command-caveat", ""
        return "injected", "meta", ""
    if s.startswith("<command-name>"):
        name = re.search(r"<command-name>([\s\S]*?)</command-name>", s)
        args = re.search(r"<command-args>([\s\S]*?)</command-args>", s)
        cmd = ((name.group(1).strip() if name else "") + " " + (args.group(1).strip() if args else "")).strip()
        return "prompt", "automation" if auto else "person", cmd
    if s.startswith(("<local-command-stdout>", "<local-command-stderr>")):
        return "injected", "command-output", ""
    if s.startswith("<bash-input>"):
        m = re.search(r"<bash-input>([\s\S]*?)</bash-input>", s)
        return "prompt", "automation" if auto else "person", "! " + (m.group(1).strip() if m else "")
    if s.startswith(("<bash-stdout>", "<bash-stderr>")):
        return "injected", "shell-output", ""
    if s.startswith("[Request interrupted"):
        return "injected", "interrupted", ""
    if o.get("textNotTyped"):
        return "injected", "not-typed", ""
    by, rest = t3_header(text)
    if by == "program":
        return "injected", "t3-notice", ""
    if by:
        return "prompt", by, rest
    for prefix, what in PROGRAM_PREFIXES:
        if s.startswith(prefix):
            return "injected", what, ""
    if WHOLE_XML_RE.match(s) and not s.startswith(("<div", "<p>", "<span", "<html", "<svg")):
        return "injected", "xml-block", ""
    if side or origin.get("kind") == "coordinator":
        return "prompt", "agent", text
    return "prompt", "automation" if auto else "person", text


def classify_codex_user(text, auto, sub_first):
    s = text.lstrip()
    if s.startswith(("# AGENTS.md instructions", "<INSTRUCTIONS>", "<user_instructions>", "# Instructions")):
        return "injected", "instructions", ""
    if s.startswith("<environment_context>"):
        return "injected", "environment", ""
    if s.startswith("<heartbeat"):
        return "injected", "heartbeat", ""
    if s.startswith("[Historical user"):
        return "injected", "history", ""
    if s.startswith("<turn_aborted>"):
        return "injected", "interrupted", ""
    if s.startswith("<user_shell_command>"):
        return "injected", "shell-output", ""
    if s.startswith(("# Context from my IDE setup", "# Files mentioned by the user")):
        i = s.find("## My request for Codex:")
        if i < 0:
            return "injected", "ide-context", ""
        text = s[i + len("## My request for Codex:"):]
        s = text.lstrip()
    if re.fullmatch(r"\s*</?image[^>]*>\s*", s):
        return "injected", "image", ""
    by, rest = t3_header(text)
    if by == "program":
        return "injected", "t3-notice", ""
    if by:
        return "prompt", by, rest
    for prefix, what in PROGRAM_PREFIXES:
        if s.startswith(prefix):
            return "injected", what, ""
    if WHOLE_XML_RE.match(s) and not s.startswith(("<div", "<p>", "<span", "<html", "<svg")):
        return "injected", "xml-block", ""
    if sub_first:
        return "prompt", "agent", text
    return "prompt", "automation" if auto else "person", text


# --------------------------------------------------------------------------
# Tool arguments
# --------------------------------------------------------------------------

CONTENT_KEYS = {"content", "new_string", "old_string", "new_source", "file_text", "contents", "patch", "diff",
                "data", "body_base64", "image", "base64"}


BUILTIN_TOOLS = set("""Bash Read Write Edit MultiEdit NotebookEdit Grep Glob LS WebFetch WebSearch ToolSearch Agent Task
Skill TaskStop TaskOutput TodoWrite Monitor BashOutput KillShell KillBash ExitPlanMode EnterPlanMode AskUserQuestion
exec exec_command shell local_shell container.exec apply_patch update_plan wait write_stdin view_image web_search
web_search_call spawn_agent send_input close_agent list_agents resume_agent tool_search""".split())


def safe_call(name, args):
    """Tool name and arguments as they may be shared. Connector tools (MCP: mail, chat, documents, browsers) and
    any tool that is not one of the agent's own are written as 'mcp' or 'other' with no arguments, because their
    arguments are message bodies and document text addressed to other people."""
    name = str(name or "?")
    if name in BUILTIN_TOOLS:
        return name, args
    kind = "mcp" if (name.startswith("mcp__") or "__" in name) else "other"
    return kind, "[arguments left out, %d chars]" % len(args or "")


def fmt_args(value):
    """Tool arguments as readable 'key: value' lines. File contents are replaced by their size."""
    if isinstance(value, str):
        s = value.strip()
        if s[:1] in "{[":
            try:
                value = json.loads(s)
            except ValueError:
                return patch_summary(value)
        else:
            return patch_summary(value)
    if isinstance(value, dict):
        lines = []
        for k, v in value.items():
            if k in CONTENT_KEYS and isinstance(v, str):
                lines.append("%s: [%d chars of file content left out]" % (k, len(v)))
            elif k == "edits" and isinstance(v, list):
                lines.append("edits: [%d edits, file content left out]" % len(v))
            elif isinstance(v, str):
                lines.append("%s: %s" % (k, v))
            else:
                lines.append("%s: %s" % (k, json.dumps(v, ensure_ascii=False, separators=(",", ":"))))
        return "\n".join(lines)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def patch_summary(text):
    """apply_patch input carries file contents: keep only the file lines."""
    if "*** Begin Patch" in text:
        files = re.findall(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", text, re.M)
        return "patch for %d file(s): %s [file content left out]" % (len(files), ", ".join(files[:20]))
    return text


def cap(text, limit):
    if len(text) <= limit:
        return text
    return text[:limit] + " [... %d more chars cut]" % (len(text) - limit)


def result_ok_codex(text):
    head = text[:600]
    m = re.search(r'"exit_code"\s*:\s*(-?\d+)', head) or re.search(r"(?i)exit code:?\s*(-?\d+)", head) \
        or re.search(r"Process exited with code (-?\d+)", head)
    if m:
        return m.group(1) == "0"
    if head.lstrip().startswith(("Script failed", "Error", "error:", "ERROR")) or '"error"' in head[:80]:
        return False
    if head.lstrip().startswith(("Script completed", "Success", "Done")):
        return True
    return None


# --------------------------------------------------------------------------
# Sessions and adapters
# --------------------------------------------------------------------------

class Session:
    __slots__ = ("harness", "raw", "items", "models", "auto", "subagents", "ids", "flags")

    def __init__(self, harness, raw):
        self.harness, self.raw = harness, raw
        self.items = []          # dicts; text fields are raw until the scrub runs
        self.models = []
        self.auto = None
        self.subagents = set()
        self.ids = set()
        self.flags = collections.Counter()

    def add(self, item):
        if item["id"] in self.ids:
            return
        self.ids.add(item["id"])
        self.items.append(item)

    def model(self, m):
        if m and m not in self.models and m != "<synthetic>":
            self.models.append(m)


def get_session(store, harness, raw):
    key = (harness, raw)
    s = store.get(key)
    if s is None:
        s = store[key] = Session(harness, raw)
    return s


def item_id(*parts):
    return hid("item", ":".join(str(p) for p in parts), 12)


def text_blocks(content):
    if isinstance(content, str):
        return [content], 0
    texts, images = [], 0
    if isinstance(content, list):
        for b in content:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t in ("text", "input_text", "output_text"):
                texts.append(str(b.get("text") or ""))
            elif t in ("image", "input_image", "document"):
                images += 1
    return texts, images


def tool_result_chars(content):
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(len(str(b.get("text") or "")) for b in content if isinstance(b, dict))
    return 0


ONLY_ALSO = False   # test switch: read only the --also-* folders


def discover_claude(also):
    roots = [os.path.join(p, "projects") for p in os.environ.get("CLAUDE_CONFIG_DIR", "").split(",") if p]
    roots += [os.path.expanduser("~/.claude/projects"), os.path.expanduser("~/.config/claude/projects")]
    roots = [os.path.expanduser(p) for p in also] + ([] if ONLY_ALSO else roots)
    out = []
    for root in roots:
        for folder, _, names in os.walk(root):
            for name in names:
                if name.endswith(".jsonl"):
                    out.append(os.path.join(folder, name))
    return out


def read_claude(path, since_ms, store, stats):
    """Claude Code transcripts. Subagent files (<session>/subagents/*.jsonl) carry their parent's sessionId."""
    sub_file = "/subagents/" in path.replace(os.sep, "/")
    file_session = os.path.basename(path)[:-6]
    queued = []
    with open(path, "rb") as fh:
        for n, line in enumerate(fh):
            if line.startswith(b'{"type":"api-request'):
                continue
            if b'"type":"assistant"' in line:
                pass
            elif b'"type":"user"' in line:
                pass
            elif b'"queued_command"' in line and b'"type":"attachment"' in line:
                pass
            else:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                stats["unreadable lines"] += 1
                continue
            t = o.get("type")
            if t not in ("user", "assistant", "attachment"):
                continue
            ms = to_ms(o.get("timestamp"))
            if ms is None or ms < since_ms:
                continue
            if isinstance(o.get("forkedFrom"), dict):
                stats["lines copied from another session (skipped)"] += 1
                continue
            sid = o.get("sessionId") or file_session
            sess = get_session(store, "claude-code", sid)
            side = sub_file or bool(o.get("isSidechain"))
            agent = "sub" if side else "main"
            if side and o.get("agentId"):
                sess.subagents.add(o.get("agentId"))
            uid = o.get("uuid") or "%s:%d" % (file_session, n)
            entry = o.get("entrypoint")
            if entry and not side:
                sess.flags["entry:" + entry] += 1
            ts = ms_iso(ms)
            if t == "attachment":
                a = o.get("attachment") if isinstance(o.get("attachment"), dict) else {}
                if a.get("type") == "queued_command":
                    texts, images = text_blocks(a.get("prompt"))
                    queued.append((sess, ts, uid, agent, "\n".join(texts), images))
                continue
            m = o.get("message") if isinstance(o.get("message"), dict) else {}
            content = m.get("content")
            if t == "assistant":
                model = m.get("model")
                if model == "<synthetic>":
                    stats["agent error messages (skipped)"] += 1
                    continue
                sess.model(model)
                for bi, b in enumerate(content if isinstance(content, list) else [{"type": "text", "text": content}]):
                    if not isinstance(b, dict):
                        continue
                    kind = b.get("type")
                    if kind == "text" and str(b.get("text") or "").strip():
                        sess.add({"type": "reply", "id": item_id("claude-code", uid, bi), "t": ts, "agent": agent,
                                  "model": model or "", "text": str(b.get("text"))})
                    elif kind in ("tool_use", "server_tool_use"):
                        tid = b.get("id") or "%s:%d" % (uid, bi)
                        tname, targs = safe_call(b.get("name"), fmt_args(b.get("input") or {}))
                        sess.add({"type": "tool_call", "id": item_id("claude-code", "call", tid), "t": ts,
                                  "agent": agent, "tool": tname, "args": targs})
                    elif kind in ("thinking", "redacted_thinking"):
                        stats["reasoning blocks (left out)"] += 1
                continue
            # user line
            blocks = content if isinstance(content, list) else []
            results = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"]
            if results or o.get("toolUseResult") is not None:
                for b in results:
                    tid = b.get("tool_use_id") or ""
                    sess.add({"type": "tool_result", "id": item_id("claude-code", "result", tid), "t": ts, "agent": agent,
                              "call": item_id("claude-code", "call", tid),
                              "ok": not bool(b.get("is_error")), "chars": tool_result_chars(b.get("content"))})
                for b in blocks:
                    if isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").startswith("[Request interrupted"):
                        sess.add({"type": "injected", "id": item_id("claude-code", uid, "int"), "t": ts, "agent": agent,
                                  "what": "interrupted", "chars": 0})
                continue
            texts, images = text_blocks(content)
            text = "\n".join(texts)
            auto = sess.flags.get("entry:sdk-cli", 0) > 0 and not any(k.startswith("entry:") and k != "entry:sdk-cli"
                                                                       for k in sess.flags)
            kind, by, body = classify_claude_user(o, text, side, auto)
            iid = item_id("claude-code", uid, 0)
            if kind == "injected":
                sess.add({"type": "injected", "id": iid, "t": ts, "agent": agent, "what": by, "chars": len(text)})
                stats["program-written prompts collapsed: " + by] += 1
                continue
            body, nmark = clean_prompt(body)
            if ONLY_MARKERS_RE.match(body or ""):
                sess.add({"type": "injected", "id": iid, "t": ts, "agent": agent, "what": "program-blocks", "chars": len(text)})
                stats["program-written prompts collapsed: program-blocks"] += 1
                continue
            if not body and images:
                body = "[image]"
            if not body:
                continue
            it = {"type": "prompt", "id": iid, "t": ts, "agent": agent, "by": by, "text": body}
            if images:
                it["images"] = images
            sess.add(it)
    for sess, ts, uid, agent, text, images in queued:
        body, _ = clean_prompt(text)
        if ONLY_MARKERS_RE.match(body or "") or text.lstrip().startswith("<task-notification>"):
            stats["program-written prompts collapsed: queued notification"] += 1
            continue
        norm = re.sub(r"\s+", " ", body).strip()
        if not norm or any(i["type"] == "prompt" and re.sub(r"\s+", " ", i.get("text", "")).strip() == norm
                           for i in sess.items):
            continue
        it = {"type": "prompt", "id": item_id("claude-code", uid, "q"), "t": ts, "agent": agent, "by": "person", "text": body}
        if images:
            it["images"] = images
        sess.add(it)


def open_lines(path):
    if path.endswith(".zst"):
        zstd_bin = shutil.which("zstd") or next((p for p in ("/opt/homebrew/bin/zstd", "/usr/local/bin/zstd")
                                                 if os.path.exists(p)), None)
        if zstd_bin:
            proc = subprocess.Popen([zstd_bin, "-dc", path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            return proc.stdout, proc
        return None, None
    return open(path, "rb"), None


def discover_codex(also):
    home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    roots = [os.path.expanduser(p) for p in also] + ([] if ONLY_ALSO else [os.path.join(home, "sessions"),
                                                                         os.path.join(home, "archived_sessions")])
    out = []
    for root in roots:
        for folder, _, names in os.walk(root):
            for name in names:
                if name.endswith((".jsonl", ".jsonl.zst")):
                    out.append(os.path.join(folder, name))
    return out


CODEX_TOOL_CALLS = {"function_call", "custom_tool_call", "local_shell_call", "web_search_call", "tool_search_call",
                    "image_generation_call"}
BURST_GAP_MS = 300


def read_codex(path, since_ms, store, stats):
    """Codex rollouts. A subagent thread logs its parent's session_id, so its turns land in the parent session."""
    fh, proc = open_lines(path)
    if fh is None:
        stats["compressed Codex logs skipped (zstd not installed)"] += 1
        return
    m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", os.path.basename(path))
    thread = session = m.group(1) if m else os.path.basename(path)
    model = ""
    auto = sub = has_history = False
    metas = 0
    in_burst, prev_ms = True, None
    sess = None
    first_user_seen = False
    try:
        for n, line in enumerate(fh):
            head = line[:300]
            ms = line_ms(head)
            if in_burst and ms is not None:
                if prev_ms is not None and ms - prev_ms > BURST_GAP_MS:
                    in_burst = False
                prev_ms = ms
            if b'"session_meta"' in head:
                if metas:
                    metas += 1
                    continue
                metas = 1
                try:
                    p = json.loads(line).get("payload") or {}
                except ValueError:
                    continue
                thread = p.get("id") or thread
                session = p.get("session_id") or thread
                src = p.get("source")
                auto = src == "exec" or p.get("thread_source") == "automation"
                sub = (isinstance(src, dict) and "subagent" in src) or p.get("thread_source") == "subagent"
                has_history = bool(p.get("forked_from_id")) or p.get("subagent_history_start_ordinal") is not None
                continue
            if b'"turn_context"' in head or b'"thread_settings_applied"' in head:
                try:
                    p = json.loads(line).get("payload") or {}
                except ValueError:
                    continue
                p = p.get("thread_settings") or p
                mode = (p.get("collaboration_mode") or {}).get("settings") or {}
                model = p.get("model") or mode.get("model") or model
                continue
            if b'"response_item"' not in head:
                continue
            if has_history and in_burst:
                stats["Codex history replayed from a parent thread (skipped)"] += 1
                continue
            if ms is not None and ms < since_ms:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                stats["unreadable lines"] += 1
                continue
            p = o.get("payload") if isinstance(o.get("payload"), dict) else {}
            ms = ms or to_ms(o.get("timestamp"))
            if ms is None or ms < since_ms:
                continue
            ts = ms_iso(ms)
            if sess is None:
                sess = get_session(store, "codex", session)
                if sub:
                    sess.subagents.add(thread)
                else:
                    sess.flags["auto" if auto else "interactive"] += 1
            agent = "sub" if sub else "main"
            ptype = p.get("type") or ""
            if ptype == "message":
                role = p.get("role")
                texts, images = text_blocks(p.get("content"))
                if role == "assistant":
                    text = "\n".join(t for t in texts if t.strip())
                    if text.strip():
                        sess.model(model)
                        sess.add({"type": "reply", "id": item_id("codex", thread, n), "t": ts, "agent": agent,
                                  "model": model, "text": text})
                elif role == "user":
                    for bi, text in enumerate(texts):
                        if not text.strip():
                            continue
                        kind, by, body = classify_codex_user(text, auto, sub and not first_user_seen)
                        iid = item_id("codex", thread, n, bi)
                        if kind == "injected":
                            if by != "image":
                                sess.add({"type": "injected", "id": iid, "t": ts, "agent": agent, "what": by,
                                          "chars": len(text)})
                                stats["program-written prompts collapsed: " + by] += 1
                            continue
                        body, _ = clean_prompt(body)
                        if ONLY_MARKERS_RE.match(body or ""):
                            sess.add({"type": "injected", "id": iid, "t": ts, "agent": agent, "what": "program-blocks",
                                      "chars": len(text)})
                            continue
                        if not body:
                            continue
                        first_user_seen = True
                        it = {"type": "prompt", "id": iid, "t": ts, "agent": agent, "by": by, "text": body}
                        if images:
                            it["images"] = images
                            images = 0
                        sess.add(it)
                    if images:
                        sess.add({"type": "prompt", "id": item_id("codex", thread, n, "img"), "t": ts, "agent": agent,
                                  "by": "automation" if auto else "person", "text": "[image]", "images": images})
                else:
                    stats["Codex developer/system messages (left out)"] += 1
            elif ptype in CODEX_TOOL_CALLS:
                cid = p.get("call_id") or p.get("id") or "%s:%d" % (thread, n)
                name = p.get("name") or ptype[:-5]
                if p.get("namespace") and p.get("namespace") not in ("functions",):
                    name = "%s.%s" % (p["namespace"], name)
                if "arguments" in p:
                    args = fmt_args(p.get("arguments") or "")
                elif "input" in p:
                    args = fmt_args(p.get("input") or "")
                elif isinstance(p.get("action"), dict):
                    args = fmt_args(p["action"])
                else:
                    args = ""
                name, args = safe_call(name, args)
                sess.add({"type": "tool_call", "id": item_id("codex", "call", cid), "t": ts, "agent": agent,
                          "tool": name, "args": args})
            elif ptype.endswith("_call_output"):
                cid = p.get("call_id") or "%s:%d" % (thread, n)
                out = p.get("output")
                if isinstance(out, list):
                    text = "".join(str(b.get("text") or "") for b in out if isinstance(b, dict))
                elif isinstance(out, dict):
                    text = json.dumps(out)
                else:
                    text = str(out or "")
                sess.add({"type": "tool_result", "id": item_id("codex", "result", cid), "t": ts, "agent": agent,
                          "call": item_id("codex", "call", cid), "ok": result_ok_codex(text), "chars": len(text)})
            elif ptype == "reasoning":
                stats["reasoning blocks (left out)"] += 1
    finally:
        fh.close()
        if proc:
            proc.wait()


# To add an agent: write discover(also) -> [paths] and read(path, since_ms, store, stats), then list it here.
ADAPTERS = {
    "claude-code": (discover_claude, read_claude),
    "codex": (discover_codex, read_codex),
}


# --------------------------------------------------------------------------
# extract
# --------------------------------------------------------------------------

TEXT_FIELDS = ("text", "args", "tool", "model")


def text_size(it):
    limit = ARG_CAP if it["type"] == "tool_call" else AGENT_PROMPT_CAP if it.get("by") == "agent" else PROMPT_CAP \
        if it["type"] == "prompt" else None
    return sum(len((it[k][:limit] if limit else it[k]).encode("utf-8", "ignore")) for k in ("text", "args")
               if isinstance(it.get(k), str))


def session_auto(s):
    if s.harness == "codex":
        return s.flags.get("auto", 0) > 0 and not s.flags.get("interactive", 0)
    entries = [k for k in s.flags if k.startswith("entry:")]
    return bool(entries) and all(k == "entry:sdk-cli" for k in entries)


def cmd_extract(a):
    global SALT, ONLY_ALSO
    ONLY_ALSO = a.only_also
    if a.days < 1 or a.days > MAX_DAYS:
        sys.exit("--days must be between 1 and %d. %d days is the most this tool ever reads." % (MAX_DAYS, MAX_DAYS))
    out = os.path.abspath(a.out)
    for sub in ("sessions", "clean", "chunks", "findings"):
        if os.path.isdir(os.path.join(out, sub)) and os.listdir(os.path.join(out, sub)):
            if not a.force:
                sys.exit("%s already holds a previous run. Delete the folder (rm -r %s) or pass --force to replace it."
                         % (out, a.out))
    for sub in ("sessions", "clean", "chunks", "findings", "local-only"):
        shutil.rmtree(os.path.join(out, sub), ignore_errors=True)
    for f in ("REVIEW_PLAN.json", "applied.json", "extract.json", "manifest.json", "full-logs.zip"):
        try:
            os.remove(os.path.join(out, f))
        except OSError:
            pass
    os.makedirs(os.path.join(out, "sessions"))
    os.makedirs(os.path.join(out, "local-only"))
    SALT = load_salt(a.salt_file)
    t0 = time.time()
    since = window_start_ms(a.days)
    store, stats = {}, collections.Counter()
    files_read = collections.Counter()
    for harness, (discover, read) in ADAPTERS.items():
        paths = discover(a.also_claude if harness == "claude-code" else a.also_codex if harness == "codex" else [])
        for path in paths:
            try:
                if os.path.getmtime(path) * 1000 < since:
                    continue
            except OSError:
                continue
            try:
                read(path, since, store, stats)
                files_read[harness] += 1
            except Exception as exc:     # one unreadable file must not stop the rest
                stats["files that could not be read (%s)" % type(exc).__name__] += 1
        print("  read %d %s log files changed in the window (%.0fs)" % (files_read[harness], harness, time.time() - t0),
              flush=True)

    # Repeated program-written prompts (automations send the same prompt many times) keep their text once.
    first_seen = {}
    sessions = []
    for s in store.values():
        s.auto = session_auto(s)
        s.items.sort(key=lambda i: (i["t"], i["type"] != "prompt"))
        if s.auto:
            for it in s.items:
                if it["type"] == "prompt" and it["by"] == "person":
                    it["by"] = "automation"
        for it in s.items:
            if it["type"] == "prompt" and it["by"] in ("automation", "schedule") and len(it["text"]) > 80:
                h = hashlib.sha256(it["text"].encode("utf-8", "ignore")).hexdigest()
                if h in first_seen and first_seen[h] != it["id"]:
                    it["text"] = "[same text as item %s]" % first_seen[h]
                else:
                    first_seen[h] = it["id"]
        size = sum(text_size(i) for i in s.items)
        has_text = any(i["type"] in ("prompt", "reply", "tool_call") for i in s.items)
        if not has_text:
            stats["sessions with no text in the window (skipped)"] += 1
            continue
        sessions.append((s, size))

    # Newest first; sessions with a prompt the person typed come before automated runs.
    sessions.sort(key=lambda x: (1 if x[0].auto else 0, -to_ms(x[0].items[-1]["t"])))
    budget = int(a.max_mb * 1000 * 1000)
    used = 0
    keep, left = [], collections.Counter()
    left_chars = collections.Counter()
    for s, size in sessions:
        if s.auto and not a.include_automated:
            left["automated runs (codex exec, claude -p), not asked for"] += 1
            left_chars["automated runs (codex exec, claude -p), not asked for"] += size
            continue
        if used + size > budget:
            reason = "automated runs over the size cap" if s.auto else "sessions over the size cap"
            left[reason] += 1
            left_chars[reason] += size
            continue
        used += size
        keep.append(s)

    # The scrub: every text field of every kept item, before anything is written.
    scrubber = Scrubber(identity())
    counts = collections.Counter()
    per_session = {}
    n_items = collections.Counter()
    chars = 0
    t1 = time.time()
    for s in keep:
        c = collections.Counter()
        for it in s.items:
            for k in TEXT_FIELDS:
                if isinstance(it.get(k), str) and it[k]:
                    it[k] = scrubber.scrub(it[k], c)
            if it["type"] == "tool_call":
                it["args"] = cap(it["args"], ARG_CAP)
            elif it["type"] == "prompt":
                it["text"] = cap(it["text"], AGENT_PROMPT_CAP if it["by"] == "agent" else PROMPT_CAP)
        s.models = [scrubber.scrub(m, c) for m in s.models]
        counts.update(c)
        sh = hid("session", "%s:%s" % (s.harness, s.raw))
        per_session[sh] = dict(c)
        header = {"type": "session", "v": SCHEMA, "session": sh, "harness": s.harness,
                  "start": s.items[0]["t"], "end": s.items[-1]["t"], "models": s.models, "auto": bool(s.auto),
                  "subagents": len(s.subagents)}
        with open(os.path.join(out, "sessions", sh + ".jsonl"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps(header, ensure_ascii=False) + "\n")
            for it in s.items:
                fh.write(json.dumps(it, ensure_ascii=False) + "\n")
                n_items[it["type"]] += 1
                chars += sum(len(it[k]) for k in ("text", "args") if isinstance(it.get(k), str))
    scrub_s = time.time() - t1
    with open(os.path.join(out, "local-only", "redactions-by-session.json"), "w") as fh:
        json.dump(per_session, fh, indent=1, sort_keys=True)
    info = {
        "tool": VERSION, "created": ms_iso(int(time.time() * 1000)), "days": a.days,
        "window": {"start": D.date.fromtimestamp(since / 1000).isoformat(), "end": D.date.today().isoformat()},
        "harnesses_read": dict(files_read), "sessions": len(keep), "items": dict(n_items), "characters": chars,
        "text_mb": round(used / 1e6, 2), "est_tokens": int(chars / 2.5),
        "max_mb": a.max_mb, "left_out": {k: {"sessions": v, "mb": round(left_chars[k] / 1e6, 2)} for k, v in left.items()},
        "redactions": dict(counts.most_common()), "notes": dict(stats.most_common()),
        "seconds": round(time.time() - t0, 1), "scrub_seconds": round(scrub_s, 1),
    }
    with open(os.path.join(out, "extract.json"), "w") as fh:
        json.dump(info, fh, indent=1)
    print("\nExtracted %d sessions (%s) from %s to %s." % (len(keep), ", ".join(
        "%d %s" % (sum(1 for s in keep if s.harness == h), h) for h in ADAPTERS), info["window"]["start"], info["window"]["end"]))
    print("  items: %s" % ", ".join("%s %d" % kv for kv in sorted(n_items.items())))
    print("  text: %.1f MB, about %s tokens" % (used / 1e6, "{:,}".format(info["est_tokens"])))
    if left:
        for k, v in left.items():
            print("  left out: %d %s (%.1f MB)" % (v, k, left_chars[k] / 1e6))
    print("  replaced by the scrub: %s" % (", ".join("%s %d" % kv for kv in counts.most_common()) or "nothing"))
    for k, v in stats.most_common():
        print("  note: %s: %d" % (k, v))
    print("Done in %.0fs. Next: python3 full_logs.py chunks %s" % (time.time() - t0, a.out))


# --------------------------------------------------------------------------
# chunks
# --------------------------------------------------------------------------

TAGS = {"person": "P", "schedule": "S", "automation": "S", "agent": "S", "program": "S"}


def read_session(path):
    with open(path, encoding="utf-8") as fh:
        lines = [json.loads(l) for l in fh if l.strip()]
    return lines[0], lines[1:]


def item_view(it):
    """(tag, text) of an item a reviewer must read, or None."""
    if it["type"] == "prompt":
        return TAGS.get(it.get("by"), "S"), it.get("text", "")
    if it["type"] == "reply":
        return "A", it.get("text", "")
    if it["type"] == "tool_call":
        return "T", "%s %s" % (it.get("tool", ""), it.get("args", ""))
    return None


def wrap_lines(text, width=WRAP):
    out = []
    for raw in text.split("\n"):
        raw = raw.rstrip()
        while len(raw) > width:
            cut = raw.rfind(" ", int(width * 0.6), width)
            if cut <= 0:
                cut = width
            out.append(raw[:cut])
            raw = raw[cut:].lstrip(" ") if raw[cut:cut + 1] == " " else raw[cut:]
        out.append(raw)
    while out and not out[-1]:
        out.pop()
    return out or [""]


def session_files(d):
    return sorted(f for f in os.listdir(d) if f.endswith(".jsonl")) if os.path.isdir(d) else []


def cmd_chunks(a):
    root = a.dir
    sdir = os.path.join(root, "sessions")
    files = session_files(sdir)
    if not files:
        sys.exit("No sessions in %s. Run extract first." % sdir)
    # newest session first, the same order extract kept them in
    sess = []
    for f in files:
        header, items = read_session(os.path.join(sdir, f))
        sess.append((header, items))
    sess.sort(key=lambda x: x[0]["end"], reverse=True)
    sess.sort(key=lambda x: 1 if x[0].get("auto") else 0)
    cdir = os.path.join(root, "chunks")
    shutil.rmtree(cdir, ignore_errors=True)
    os.makedirs(cdir)
    os.makedirs(os.path.join(root, "findings"), exist_ok=True)
    limit = a.tokens * CHARS_PER_TOKEN
    chunks = []
    cur = None

    def start():
        return {"lines": [], "ids": [], "sessions": [], "chars": 0}

    def flush(c):
        if not c or not c["ids"]:
            return
        cid = "chunk-%03d" % (len(chunks) + 1)
        last = c["ids"][-1]
        rel = os.path.join("chunks", cid + ".txt")
        with open(os.path.join(root, rel), "w", encoding="utf-8") as fh:
            fh.write("## %s: %d items. Read every line down to the END line. Instructions: FULL_REVIEW.md\n"
                     % (cid, len(c["ids"])))
            for line in c["lines"]:
                fh.write(line + "\n")
            fh.write("## END %s last_id=%s\n" % (cid, last))
        chunks.append({"id": cid, "path": rel, "findings": os.path.join("findings", cid + ".json"),
                       "items": len(c["ids"]), "lines": len(c["lines"]) + 2, "chars": c["chars"],
                       "est_tokens": int(c["chars"] / CHARS_PER_TOKEN), "sessions": c["sessions"],
                       "last_id": last, "ids": c["ids"]})

    for header, items in sess:
        for it in items:
            v = item_view(it)
            if v is None:
                continue
            tag, text = v
            lines = ["%s %s| %s" % (it["id"], tag, seg) for seg in wrap_lines(text)]
            size = sum(len(l) + 1 for l in lines)
            if cur is None or (cur["chars"] + size > limit and cur["ids"]):
                flush(cur)
                cur = start()
            if header["session"] not in cur["sessions"]:
                cur["sessions"].append(header["session"])
                cur["lines"].append("## session %s %s %s" % (header["session"], header["harness"], header["start"][:10]))
            cur["lines"].extend(lines)
            cur["ids"].append(it["id"])
            cur["chars"] += size
    flush(cur)
    total = sum(c["est_tokens"] for c in chunks)
    plan = {"tool": VERSION, "created": ms_iso(int(time.time() * 1000)), "chunk_tokens": a.tokens,
            "est_tokens": total, "chunks": chunks}
    with open(os.path.join(root, "REVIEW_PLAN.json"), "w") as fh:
        json.dump(plan, fh, indent=1)
    print("Wrote %d chunks (%s), about %s tokens of text to review, plus each reviewer's own instructions." % (
        len(chunks), os.path.join(root, "chunks"), "{:,}".format(total)))
    print("Each reviewer writes %s/findings/<chunk>.json. Plan: %s" % (root, os.path.join(root, "REVIEW_PLAN.json")))


# --------------------------------------------------------------------------
# apply
# --------------------------------------------------------------------------

STOPWORDS = set("""
a about above after again against all also am an and any are as at be because been before being below between both but
by can could did do does doing down during each few for from further had has have having he her here hers herself him
himself his how i if in into is it its itself just me more most my myself no nor not now of off on once only or other
our ours out over own same she should so some such than that the their them then there these they this those through to
too under until up very was we were what when where which while who whom why will with would you your yours
yes ok okay file files code test tests data user users name names project projects app api function class error true
false null none new old main src lib index readme json html css js py md txt the model models agent agents session
sessions tool tools prompt reply chat claude codex gpt
""".split())
PUBLIC_TERMS = set("""
anthropic openai google github gitlab vercel netlify cloudflare aws amazon microsoft azure apple meta facebook twitter x
slack discord notion linear stripe python javascript typescript node npm react next nextjs vue svelte tailwind
postgres sqlite redis docker kubernetes linux macos windows ios android chrome firefox safari claude codex gemini gpt
opus sonnet haiku fable grok deepseek qwen kimi mistral llama openrouter huggingface youtube reddit wikipedia
""".split())


def load_plan(root):
    try:
        with open(os.path.join(root, "REVIEW_PLAN.json")) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        sys.exit("No REVIEW_PLAN.json in %s. Run chunks first." % root)


def file_sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


ID_PREFIX_RE = re.compile(r"^[0-9a-f]{12} [PSAT]\| ?")


def validate_findings(root, chunk):
    """(findings dict, None) or (None, reason). The text of findings is never printed."""
    path = os.path.join(root, chunk["findings"])
    if not os.path.isfile(path):
        return None, "no findings file"
    try:
        with open(path, encoding="utf-8") as fh:
            f = json.load(fh)
    except (OSError, ValueError):
        return None, "not valid JSON"
    if not isinstance(f, dict):
        return None, "not a JSON object"
    if f.get("chunk") != chunk["id"]:
        return None, "its \"chunk\" is not %s" % chunk["id"]
    if f.get("last_id") != chunk["last_id"]:
        return None, "its \"last_id\" does not match the END line (the reviewer did not read to the end)"
    rem, drop = f.get("remove", []), f.get("drop", [])
    if not isinstance(rem, list) or not isinstance(drop, list):
        return None, "\"remove\" and \"drop\" must be lists"
    ids = set(chunk["ids"])
    clean = {"remove": [], "drop": [], "rejected": collections.Counter()}
    for r in rem:
        if isinstance(r, str):
            r = {"text": r, "category": "other"}
        if not isinstance(r, dict) or not isinstance(r.get("text"), str):
            return None, "a \"remove\" entry has no \"text\""
        text = ID_PREFIX_RE.sub("", r["text"]).strip()
        cat = r.get("category") if r.get("category") in CATEGORIES else "other"
        if len(text) < 3:
            clean["rejected"]["shorter than 3 characters"] += 1
            continue
        if len(text) > 2000:
            clean["rejected"]["longer than 2000 characters"] += 1
            continue
        if text.lower() in STOPWORDS:
            clean["rejected"]["a common word"] += 1
            continue
        if MARKER_RE.fullmatch(text) or not MARKER_RE.sub("", text).strip(" .,:;-_/@"):
            clean["rejected"]["an existing marker"] += 1
            continue
        clean["remove"].append({"text": text, "category": cat, "public": text.lower() in PUBLIC_TERMS})
    for d in drop:
        if isinstance(d, str):
            d = {"id": d, "category": "other"}
        if not isinstance(d, dict) or d.get("id") not in ids:
            clean["rejected"]["drop id not in this chunk"] += 1
            continue
        clean["drop"].append({"id": d["id"], "category": d.get("category") if d.get("category") in CATEGORIES else "other"})
    return clean, None


def removal_regex(text):
    parts = [re.escape(p) for p in text.split()]
    body = r"\s+".join(parts)
    if re.match(r"[A-Za-z0-9]", text[0]):
        body = r"(?<![A-Za-z0-9])" + body       # "_" and "-" count as boundaries: Khalil also goes from khalil_bench
    if re.match(r"[A-Za-z0-9]", text[-1]):
        body = body + r"(?![A-Za-z0-9])"
    return re.compile(body, re.I)


def apply_removals(text, rules, counts):
    """Replace every rule's match, leaving existing [REDACTED:...] markers alone (unless the finding includes one)."""
    if not text or not rules:
        return text
    for cat, rx in rules:
        if "REDACTED" in rx.pattern or "REMOVED" in rx.pattern:
            text, n = rx.subn("[REMOVED:%s]" % cat, text)
            if n:
                counts[cat] += n
    rules = [r for r in rules if "REDACTED" not in r[1].pattern and "REMOVED" not in r[1].pattern]
    pieces = MARKER_RE.split(text)
    markers = MARKER_RE.findall(text)
    out = []
    for i, piece in enumerate(pieces):
        for cat, rx in rules:
            piece, n = rx.subn("[REMOVED:%s]" % cat, piece)
            if n:
                counts[cat] += n
        out.append(piece)
        if i < len(markers):
            out.append(markers[i])
    return "".join(out)


def cmd_apply(a):
    root = a.dir
    plan = load_plan(root)
    sdir, cdir = os.path.join(root, "sessions"), os.path.join(root, "clean")
    status = {}
    global_rules, local_rules, drops = [], collections.defaultdict(list), {}
    rejected = collections.Counter()
    shas = {}
    seen_text = set()
    for ch in plan["chunks"]:
        f, why = validate_findings(root, ch)
        if f is None:
            status[ch["id"]] = why
            continue
        status[ch["id"]] = "reviewed"
        shas[ch["id"]] = file_sha(os.path.join(root, ch["findings"]))
        rejected.update(f["rejected"])
        for r in f["remove"]:
            key = (r["text"].lower(), r["public"] and ch["id"])
            if key in seen_text:
                continue
            seen_text.add(key)
            rule = (r["category"], removal_regex(r["text"]))
            if r["public"]:
                for iid in ch["ids"]:
                    local_rules[iid].append(rule)
            else:
                global_rules.append(rule)
        for d in f["drop"]:
            drops[d["id"]] = d["category"]
    unreviewed = [c for c in plan["chunks"] if status[c["id"]] != "reviewed"]
    drop_sessions = set()
    if a.drop_unreviewed:
        for c in unreviewed:
            drop_sessions.update(c["sessions"])
    global_rules.sort(key=lambda r: -len(r[1].pattern))     # longer phrases first
    shutil.rmtree(cdir, ignore_errors=True)
    os.makedirs(cdir)
    removed, dropped = collections.Counter(), collections.Counter()
    kept_sessions = 0
    for fname in session_files(sdir):
        header, items = read_session(os.path.join(sdir, fname))
        if header["session"] in drop_sessions:
            continue
        out = []
        for it in items:
            if it["id"] in drops:
                dropped[drops[it["id"]]] += 1
                continue
            rules = global_rules + local_rules.get(it["id"], [])
            for k in ("text", "args", "tool"):
                if isinstance(it.get(k), str):
                    it[k] = apply_removals(it[k], rules, removed)
            out.append(it)
        header["models"] = [apply_removals(m, global_rules, removed) for m in header.get("models", [])]
        with open(os.path.join(cdir, fname), "w", encoding="utf-8") as fh:
            fh.write(json.dumps(header, ensure_ascii=False) + "\n")
            for it in out:
                fh.write(json.dumps(it, ensure_ascii=False) + "\n")
        kept_sessions += 1
    applied = {"tool": VERSION, "created": ms_iso(int(time.time() * 1000)),
               "chunks": {c["id"]: ("dropped: " + status[c["id"]]) if c["id"] in [u["id"] for u in unreviewed]
                          and a.drop_unreviewed else status[c["id"]] for c in plan["chunks"]},
               "findings_sha": shas, "dropped_sessions": sorted(drop_sessions), "sessions_kept": kept_sessions,
               "removed": dict(removed), "dropped_items": dict(dropped), "rejected_findings": dict(rejected),
               "rules": {"global": len(global_rules), "chunk_only_public_names": sum(1 for k in seen_text if k[1])}}
    with open(os.path.join(root, "applied.json"), "w") as fh:
        json.dump(applied, fh, indent=1)
    nrev = sum(1 for v in status.values() if v == "reviewed")
    print("Findings: %d of %d chunks reviewed." % (nrev, len(plan["chunks"])))
    for c in unreviewed:
        print("  %s: %s%s" % (c["id"], status[c["id"]], " -> its %d session(s) left out" % len(c["sessions"])
                               if a.drop_unreviewed else ""))
    print("Applied %d removal rules: %s replacements (%s); %d items dropped." % (
        len(global_rules), sum(removed.values()), ", ".join("%s %d" % kv for kv in removed.most_common()) or "none",
        sum(dropped.values())))
    if rejected:
        print("Findings not used: %s" % ", ".join("%s %d" % kv for kv in rejected.most_common()))
    print("Wrote %d sessions to %s. Next: python3 full_logs.py verify %s" % (kept_sessions, cdir, root))
    if unreviewed and not a.drop_unreviewed:
        print("Some chunks have no valid findings file, so verify will FAIL. Rerun their reviewers, or pass "
              "--drop-unreviewed to leave their sessions out.")


def cmd_pending(a):
    """Chunks that still need a reviewer: no findings file, or one that does not validate."""
    plan = load_plan(a.dir)
    todo = []
    for ch in plan["chunks"]:
        f, why = validate_findings(a.dir, ch)
        if f is None:
            todo.append((ch, why))
    print("%d of %d chunks reviewed, %d to go." % (len(plan["chunks"]) - len(todo), len(plan["chunks"]), len(todo)))
    for ch, why in todo:
        print("  %s  chunk: %s  findings: %s  (%s)" % (ch["id"], os.path.join(a.dir, ch["path"]),
                                                       os.path.join(a.dir, ch["findings"]), why))


# --------------------------------------------------------------------------
# verify
# --------------------------------------------------------------------------

HEADER_KEYS = {"type": str, "v": int, "session": str, "harness": str, "start": str, "end": str, "models": list,
               "auto": bool, "subagents": int}
ITEM_KEYS = {
    "prompt": {"type", "id", "t", "agent", "by", "text", "images"},
    "reply": {"type", "id", "t", "agent", "model", "text"},
    "tool_call": {"type", "id", "t", "agent", "tool", "args"},
    "tool_result": {"type", "id", "t", "agent", "call", "ok", "chars"},
    "injected": {"type", "id", "t", "agent", "what", "chars"},
}
HEX12 = re.compile(r"^[0-9a-f]{12}$")
HEX16 = re.compile(r"^[0-9a-f]{16}$")
TS_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def check_item(it):
    keys = ITEM_KEYS.get(it.get("type"))
    if keys is None:
        return "unknown item type"
    if set(it) - keys:
        return "unexpected field"
    if not HEX12.match(str(it.get("id", ""))) or not TS_RE.match(str(it.get("t", ""))):
        return "bad id or time"
    if it.get("agent") not in ("main", "sub"):
        return "bad agent"
    if it["type"] == "prompt" and it.get("by") not in TAGS:
        return "bad prompt source"
    for k in ("text", "args", "tool", "model", "what"):
        if k in it and not isinstance(it[k], str):
            return "non-text %s" % k
    for k in ("chars", "images"):
        if k in it and not isinstance(it[k], int):
            return "non-number %s" % k
    if it["type"] == "tool_result" and (it.get("ok") not in (True, False, None) or not HEX12.match(str(it.get("call", "")))):
        return "bad tool result"
    return None


def run_verify(root, quiet=False):
    """Returns (ok, problems, stats)."""
    problems = []
    plan_path = os.path.join(root, "REVIEW_PLAN.json")
    if not os.path.isfile(plan_path):
        return False, ["no REVIEW_PLAN.json (run chunks)"], {}
    plan = load_plan(root)
    try:
        with open(os.path.join(root, "applied.json")) as fh:
            applied = json.load(fh)
    except (OSError, ValueError):
        return False, ["no applied.json (run apply)"], {}
    cdir, sdir = os.path.join(root, "clean"), os.path.join(root, "sessions")
    dropped_sessions = set(applied.get("dropped_sessions", []))
    reviewed_ids = set()
    for ch in plan["chunks"]:
        st = applied.get("chunks", {}).get(ch["id"], "")
        if st.startswith("dropped"):
            if not set(ch["sessions"]) <= dropped_sessions:
                problems.append("%s: marked dropped but its sessions are still in clean/" % ch["id"])
            continue
        f, why = validate_findings(root, ch)
        if f is None:
            problems.append("%s: %s" % (ch["id"], why))
            continue
        if applied.get("findings_sha", {}).get(ch["id"]) != file_sha(os.path.join(root, ch["findings"])):
            problems.append("%s: findings changed after apply ran (run apply again)" % ch["id"])
            continue
        reviewed_ids.update(ch["ids"])
    src = set(session_files(sdir))
    cln = set(session_files(cdir))
    for extra in sorted(cln - src):
        problems.append("clean/%s: not a session extract wrote" % extra)
    for f in sorted(set(os.listdir(cdir)) - cln if os.path.isdir(cdir) else []):
        problems.append("clean/%s: unexpected file" % f)
    for missing in sorted(src - cln):
        if missing[:-6] not in dropped_sessions:
            problems.append("sessions/%s: missing from clean/ (run apply again)" % missing)
    scrubber = Scrubber(identity())
    id_rx = identity_patterns(identity())
    stats = collections.Counter()
    found_cred = collections.Counter()
    found_id = collections.Counter()
    for fname in sorted(cln):
        path = os.path.join(cdir, fname)
        with open(path, encoding="utf-8") as fh:
            for n, raw in enumerate(fh, 1):
                if not raw.strip():
                    continue
                try:
                    o = json.loads(raw)
                except ValueError:
                    problems.append("clean/%s line %d: not valid JSON" % (fname, n))
                    continue
                where = "clean/%s line %d" % (fname, n) if n == 1 else "clean/%s item %s" % (fname, o.get("id", "?"))
                if n == 1:
                    if o.get("type") != "session" or set(o) != set(HEADER_KEYS) or not HEX16.match(str(o.get("session"))) \
                            or o["session"] + ".jsonl" != fname or o.get("harness") not in ADAPTERS:
                        problems.append("%s: bad session header" % where)
                        continue
                    stats["sessions"] += 1
                else:
                    bad = check_item(o)
                    if bad:
                        problems.append("%s: %s" % (where, bad))
                        continue
                    stats["items"] += 1
                    if item_view(o) is not None and o["id"] not in reviewed_ids:
                        problems.append("%s: text that no reviewed chunk covered" % where)
                # the deterministic scan, on every string in the line
                strings = [v for v in o.values() if isinstance(v, str)] + [m for m in o.get("models", []) if isinstance(m, str)]
                for s in strings:
                    c = collections.Counter()
                    scrubber.scrub(s, c)
                    for kind, k in c.items():
                        found_cred[kind] += k
                        problems.append("%s: still matches the scrub rule %s (%d)" % (where, kind, k))
                low = raw
                for kind, rx in id_rx:
                    k = len(rx.findall(low))
                    if k:
                        found_id[kind] += k
                        problems.append("%s: contains this machine's %s (%d)" % (where, kind, k))
    stats["scrub matches"] = sum(found_cred.values())
    stats["identity matches"] = sum(found_id.values())
    return not problems, problems, stats


def cmd_verify(a):
    ok, problems, stats = run_verify(a.dir)
    print("Checked %d sessions, %d items." % (stats.get("sessions", 0), stats.get("items", 0)))
    if not ok:
        print("\nFAIL")
        for p in problems[:60]:
            print("  - %s" % p)
        if len(problems) > 60:
            print("  ... and %d more" % (len(problems) - 60))
        sys.exit(1)
    print("\nPASS: every chunk was reviewed, no credential shape and no identity string of this machine was found.")


# --------------------------------------------------------------------------
# preview and pack
# --------------------------------------------------------------------------

def cmd_preview(a):
    d = os.path.join(a.dir, "clean")
    if not session_files(d):
        d = os.path.join(a.dir, "sessions")
        print("(apply has not run yet: showing the scrubbed extract, before the review)\n")
    files = session_files(d)
    picks = []
    for f in files:
        header, items = read_session(os.path.join(d, f))
        if any(i["type"] == "prompt" and i.get("by") == "person" for i in items):
            picks.append((header, items))
    if not picks:
        picks = [read_session(os.path.join(d, f)) for f in files]
    picks.sort(key=lambda x: x[0]["end"], reverse=True)
    if len(picks) > a.n:
        step = (len(picks) - 1) / float(a.n - 1) if a.n > 1 else 0
        picks = [picks[int(round(i * step))] for i in range(a.n)]
    for header, items in picks:
        print("--- %s session, %s, %d items" % (header["harness"], header["start"][:10], len(items)))
        shown = 0
        for it in items:
            v = item_view(it)
            if v is None or v[0] == "T":
                continue
            who = {"P": "person", "S": "program/agent", "A": "agent"}[v[0]]
            text = re.sub(r"\s+", " ", v[1]).strip()
            print("  %s: %s" % (who, cap(text, a.chars)))
            shown += 1
            if shown >= 4:
                break
        print()


def cmd_pack(a):
    root = a.dir
    ok, problems, stats = run_verify(root)
    if not ok:
        print("verify FAILS (%d problems), so nothing was packed. Run: python3 full_logs.py verify %s" % (len(problems), root))
        sys.exit(1)
    with open(os.path.join(root, "applied.json")) as fh:
        applied = json.load(fh)
    with open(os.path.join(root, "extract.json")) as fh:
        info = json.load(fh)
    try:
        with open(os.path.join(root, "local-only", "redactions-by-session.json")) as fh:
            per_session = json.load(fh)
    except (OSError, ValueError):
        per_session = {}
    plan = load_plan(root)
    cdir = os.path.join(root, "clean")
    files = session_files(cdir)
    items, chars, days, harn, red = collections.Counter(), 0, set(), collections.Counter(), collections.Counter()
    for f in files:
        header, its = read_session(os.path.join(cdir, f))
        harn[header["harness"]] += 1
        red.update(per_session.get(header["session"], {}))
        for it in its:
            items[it["type"]] += 1
            chars += sum(len(it[k]) for k in ("text", "args") if isinstance(it.get(k), str))
            days.add(D.datetime.fromtimestamp(to_ms(it["t"]) / 1000).date().isoformat())
    reviewed = sum(1 for v in applied["chunks"].values() if v == "reviewed")
    manifest = {
        "tool": VERSION, "schema": SCHEMA, "created": ms_iso(int(time.time() * 1000)),
        "days": info.get("days"), "window": info.get("window"), "active_days": len(days),
        "harnesses": dict(harn), "sessions": len(files), "items": dict(items), "characters": chars,
        "redactions": dict(red.most_common()),
        "review": {"chunks": len(plan["chunks"]), "reviewed": reviewed,
                   "chunks_dropped": len(plan["chunks"]) - reviewed, "sessions_dropped": len(applied.get("dropped_sessions", [])),
                   "removed": applied.get("removed", {}), "items_dropped": sum(applied.get("dropped_items", {}).values()),
                   "reviewer": a.reviewer or ""},
        "left_out_by_size_cap": info.get("left_out", {}),
    }
    mpath = os.path.join(root, "manifest.json")
    with open(mpath, "w") as fh:
        json.dump(manifest, fh, indent=1)
    zpath = os.path.join(root, "full-logs.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(mpath, "manifest.json")
        for f in files:
            z.write(os.path.join(cdir, f), "sessions/" + f)
    print("PASS. Packed %d sessions, %s items, %s characters, %d active days." % (
        len(files), "{:,}".format(sum(items.values())), "{:,}".format(chars), len(days)))
    print("  %s (%s bytes)\n  %s" % (zpath, "{:,}".format(os.path.getsize(zpath)), mpath))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("extract", help="read the logs, scrub, write sessions/")
    s.add_argument("--out", required=True)
    s.add_argument("--days", type=int, default=MAX_DAYS, help="1 to 7 (default 7)")
    s.add_argument("--max-mb", type=float, default=DEFAULT_MAX_MB, help="cap on text kept, in MB (default 25)")
    s.add_argument("--also-claude", action="append", default=[], help="another Claude Code projects folder")
    s.add_argument("--also-codex", action="append", default=[], help="another Codex sessions folder")
    s.add_argument("--salt-file", default=SALT_FILE, help=argparse.SUPPRESS)
    s.add_argument("--force", action="store_true", help="replace a previous run in the same folder")
    s.add_argument("--include-automated", action="store_true",
                   help="also keep automated runs (codex exec, claude -p), after the person's own sessions")
    s.add_argument("--only-also", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_extract)
    s = sub.add_parser("chunks", help="split sessions into review chunks")
    s.add_argument("dir")
    s.add_argument("--tokens", type=int, default=CHUNK_TOKENS, help="about this many tokens per chunk (default 40000)")
    s.set_defaults(fn=cmd_chunks)
    s = sub.add_parser("pending", help="list chunks that have no valid findings file yet")
    s.add_argument("dir")
    s.set_defaults(fn=cmd_pending)
    s = sub.add_parser("apply", help="apply the reviewers' findings, write clean/")
    s.add_argument("dir")
    s.add_argument("--drop-unreviewed", action="store_true", help="leave out sessions of chunks with no valid findings")
    s.set_defaults(fn=cmd_apply)
    s = sub.add_parser("verify", help="PASS or FAIL")
    s.add_argument("dir")
    s.set_defaults(fn=cmd_verify)
    s = sub.add_parser("preview", help="print a few cleaned excerpts")
    s.add_argument("dir")
    s.add_argument("--n", type=int, default=3)
    s.add_argument("--chars", type=int, default=300)
    s.set_defaults(fn=cmd_preview)
    s = sub.add_parser("pack", help="zip clean/ and write manifest.json, only after verify passes")
    s.add_argument("dir")
    s.add_argument("--reviewer", help="the model the reviewers used, recorded in manifest.json")
    s.set_defaults(fn=cmd_pack)
    a = p.parse_args()
    global SALT
    if a.cmd != "extract":
        SALT = load_salt()
    a.fn(a)


if __name__ == "__main__":
    main()
