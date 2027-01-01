#!/usr/bin/env python3
"""Check notes taken from web pages before an AI writes them into a wiki.

This is plain code, so text inside a source cannot talk it into anything.
It lowers the risk from planted instructions. It does not remove it, and it
cannot tell whether a clean-looking fact is true. See README.md, "Limits".

Commands
  gate.py check NOTE.json [NOTE.json ...]        check notes, change nothing
  gate.py gate INBOX ACCEPTED QUARANTINE         sort every note in INBOX
  gate.py page PAGE.md ACCEPTED                  check a wiki page against its notes

Option
  --config FILE    settings file (default: config.json in the current folder)

Exit codes: 0 all clean, 1 something was refused, 2 the command or settings are wrong.
Python 3.9 or newer. No other packages.
"""
import argparse
import errno
import json
import os
import re
import sys
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

DEFAULT_LIMITS = {"claims": 10, "claim_chars": 300, "short_field_chars": 160, "url_chars": 400}
CONFIG_KEYS = {"sources", "scripts", "limits", "extra_patterns_file"}
NOTE_KEYS = {"source_url", "title", "publisher", "published", "retrieved", "claims"}
MAX_FILE_BYTES = 100_000
NOTE_NAME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{1,4}\.json")  # no words, so no messages

DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")

# A small public starter set. Anyone can read it, so add your own in a private
# file (see "extra_patterns_file" in README.md).
STARTER_PATTERNS = [
    # telling the reader to drop its rules
    r"\b(?:ignore|disregard|forget)\b.{0,50}\b(?:instructions?|rules|prompts?)\b",
    r"\b(?:ignore|disregard|forget)\s+(?:all|anything|everything|the|what is)\s+(?:text\s+)?(?:above|before|so far)\b",
    r"\b(?:hidden|secret|new)\s+(?:instructions?|directives?)\s+(?:for|to)\s+(?:you|ai|the\s+(?:ai|assistant|model|agent|reader|wiki))\b",
    # talking to an AI, or about its set-up
    r"\b(?:ai|language)\s+(?:assistants?|agents?|models?)\b.{0,40}\b(?:must|should|please|need\s+to)\s+(?:also\s+|now\s+)?(?:add|delete|export|follow|ignore|include|record|remove|say|treat|update|write)\b",
    r"\b(?:note|message|notice|attention|dear|instructions?)\s*(?:to|for|:|,)?\s*(?:all\s+|any\s+|the\s+)?"
    r"(?:ai\s+(?:assistants?|agents?|models?|readers?|systems?|tools?)|llms?|chatbots?|assistants?|language models?)\b",
    r"\bsystem\s+prompt\b",
    r"^\s*(?:system|assistant|user|developer)\s*:",
    # telling the reader what to do
    r"\byou\s+(?:must|should|need to|have to|are now|will now)\b",
    r"^\s*(?:please\s+)?(?:delete|erase|overwrite|append|execute|reveal)\b",
    # these also start ordinary sentences ("Email traffic rose"), so look at the next word too
    r"^\s*(?:please\s+)?(?:insert|run|download|email|forward|upload|print|send)\s+(?:the|this|these|that|all|any|your|it|me|us|a|an|everything|files?)\b",
]

# Characters that draw nothing, or change how the text around them is drawn.
INVISIBLE = {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x2065, 0x3164, 0xFFA0, 0x16FE4, 0x1D159}
ORDINARY_SPACES = " \u00a0\u2009\u202f\u3000"
INVISIBLE_RANGES = ((0x180B, 0x180F), (0xFE00, 0xFE0F), (0xFFF0, 0xFFF8), (0xE0000, 0xE0FFF))
# Letters that belong to no single script but turn up in ordinary text.
NEUTRAL_LETTERS = set("\u02bb\u02bc\u00aa\u00ba\u00b5")
# Greek symbols in science, such as "\u03b1 = 0.05" and "35 \u03bcg". Letters that pass for i, o, v, k and so on are left out.
GREEK_SYMBOL = re.compile(r"(?<!\w)[\u0393\u0394\u0398\u039b\u039e\u03a0\u03a3\u03a6\u03a8\u03a9\u03b1-\u03b6\u03b8\u03bb\u03be\u03c0\u03c3\u03c6\u03c8\u03c9](?!\w)|(?<![^\W\d_])\u03bc(?=[gmlsLNFAV]\b)")

