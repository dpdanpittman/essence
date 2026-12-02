#!/usr/bin/env python3
"""essence-reread: puts one chosen landscape (the person's action rules) back in front of the agent at set points
of a session, so the rules are read again instead of fading over a long session.

  (a) session start and after a compaction  -> mode `start`  (SessionStart hook, matcher startup|compact)
  (b) the context window first reaches 33%  -> mode `prompt` (UserPromptSubmit hook)
  (c) the context window first reaches 66%  -> mode `prompt`

The marks are a setting (ESSENCE_REREAD_MARKS, default "33,66"). A compaction resets the window, so the marks can
fire again after one. Each mark fires once per compaction cycle; if several are crossed at once, one print counts
for all of them.

Why compute the percentage: the status line gets the context percentage, hooks do not. So mode `prompt` reads the
session transcript (the hook JSON on stdin has `transcript_path`) and takes the most recent main-chain assistant
entry's `message.usage`: input_tokens + cache_read_input_tokens + cache_creation_input_tokens.

Window size, in order: ESSENCE_REREAD_WINDOW; 1,000,000 if the model id has `[1m]`, if usage in this transcript
ever passed 200k, or if this model was seen past 200k in an earlier transcript (remembered in the state file;
`learn` mode seeds that from recent transcripts); otherwise 200,000. If the window is found to be 1M part-way
through, marks that fired under the 200k guess and are not reached under 1M are cleared.

Hook output is capped at 10,000 characters by Claude Code; longer output is moved to a file and the agent sees only
a short preview. So when the header plus the landscape would pass ESSENCE_REREAD_MAX_CHARS (default 9500), the
hook prints only the header and an instruction to read the whole file with the Read tool.

Settings (environment variables):
  ESSENCE_DIR             default ~/.claude/essence (the state file lives here)
  ESSENCE_REREAD_FILE     default $ESSENCE_DIR/landscapes/action-rules.md (the landscape to re-read)
  ESSENCE_REREAD_MARKS    default "33,66" (percent of the context window, whole numbers from 1 to 100)
  ESSENCE_REREAD_WINDOW   default unset (the context window in tokens; unset means the guess above)
  ESSENCE_REREAD_MAX_CHARS default 9500 (the most it prints inline)
  ESSENCE_PERSON          default "the person" (used in the header)

State: $ESSENCE_DIR/reread-state.json: scan offsets, token counts, fired marks, models seen past 200k. No
conversation text. At most 100 transcripts, written atomically.
A missing or empty landscape prints nothing. Always exits 0, never blocks a prompt. Standard library only.

Usage: essence-reread.py start | prompt | learn
"""
import glob, json, os, sys, tempfile

HOME = os.path.expanduser("~")
DIR = os.environ.get("ESSENCE_DIR") or os.path.join(HOME, ".claude", "essence")
LANDSCAPE = os.environ.get("ESSENCE_REREAD_FILE") or os.path.join(DIR, "landscapes", "action-rules.md")
STATE = os.path.join(DIR, "reread-state.json")
PERSON = os.environ.get("ESSENCE_PERSON") or "the person"
SMALL, LARGE = 200_000, 1_000_000
DEFAULT_MARKS = (33, 66)
DEFAULT_MAX_CHARS = 9500
SUMMARY = "This session is being continued from a previous conversation"
SUMMARY_B = SUMMARY.encode()
NOTE = "This note is from a hook, not from the user."


def parse_marks(raw):
    """Pure. "33,66" -> (33, 66). Whole numbers from 1 to 100, comma or space separated, sorted, no repeats.
    Anything else, or nothing valid, gives the defaults."""
    if not isinstance(raw, str) or not raw.strip():
        return DEFAULT_MARKS
    out = set()
    for part in raw.replace(",", " ").split():
        try:
            v = int(part)
        except ValueError:
            return DEFAULT_MARKS
        if not 1 <= v <= 100:
            return DEFAULT_MARKS
        out.add(v)
    return tuple(sorted(out)) or DEFAULT_MARKS


def parse_max_chars(raw):
    try:
        v = int(str(raw).strip())
        return v if v > 0 else DEFAULT_MAX_CHARS
    except Exception:
        return DEFAULT_MAX_CHARS


MARKS = parse_marks(os.environ.get("ESSENCE_REREAD_MARKS", ""))
MAX_CHARS = parse_max_chars(os.environ.get("ESSENCE_REREAD_MAX_CHARS", DEFAULT_MAX_CHARS))


def shown(path):
    """A path as the reader types it: ~/... instead of the full home folder."""
    return "~" + path[len(HOME):] if HOME and HOME != "/" and path.startswith(HOME + os.sep) else path


def landscape_text(limit=None):
    """The landscape's text, or None when it is missing, unreadable, not a file or blank. With `limit`, reads at
    most limit + 1 characters, so a huge file is never read whole."""
    try:
        if not os.path.isfile(LANDSCAPE):
            return None
        with open(LANDSCAPE, encoding="utf-8", errors="replace") as f:
            text = f.read(limit + 1) if limit else f.read()
    except Exception:
        return None
    if "\x00" in text:          # a binary file is not a landscape
        return None
    return text if text.strip() else None


def emit(header):
    text = landscape_text(MAX_CHARS)
    if text is None:
        return
    name = shown(LANDSCAPE)
    body = text.rstrip()
    out = f"{header}\n\n----- {name} -----\n{body}\n----- end of landscape -----\n"
    if len(text) > MAX_CHARS or len(out) > MAX_CHARS:
        out = (f"{header}\n\nThe landscape is too long to print here (hook output is capped). "
               f"Read the whole file now with the Read tool: {name}\n")
    sys.stdout.write(out)


def usage_total(u):
    try:
        return int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0) \
            + int(u.get("cache_creation_input_tokens") or 0)
    except Exception:
        return 0


def scan(path, start, cur, peak, model):
    """Read complete lines from `start`. Returns (offset, cur, peak, model, compacted).
    cur  = context tokens per the newest main-chain assistant entry (0 right after a compaction),
    peak = highest such count ever seen in this transcript, model = newest model id seen."""
    compacted = False
    with open(path, "rb") as f:
        f.seek(start)
        pos = start
        for raw in f:
            if not raw.endswith(b"\n"):
                break
            pos += len(raw)
            head = raw[:8000]
            if SUMMARY_B in head or b"isCompactSummary" in head:
                try:
                    o = json.loads(raw)
                    c = (o.get("message") or {}).get("content")
                    if o.get("type") == "user" and (o.get("isCompactSummary") or
                                                    (isinstance(c, str) and c.lstrip().startswith(SUMMARY))):
                        compacted, cur = True, 0
                        continue
                except Exception:
                    pass
            if b'"assistant"' not in raw or b'"usage"' not in raw:
                continue
            try:
                o = json.loads(raw)
            except Exception:
                continue
            if not isinstance(o, dict) or o.get("type") != "assistant" or o.get("isSidechain") or o.get("agentId"):
                continue
            msg = o.get("message") or {}
            if not isinstance(msg, dict):
                continue
            u = msg.get("usage") or {}
            n = usage_total(u) if isinstance(u, dict) else 0
            if n <= 0:                      # synthetic or error entries carry no usage
                continue
            cur, peak = n, max(peak, n)
            m = msg.get("model")
            if isinstance(m, str) and m and not m.startswith("<"):
                model = m
    return pos, cur, peak, model, compacted


def window_for(peak, model, big_models):
    env = os.environ.get("ESSENCE_REREAD_WINDOW", "").strip()
    if env:
        try:
            v = int(float(env))
            if v > 0:
                return v
        except Exception:
            pass
    if peak > SMALL or "[1m]" in (model or "") or (model and model in big_models):
        return LARGE
    return SMALL