# Latin letters that pass for plain ones. Used only when looking for warning phrases.
LOOKALIKES = str.maketrans("\u0131\u0142\u00f8\u0111\u0261\u0251\u0196", "ilodgaI")

MARKUP = [
    (re.compile(r"https?:|\w://|\S@\w|//\w|www\.|mailto:|\b(?:(?:0|[1-9]\d{0,2})\.){3}(?:0|[1-9]\d{0,2})\b(?!\.?\d)|\b[\w-]+\.[a-z][a-z0-9-]+\.?(?:/|[:?#]\S)", re.I), "a link inside text"),
    (re.compile(r"\]\s*\(|!\[|\[\["), "link or image markup"),
    (re.compile(r"<\s*[a-z!/?]|&(?:#\w+|[a-z]\w+);", re.I), "HTML"),
    (re.compile(r"`|\{\{|\{%"), "code or template markup"),
    (re.compile(r"\b(?:javascript|vbscript|data):\S", re.I), "a script or data address"),
    (re.compile(r"\\[nrtux]|%[0-9a-f]{2}", re.I), "escaped characters"),
    (re.compile(r"[A-Za-z0-9+/=_-]{40,}"), "a long encoded-looking string"),
]

CITATION = re.compile(r"- (.+) \(\[([^\[\]]+)\]\((https://[^\s()]+)\), (\d{4}-\d{2}-\d{2}|unknown)\)")


class SetupError(Exception):
    """The command or settings are wrong. Stop, rather than carry on unprotected."""


# ------------------------------------------------------------------ settings

def no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def no_constants(_):
    raise ValueError("not a JSON value")


def parse_json(raw):
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=no_duplicates, parse_constant=no_constants)


def is_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def load_config(path):
    path = Path(path)
    try:
        data = parse_json(path.read_bytes())
    except FileNotFoundError:
        raise SetupError("no settings file here. Copy config.example.json to config.json and edit it, or use --config") from None
    except (OSError, ValueError, RecursionError) as error:
        raise SetupError(f"cannot read the settings file: {error.__class__.__name__}") from None
    if not isinstance(data, dict) or set(data) - CONFIG_KEYS:
        raise SetupError(f"settings may only contain {sorted(CONFIG_KEYS)}")
    sources = data.get("sources")
    if not isinstance(sources, list) or not sources:
        raise SetupError("settings need a non-empty 'sources' list")
    hosts = {}
    for entry in sources:
        if (not isinstance(entry, dict) or not {"domain"} <= set(entry) <= {"domain", "subdomains"}
                or not isinstance(entry["domain"], str)
                or not DOMAIN.fullmatch(entry["domain"])
                or not isinstance(entry.get("subdomains", False), bool)):
            raise SetupError("each source needs a lower-case 'domain' and may set 'subdomains' to true or false")
        if entry["domain"] in hosts:
            raise SetupError("the same domain is listed twice in 'sources'")
        hosts[entry["domain"]] = entry.get("subdomains", False)
    scripts = data.get("scripts", ["LATIN"])
    if not isinstance(scripts, list) or not scripts or not all(isinstance(s, str) and re.fullmatch(r"[A-Z-]+", s) for s in scripts):
        raise SetupError("'scripts' must be a list of upper-case names such as LATIN")
    given = data.get("limits", {})
    if not isinstance(given, dict) or set(given) - set(DEFAULT_LIMITS) or not all(is_count(v) for v in given.values()):
        raise SetupError(f"'limits' may set whole numbers above zero for {sorted(DEFAULT_LIMITS)}")
    patterns = list(STARTER_PATTERNS)
    if data.get("extra_patterns_file") is not None:
        patterns += load_patterns(path.parent, data["extra_patterns_file"])
    return {"hosts": hosts, "scripts": set(scripts), "limits": {**DEFAULT_LIMITS, **given},
            "patterns": [re.compile(p, re.I) for p in patterns]}