def decide(fired, pct, marks=None):
    """Pure. fired = marks already fired this cycle. Returns (new fired, the marks newly crossed)."""
    marks = MARKS if marks is None else marks
    new = [m for m in marks if pct >= m and m not in fired]
    return sorted(set(fired) | set(new)), new


def load_state():
    try:
        with open(STATE) as f:
            st = json.load(f)
        if isinstance(st, dict):
            st.setdefault("t", {})
            st.setdefault("big_models", [])
            if isinstance(st["t"], dict) and isinstance(st["big_models"], list):
                return st
    except Exception:
        pass
    return {"t": {}, "big_models": []}


def save_state(st):
    st["t"] = dict(list(st["t"].items())[-100:])
    st["big_models"] = st["big_models"][-50:]
    d = os.path.dirname(STATE) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".reread-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(st, f)
        os.replace(tmp, STATE)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def also(rest):
    """' (this also covers the 33% mark)' for the smaller marks crossed in the same step, or ''."""
    if not rest:
        return ""
    words = " and ".join(f"{m}%" for m in rest)
    return f" (this also covers the {words} mark{'s' if len(rest) > 1 else ''})"


def prompt_mode(stdin_text):
    try:
        data = json.loads(stdin_text) if stdin_text.strip() else {}
    except Exception:
        return
    path = data.get("transcript_path") if isinstance(data, dict) else None
    if not isinstance(path, str) or not path or not os.path.isfile(path):
        return
    st = load_state()
    fresh = {"scan": 0, "cur": 0, "peak": 0, "model": "", "win": 0, "fired": []}
    t = st["t"].pop(path, None)                 # pop and reinsert keeps the newest transcripts at the end
    if not isinstance(t, dict):
        t = dict(fresh)
    t = {**fresh, **t}
    size = os.path.getsize(path)
    if t["scan"] > size:                        # the file is shorter than last time: start over
        t = dict(fresh)
    t["scan"], t["cur"], t["peak"], t["model"], compacted = scan(path, t["scan"], t["cur"], t["peak"], t["model"])
    if compacted:
        t["fired"] = []
    big = st["big_models"]
    if t["peak"] > SMALL and t["model"] and t["model"] not in big:
        big.append(t["model"])
    win = window_for(t["peak"], t["model"], big)
    pct = 100.0 * t["cur"] / win
    if t["win"] and win != t["win"]:            # window changed (a 200k guess became 1M): drop marks not reached
        t["fired"] = [m for m in t["fired"] if pct >= m]
    t["win"] = win
    t["fired"], new = decide(t["fired"], pct)
    st["t"][path] = t
    save_state(st)
    if new and landscape_text(MAX_CHARS):
        top = max(new)
        rest = sorted(m for m in new if m != top)
        emit(f"[Landscape re-read] Context is at {pct:.0f}% of the {win // 1000}k window, past the {top}% mark"
             f"{also(rest)}. Re-read {PERSON}'s action rules below and keep acting by them. " + NOTE)


def learn_mode(limit=30):
    """Not for hooks: seed big_models from the newest transcripts (the installer runs it once)."""
    st = load_state()
    files = sorted(glob.glob(os.path.join(HOME, ".claude", "projects", "*", "*.jsonl")),
                   key=os.path.getmtime, reverse=True)
    for p in files[:limit]:
        try:
            _, _, peak, model, _ = scan(p, 0, 0, 0, "")
        except Exception:
            continue
        if peak > SMALL and model and model not in st["big_models"]:
            st["big_models"].append(model)
    save_state(st)
    print("models seen past 200k context: " + (", ".join(st["big_models"]) or "none"))


def main(argv):
    try:
        mode = argv[1] if len(argv) > 1 else ""
        if mode == "start":
            emit(f"[Landscape re-read] Session start: read {PERSON}'s action rules below before you reply, "
                 "and act by them. " + NOTE)
        elif mode == "prompt":
            prompt_mode(sys.stdin.read(4_000_000))
        elif mode == "learn":
            learn_mode()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    try:
        main(sys.argv)
    except BaseException:
        pass
    sys.exit(0)