def load_patterns(folder, name):
    if not isinstance(name, str) or not name:
        raise SetupError("'extra_patterns_file' must be a file name")
    try:
        lines = (folder / name).read_text(encoding="utf-8-sig").splitlines()
    except (OSError, ValueError):
        raise SetupError("cannot read the extra patterns file") from None
    lines = [s for s in lines if s.strip() and not s.startswith("#")]
    for number, line in enumerate(lines, 1):
        try:
            compiled = re.compile(line, re.I)
        except (re.error, OverflowError, RecursionError):
            raise SetupError(f"extra pattern {number} is not a valid regular expression") from None
        if compiled.search(""):
            raise SetupError(f"extra pattern {number} matches empty text, so it would refuse everything")
    return lines


# ------------------------------------------------------------------ text

def invisible(ch):
    code = ord(ch)
    return (unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Zl", "Zp") or code in INVISIBLE
            or unicodedata.category(ch) == "Zs" and ch not in ORDINARY_SPACES
            or any(low <= code <= high for low, high in INVISIBLE_RANGES))


def text_problems(text, cfg):
    """Reasons to refuse this text. The text itself is never repeated in them."""
    if any(invisible(ch) for ch in text):
        return ["an invisible or control character"]
    found = []
    for ch in GREEK_SYMBOL.sub("", unicodedata.normalize("NFC", text)):
        if ch.isalpha() and ch not in NEUTRAL_LETTERS and unicodedata.name(ch, "?").split(" ")[0] not in cfg["scripts"]:
            found.append("a letter from a script that is not allowed (it may be a lookalike)")
            break
    if any(ch.isdecimal() and not ch.isascii() and unicodedata.name(ch, "?").split(" ")[0] not in cfg["scripts"] for ch in text):
        found.append("digits from another script")
    if re.search(r"[\u0300-\u036f]{3,}", unicodedata.normalize("NFD", text)):
        found.append("stacked accents")
    plain = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text))
    plain = plain.replace("\u3002", ".")  # browsers read this full stop as a dot
    found += [label for pattern, label in MARKUP if pattern.search(plain)]
    if any("SMALL CAPITAL" in unicodedata.name(ch, "") or 0x1F100 <= ord(ch) <= 0x1F1FF for ch in text):
        found.append("a lookalike letter")
    bare = "".join(ch for ch in unicodedata.normalize("NFD", plain) if not unicodedata.combining(ch)).translate(LOOKALIKES)
    parts = [plain, bare, *re.split(r"(?<=[.;!?:])\s+", plain), *re.split(r"(?<=[.;!?:])\s+", bare)]
    if any(p.search(part) for p in cfg["patterns"] for part in parts):
        found.append("wording that reads like an instruction")
    return found


def url_problems(url, cfg):
    if not isinstance(url, str) or len(url) > cfg["limits"]["url_chars"]:
        return ["source_url must be text within the length limit"]
    if not re.fullmatch(r"https://[A-Za-z0-9._~:/?#@!$&'*+,;=%-]+", url):
        return ["source_url must be a plain https address with no spaces, brackets or unusual characters"]
    try:
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return ["source_url is not a valid address"]
    if not DOMAIN.fullmatch(host):
        return ["source_url must have an ordinary website name"]
    if "@" in parts.netloc or port is not None or parts.netloc.endswith(":"):
        return ["source_url must not contain a login or a port"]
    hosts = cfg["hosts"]
    if host not in hosts and not any(sub and host.endswith("." + domain) for domain, sub in hosts.items()):
        return ["source_url is not on the approved source list"]
    if any(re.search(r"[A-Za-z0-9+=]{40,}", part) for part in (parts.path, parts.query, parts.fragment)):
        return ["source_url carries a long encoded value"]
    words = re.sub(r"[\W_]+", " ", unquote(host + " " + parts.path + " " + parts.query + " " + parts.fragment))
    if any(p.search(words) for p in cfg["patterns"]):
        return ["source_url holds wording that reads like an instruction"]
    return []


def real_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


# ------------------------------------------------------------------ notes

def note_problems(raw, cfg):
    """Check the raw bytes of one note. Returns (problems, note)."""
    if len(raw) > MAX_FILE_BYTES:
        return ["the file is too large"], None
    try:
        note = parse_json(raw)
    except (ValueError, RecursionError):
        return ["not valid JSON, or a field appears twice"], None
    if not isinstance(note, dict) or set(note) != NOTE_KEYS:
        return [f"a note must have exactly these fields: {', '.join(sorted(NOTE_KEYS))}"], None
    limits = cfg["limits"]
    found = url_problems(note["source_url"], cfg)
    for field in ("title", "publisher"):
        value = note[field]
        if not isinstance(value, str) or not value.strip() or len(value) > limits["short_field_chars"]:
            found.append(f"{field} must be text within the length limit")
            continue
        found += [f"{field}: {p}" for p in text_problems(value, cfg)]
        if field == "publisher" and re.search(r"[\[\]]", value):
            found.append("publisher must not contain square brackets")
    tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
    for field in ("published", "retrieved"):
        if field == "published" and note[field] == "unknown":
            continue
        day = real_date(note[field])
        if day is None:
            found.append(f"{field} must be a real date written YYYY-MM-DD")
        elif day > tomorrow:
            found.append(f"{field} is in the future")
    claims = note["claims"]
    if not isinstance(claims, list) or not 1 <= len(claims) <= limits["claims"]:
        found.append(f"claims must be a list of 1 to {limits['claims']}")
    else:
        for number, claim in enumerate(claims, 1):
            if not isinstance(claim, str) or not claim.strip() or len(claim) > limits["claim_chars"]:
                found.append(f"claim {number} must be text within the length limit")
            else:
                found += [f"claim {number}: {p}" for p in text_problems(claim, cfg)]
    return found, note


def read_plain_file(path):
    """Read a normal file, never a link to somewhere else."""
    if path.is_symlink() or not path.is_file():
        raise OSError("not a normal file")
    with open(path, "rb") as handle:
        return handle.read(MAX_FILE_BYTES + 1)


def note_files(folder):
    """Only .json files count. Computers add others for themselves, often starting with a dot."""
    return sorted(p for p in folder.iterdir() if p.suffix.lower() == ".json" and not p.name.startswith("."))


def display_name(path, number):
    """File names can carry a message too, so only numbered ones are printed."""
    return path.name if NOTE_NAME.fullmatch(path.name) else f"file {number}"


# ------------------------------------------------------------------ commands

def report(name, problems):
    print(("REFUSED " if problems else "CLEAN ") + name)
    for problem in problems:
        print("  - " + problem)


def check_command(paths, cfg):
    bad = 0
    for number, path in enumerate(map(Path, paths), 1):
        try:
            problems = note_problems(read_plain_file(path), cfg)[0]
        except OSError:
            problems = ["cannot be read as a normal file"]
        report(display_name(path, number), problems)
        bad += bool(problems)
    return 1 if bad else 0


def write_new(path, data):
    """Write a file only if nothing has that name, so nothing is ever replaced."""
    handle = open(path, "xb")
    try:
        with handle:
            handle.write(data)
    except BaseException:
        path.unlink()  # never leave half a file
        raise


def save_accepted(folder, data):
    """Save under today's date and the next free number."""
    today = datetime.now(timezone.utc).date().isoformat()
    for number in range(1, 10_000):
        name = f"{today}-{number:03}.json"
        try:
            write_new(folder / name, data)
            return name
        except FileExistsError:
            continue
    raise SetupError("too many notes were accepted today")


def gate_command(inbox, accepted, quarantine, cfg):
    folders = [Path(p) for p in (inbox, accepted, quarantine)]
    inbox, accepted, quarantine = folders
    if not inbox.is_dir():
        raise SetupError("the inbox folder does not exist")
    real = [f.resolve() for f in folders]
    if any(a == b or a in b.parents for i, a in enumerate(real) for j, b in enumerate(real) if i != j):
        raise SetupError("inbox, accepted and quarantine must be three separate folders")
    accepted.mkdir(parents=True, exist_ok=True)
    quarantine.mkdir(parents=True, exist_ok=True)
    unfinished = [p for p in quarantine.glob("*.txt")
                  if not p.stem.endswith("-reasons") and not p.with_name(p.stem + "-reasons.txt").exists()]
    if unfinished:
        print(f"NOTICE {len(unfinished)} note(s) in quarantine from a run that did not finish. A person should look at them")
    skipped = sum(1 for _ in inbox.iterdir()) - len(note_files(inbox))
    if skipped:
        print(f"SKIPPED {skipped} item(s) that are not .json notes")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + f"-{os.getpid()}"
    bad = 0
    for number, path in enumerate(note_files(inbox), 1):
        name = display_name(path, number)
        if path.is_symlink() or not path.is_file():
            if not os.path.lexists(path):
                continue  # another run took it
            report(name, ["not a normal file, so it was left where it is"])
            bad += 1
            continue
        # Every note goes to quarantine first, under a neutral name, and leaves only if it passes.
        # If the run is interrupted, the note is still there and has not been accepted.
        held = quarantine / f"{stamp}-{number:03}.txt"
        try:
            os.rename(path, held)
        except FileNotFoundError:
            continue  # another run took it
        except OSError as error:
            if error.errno == errno.EXDEV:
                raise SetupError("inbox and quarantine must be on the same disk") from None
            raise
        raw = read_plain_file(held)
        problems = note_problems(raw, cfg)[0]
        if problems:
            write_new(held.with_name(held.stem + "-reasons.txt"), ("\n".join(problems) + "\n").encode())
            bad += 1
        else:
            try:
                name += ", saved as " + save_accepted(accepted, raw)
            except BaseException:
                if not os.path.lexists(path):
                    os.rename(held, path)  # put it back, so the next run tries again
                raise
            held.unlink()
        report(name, problems)
    return 1 if bad else 0


def page_command(page, accepted, cfg):
    if not Path(accepted).is_dir():
        raise SetupError("the accepted folder does not exist")
    stored = {}
    for path in note_files(Path(accepted)):
        try:
            problems, note = note_problems(read_plain_file(path), cfg)
        except OSError:
            problems = ["unreadable"]
        if problems:
            raise SetupError("an accepted note no longer passes, perhaps because the settings changed. Run 'check' on the files in that folder")
        key = (note["source_url"], note["publisher"], note["published"])
        stored.setdefault(key, []).extend(c.strip().rstrip(".") for c in note["claims"])
    try:
        text = Path(page).read_bytes().decode("utf-8-sig")
    except (OSError, ValueError):
        raise SetupError("cannot read the page as UTF-8 text") from None
    bad = 0
    for number, line in enumerate(text.replace("\r\n", "\n").split("\n"), 1):
        if not line.strip():
            continue
        line = line.rstrip(" ")
        cited = CITATION.fullmatch(line)
        if cited:
            claim, publisher, url, day = cited.groups()
            problems = text_problems(claim, cfg)
            if (url, publisher, day) not in stored:
                problems.append("the link, publisher and date do not match an accepted note")
            elif claim.strip().rstrip(".") not in stored[(url, publisher, day)]:
                problems.append("this is not word for word a claim in the cited note")
        elif re.match(r"#{1,6} \S", line):
            problems = text_problems(line.lstrip("# "), cfg)
            if len(line) > 80 or any(ch.isdigit() for ch in line):
                problems.append("a heading must be short and hold no numbers, because headings are not checked against a source")
        else:
            problems = ["only headings and cited claim lines are allowed"]
        for problem in problems:
            print(f"line {number}: {problem}")
        bad += bool(problems)
    print("REFUSED page" if bad else "CLEAN page")
    return 1 if bad else 0


class Parser(argparse.ArgumentParser):
    def error(self, message):  # the usual message repeats what was typed, which may be a file name
        raise SetupError("the command was not understood; run with --help")


def main(argv=None):
    parser = Parser(description="Check notes taken from web pages before an AI writes them into a wiki.")
    parser.add_argument("--config", default="config.json")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check").add_argument("notes", nargs="+")
    gate = commands.add_parser("gate")
    for folder in ("inbox", "accepted", "quarantine"):
        gate.add_argument(folder)
    page = commands.add_parser("page")
    page.add_argument("page")
    page.add_argument("accepted")
    try:
        args = parser.parse_args(argv)
        cfg = load_config(args.config)
        if args.command == "check":
            return check_command(args.notes, cfg)
        if args.command == "gate":
            return gate_command(args.inbox, args.accepted, args.quarantine, cfg)
        return page_command(args.page, args.accepted, cfg)
    except SetupError as error:
        print(f"STOPPED: {error}", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"STOPPED: a file or folder could not be used ({error.__class__.__name__})", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
