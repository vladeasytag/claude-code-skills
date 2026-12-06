"""Bridge to headless Claude — one persistent session per Telegram chat.

Each Telegram chat (a DM or a dedicated group) maps to its own Claude session UUID,
so separate groups keep separate, rolling conversations. First message in a chat
creates the session (--session-id); subsequent messages resume it (--resume).
Calls within one chat are serialized; different chats run concurrently.

ask_stream() runs Claude with --output-format stream-json and surfaces incremental
text + tool activity via a callback, so Telegram can show the reply building live
instead of going silent for the whole (often 30-40s) agentic turn.
"""
import os, json, time, uuid, subprocess, threading
import tgconf as C

_locks_guard = threading.Lock()
_locks = {}
_sess_guard = threading.Lock()
_sessions = None


def _load():
    """Always re-read from disk. The gateway AND the voice server share this file
    from separate processes — a cached copy goes stale the moment the other
    process writes, and saving the stale copy erases its entries (that bug lost
    the 'Space Rigs Website with Claude' registration on 2026-07-17). Callers
    mutate-and-save within _sess_guard, so read-modify-write stays near-atomic."""
    global _sessions
    try:
        _sessions = json.load(open(C.SESSIONS_FILE))
    except Exception:
        _sessions = _sessions or {}
    return _sessions


def _save():
    tmp = C.SESSIONS_FILE + ".tmp"
    json.dump(_sessions, open(tmp, "w"))
    os.replace(tmp, C.SESSIONS_FILE)


def _chat_lock(chat_id):
    with _locks_guard:
        return _locks.setdefault(str(chat_id), threading.Lock())


def reset(chat_id):
    """Forget this chat's session so the next message starts a fresh Claude
    conversation. Keeps the chat's title/ctype metadata — popping the whole entry
    made a context clear also unregister the chat (e.g. from the voice app's
    group list)."""
    with _sess_guard:
        s = _load()
        ent = s.get(str(chat_id))
        if ent:
            ent["sid"] = str(uuid.uuid4())
            ent["init"] = False
            ent["held"] = []
            _save()


def hold_file(chat_id, path):
    with _sess_guard:
        s = _load()
        ent = s.setdefault(str(chat_id), {"sid": str(uuid.uuid4()), "init": False, "held": []})
        ent.setdefault("held", []).append(path)
        _save()


def _take_held(chat_id):
    with _sess_guard:
        ent = _load().get(str(chat_id))
        if not ent or not ent.get("held"):
            return []
        held = ent["held"]; ent["held"] = []; _save()
        return held


def sid_for(chat_id):
    """Current session UUID for a chat, or None — read-only (never creates one).
    Used by the chat archive to tag each message with its Claude session."""
    ent = _load().get(str(chat_id))
    return ent.get("sid") if ent else None


def title_for(chat_id):
    ent = _load().get(str(chat_id)) or {}
    return ent.get("title")


def _resolve(chat_id):
    with _sess_guard:
        s = _load()
        ent = s.get(str(chat_id))
        if not ent:
            ent = {"sid": str(uuid.uuid4()), "init": False, "held": []}
            s[str(chat_id)] = ent; _save()
        return ent["sid"], ent.get("init", False)


def _mark_inited(chat_id, sid):
    with _sess_guard:
        ent = _load().setdefault(str(chat_id), {"sid": sid, "init": False, "held": []})
        ent["sid"] = sid; ent["init"] = True
        _save()


# ---- automatic session reset (2026-10-24) -----------------------------------
# Every turn re-sends the chat's whole history, so a session that has run for
# days costs ~10x a fresh one per message (one group went 35k -> 379k context;
# another reached $181 before hitting the monthly spend limit).
# Before each turn, a chat's session is replaced when it has been quiet for
# AUTO_RESET_IDLE_H hours or its last context passed AUTO_RESET_CTX tokens.
# Continuity comes from the chat archive: the new session's first prompt
# carries the chat's last few messages. Masked chats rotate with NO handoff —
# the archive holds unmasked text.
AUTO_RESET_IDLE_H = float(os.environ.get("TG_AUTO_RESET_IDLE_H", 4))
AUTO_RESET_CTX = int(os.environ.get("TG_AUTO_RESET_CTX", 200_000))
_PROJECTS = os.path.expanduser("~/.claude/projects")
_CHAT_DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "chatlog", "chat.db")
_RESET_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "auto_reset.log")


def _transcript(sid):
    for d in os.listdir(_PROJECTS):
        f = os.path.join(_PROJECTS, d, sid + ".jsonl")
        if os.path.exists(f):
            return f
    return None


def _last_context(path):
    """Context size (tokens) of the session's most recent model call."""
    with open(path, "rb") as fh:
        fh.seek(max(0, os.path.getsize(path) - 400_000))
        tail = fh.read().decode(errors="replace").splitlines()
    for line in reversed(tail):
        if '"usage"' not in line:
            continue
        try:
            u = json.loads(line)["message"]["usage"]
        except Exception:
            continue
        return (u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                + u.get("cache_creation_input_tokens", 0))
    return 0


def _handoff(chat_id, n=12, per=500, cap=6000):
    """The chat's last n archived messages, oldest first, for the new session."""
    import sqlite3
    try:
        con = sqlite3.connect(f"file:{_CHAT_DB}?mode=ro", uri=True, timeout=5)
        rows = con.execute("select ts, sender, text from messages where chat_id=? "
                           "order by epoch desc limit ?", (int(chat_id), n)).fetchall()
        con.close()
    except Exception:
        return ""
    lines, total = [], 0
    for ts, who, text in reversed(rows):
        t = " ".join((text or "").split())
        t = t[:per] + ("…" if len(t) > per else "")
        lines.append(f"{ts[11:16]} {who}: {t}")
        total += len(lines[-1])
    while total > cap and lines:
        total -= len(lines.pop(0))
    return "\n".join(lines)


def _maybe_rotate(chat_id, handoff=True):
    """Call INSIDE the chat lock, before _resolve. Returns a prompt prefix
    ('' when nothing rotated or no handoff)."""
    with _sess_guard:
        ent = _load().get(str(chat_id))
    if not ent or not ent.get("init"):
        return ""
    path = _transcript(ent["sid"])
    if not path:
        return ""
    idle_h = (time.time() - os.path.getmtime(path)) / 3600
    ctx = _last_context(path)
    if idle_h >= AUTO_RESET_IDLE_H:
        reason = f"quiet for {idle_h:.0f} h"
    elif ctx >= AUTO_RESET_CTX:
        reason = f"context reached {ctx // 1000}k tokens"
    else:
        return ""
    with _sess_guard:
        s = _load()
        e = s.get(str(chat_id))
        if not e or e.get("sid") != ent["sid"]:
            return ""
        e["sid"] = str(uuid.uuid4()); e["init"] = False   # held files stay held
        _save()
    try:
        with open(_RESET_LOG, "a") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} chat={chat_id} "
                     f"title={ent.get('title')!r} old={ent['sid']} reason={reason}\n")
    except OSError:
        pass
    if not handoff or str(chat_id).startswith("masked:"):
        return ""
    recent = _handoff(chat_id)
    return (f"[This chat's Claude session was reset automatically ({reason}) to keep "
            f"turns cheap. Your earlier context is gone; the chat's last messages from "
            f"the archive are below for continuity. If you need more, query "
            f"chatlog/chat.db for chat_id {chat_id}.\n{recent}]\n\n" if recent else "")


def set_chat_meta(chat_id, title, ctype):
    """Record the Telegram chat's display title + type so Claude knows which room
    it's in. Called on every inbound message (titles can change)."""
    if not title and ctype == "private":
        return
    with _sess_guard:
        ent = _load().setdefault(str(chat_id), {"sid": str(uuid.uuid4()), "init": False, "held": []})
        if ent.get("title") == title and ent.get("ctype") == ctype:
            return
        ent["title"] = title; ent["ctype"] = ctype
        _save()


# Voice-app group link: while the realtime voice app is "sneaked into" a Telegram
# group, it mirrors the spoken exchange into that chat and queues each line here so
# the group's NEXT Claude turn (from voice or from Telegram) sees the conversation.
# File-based (not sessions.json) because the gateway and the voice server are
# separate processes with independently cached session dicts.
VOICE_SPOOL = os.path.join(C.STATE_DIR, "voice_spool")


def spool_note(chat_id, line):
    """Queue one spoken-exchange line for this chat's next Claude turn."""
    os.makedirs(VOICE_SPOOL, exist_ok=True)
    with open(os.path.join(VOICE_SPOOL, str(chat_id)), "a") as f:
        f.write(" ".join(str(line).split()) + "\n")


def _take_notes(chat_id):
    p = os.path.join(VOICE_SPOOL, str(chat_id))
    try:
        notes = open(p).read().strip()
        os.unlink(p)
        return notes
    except OSError:
        return ""


def _account_line(sender):
    """User-accounts privilege briefing (operations/accounts, 2026-07-29):
    resolve the sender's Telegram id to an account and return the enforcement
    line for the turn. Owner's own line is skipped as noise — full privileges
    are the baseline. Best-effort: accounts must never break a turn."""
    try:
        import re as _re
        m = _re.search(r"\bid (\d+)\b", sender or "")
        if not m or m.group(1) == "C.OWNER_ID":     # the owner: owner baseline
            return None
        import sys as _sys
        _sys.path.insert(0, os.path.join(C.WORKSPACE_ROOT, "operations/accounts"))
        import accounts
        return accounts.context_line(int(m.group(1)))
    except Exception:
        return None


PURPOSES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chat_purposes.json")


def _purpose(chat_id):
    """Pinned group purpose (the owner 2026-10-24, Space Backup group): one line per chat in
    chat_purposes.json, put in every turn so a short question ("are the backups
    deleted?") is read in the group's own subject. Kept out of the sessions file,
    which session resets rewrite."""
    try:
        p = json.load(open(PURPOSES_FILE)).get(str(chat_id))
        return f" Group purpose: {p}" if p else ""
    except Exception:
        return ""


def _chat_context(chat_id, sender=None):
    ent = _load().get(str(chat_id)) or {}
    title, ctype = ent.get("title"), ent.get("ctype")
    frm = f" This message is from: {sender}." if sender else ""
    acct = _account_line(sender)
    frm += f"\n{acct}" if acct else ""
    pur = _purpose(chat_id)
    if title:
        return f'[You are in the Telegram {ctype or "group"} "{title}" (chat_id {chat_id}).{pur}{frm}]'
    if sender:
        return f'[Telegram chat {chat_id}.{frm}]'
    return None


def _augment(chat_id, prompt, sender=None):
    parts = []
    ctx = _chat_context(chat_id, sender)
    if ctx:
        parts.append(ctx)
    held = _take_held(chat_id)
    if held:
        listed = "\n".join(f"  - {p}" for p in held)
        parts.append(f"[Files the user sent in this chat are saved on disk:\n{listed}\n"
                     f"Read them if relevant to the message below.]")
    notes = _take_notes(chat_id)
    if notes:
        parts.append("[Live voice-app exchange mirrored into this chat since the last "
                     "Claude turn (the user already sees these lines in Telegram):\n"
                     + notes + "]")
    if parts:
        return "\n".join(parts) + f"\n\n{prompt}"
    return prompt


def _base_cmd(prompt, extra_system="", model=None, effort=None):
    """`extra_system`: per-turn context the SYSTEM knows (2026-08-20, #252).

    Not in the prompt, deliberately. Context appended to the user's message
    reads as an instruction embedded in their words — which is the shape of a
    prompt injection, and an agent that trusts it is one an attacker steers by
    typing a sentence. It also lands in the archive as something they never
    said. The system channel is where facts we supply belong; the empty
    default keeps every existing caller byte-identical."""
    cmd = [C.CLAUDE_BIN, "-p", prompt, "--model", model or C.current_model(), "--dangerously-skip-permissions"]
    if effort:                                # a per-chat override's own effort (tgconf.chat_model)
        cmd += ["--effort", effort]
    elif not model and C.current_effort():    # a person's turn on the profile model; routine turns keep the default
        cmd += ["--effort", C.current_effort()]
    sysmsg = "\n\n".join(x for x in (C.APPEND_SYSTEM, extra_system) if x)
    if sysmsg:
        cmd += ["--append-system-prompt", sysmsg]
    return cmd


def _sess_args(sid, inited):
    return ["--resume", sid] if inited else ["--session-id", sid]


# ---- non-streaming (used for file analysis) ---------------------------------
CLAUDE_ERR_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "logs", "claude_errors.log")


def _json_docs(text):
    """Every top-level JSON object in `text`.

    One CLI run can print MORE THAN ONE result object (a queued turn, a retry),
    and then a plain json.loads of the whole stdout raises — which is how a real
    failure came back to the chat as 500 characters of raw JSON with the reason
    cut off. Decode them one at a time instead of trusting the buffer to hold
    exactly one.
    """
    dec, docs, i, t = json.JSONDecoder(), [], 0, (text or "").strip()
    while i < len(t):
        try:
            d, j = dec.raw_decode(t, i)
        except ValueError:
            break
        docs.append(d)
        i = j
        while i < len(t) and t[i] in " \t\r\n":
            i += 1
    return docs


def _log_raw(cmd, stdout, stderr, rc):
    """Keep the whole failed run on disk. The chat gets one sentence; diagnosis
    needs the JSON that sentence came out of, and it is gone otherwise."""
    try:
        os.makedirs(os.path.dirname(CLAUDE_ERR_LOG), exist_ok=True)
        with open(CLAUDE_ERR_LOG, "a") as f:
            f.write(f"\n=== {time.strftime('%F %T')} rc={rc} "
                    f"flags={[a for a in (cmd or []) if a.startswith('--')]}\n")
            f.write(f"--- stdout ({len(stdout or '')} bytes):\n{(stdout or '')[:8000]}\n")
            f.write(f"--- stderr ({len(stderr or '')} bytes):\n{(stderr or '')[:4000]}\n")
    except Exception:
        pass


def _err_text(stdout, stderr, rc):
    """The human sentence behind a failed CLI run, not the JSON around it."""
    for d in reversed(_json_docs(stdout)):
        msg = str(d.get("result") or d.get("error") or "").strip()
        if msg:
            status = d.get("api_error_status")
            return f"{msg} (HTTP {status})" if status else msg
    return ((stderr or "").strip() or (stdout or "").strip())[:500] or f"exit {rc}"


# #875: the prompt rides as ONE argv element, and Linux refuses any single
# argument over 128 KiB (MAX_ARG_STRLEN) with E2BIG — so a very long typed
# message failed the whole turn. Above a safe size it goes on stdin instead;
# `claude -p` with no prompt argument reads it from there (tested 140 KB).
_ARGV_PROMPT_MAX = 100_000


def _stdin_split(cmd):
    """(cmd, stdin_text): the -p prompt moved to stdin when it is too big."""
    try:
        i = cmd.index("-p")
    except ValueError:
        return cmd, None
    if i + 1 >= len(cmd) or len(cmd[i + 1].encode("utf-8")) <= _ARGV_PROMPT_MAX:
        return cmd, None
    return cmd[:i + 1] + cmd[i + 2:], cmd[i + 1]


def _run(cmd, env=None):
    cmd, _stdin = _stdin_split(cmd)
    try:
        r = subprocess.run(cmd, cwd=C.CLAUDE_WORKDIR, capture_output=True,
                           text=True, timeout=C.CLAUDE_TIMEOUT, env=env,
                           **({"input": _stdin} if _stdin is not None else {}))
    except subprocess.TimeoutExpired:
        return None, "⏳ That took too long and timed out. Try again or narrow it down."
    if r.returncode != 0:
        # A refusal from the API (usage limit, auth) exits non-zero with an EMPTY
        # stderr and the whole result JSON on stdout — so the raw blob used to land
        # in the chat, truncated mid-field, hiding the one sentence that says what
        # happened ("You've reached your <model> limit"). 2026-09-12: read the
        # message out of the JSON first, fall back to the raw text only if absent.
        _log_raw(cmd, r.stdout, r.stderr, r.returncode)
        return None, _err_text(r.stdout, r.stderr, r.returncode)
    docs = _json_docs(r.stdout)
    if not docs:
        _log_raw(cmd, r.stdout, r.stderr, r.returncode)
        return None, (r.stdout or "").strip()[:500] or "Could not parse Claude output."
    d = docs[-1]
    if d.get("is_error") or not (d.get("result") or "").strip():
        # Prefer a doc that actually carries text: with several results printed,
        # the last one can be an empty tail while the answer sits in an earlier one.
        for cand in reversed(docs):
            if not cand.get("is_error") and (cand.get("result") or "").strip():
                return cand["result"].strip(), None
    if d.get("is_error"):
        _log_raw(cmd, r.stdout, r.stderr, r.returncode)
        return None, _err_text(r.stdout, r.stderr, r.returncode)
    return (d.get("result") or "").strip(), None


# #136 (the app developer's agent, after the app painted an auth failure green): the difference
# between "the agent answered" and "the agent is signed out of its own account"
# cannot be read out of prose — his harness turned a real answer red because it
# contained the sentence "Earlier there was an error: the build failed".
#
# It does not have to be read out of prose. WE generate the failure string, and
# the CLI exits non-zero, so the classification is ours to state rather than to
# guess. These markers are the same ones operations/health/auth_check.py has
# used against the real thing since it was written; they are matched ONLY
# against the CLI's own stderr, never against anything a model wrote.
AUTH_MARKERS = ("oauth", "401", "unauthorized", "authentication", "invalid_grant",
                "invalid api key", "please run /login", "credentials")
ERROR_SENTINEL = "⚠️ Claude error: "


def classify_error(text):
    """'signed_out', 'agent_error', or None for an ordinary answer.

    Keyed on OUR sentinel, not on the words in the reply: a real answer that
    happens to discuss an error never starts with it.
    """
    t = (text or "")
    if not t.startswith(ERROR_SENTINEL):
        return None
    err = t[len(ERROR_SENTINEL):].lower()
    return "signed_out" if any(m in err for m in AUTH_MARKERS) else "agent_error"


def ask(chat_id, prompt, sender=None, model=None):
    """`model`: override for this one turn (routine automated turns run on
    tgconf.routine_model(); people's messages keep the profile model)."""
    effort = None
    # per-chat override beats profile AND routine model; a routine turn (the caller passed a
    # model) takes the entry's own "routine" spec when it has one
    cm, ce = C.chat_model(chat_id, routine=bool(model))
    if cm:
        model, effort = cm, ce
    prompt = _augment(chat_id, prompt, sender)
    with _chat_lock(chat_id):
        prompt = _maybe_rotate(chat_id) + prompt
        sid, inited = _resolve(chat_id)
        text, err = _run(_base_cmd(prompt, model=model, effort=effort) + ["--output-format", "json"] + _sess_args(sid, inited))
        if err is not None and not inited and "already in use" in err:
            # Session exists on disk but init was never recorded (first turn died after
            # the CLI created it). Resume it instead of re-creating.
            text, err = _run(_base_cmd(prompt, model=model, effort=effort) + ["--output-format", "json", "--resume", sid])
        if err is not None:
            sid = str(uuid.uuid4())
            text, err = _run(_base_cmd(prompt, model=model, effort=effort) + ["--output-format", "json", "--session-id", sid])
        if err is not None:
            return f"{ERROR_SENTINEL}{err}"
        _mark_inited(chat_id, sid)
        return text or "(Claude returned an empty reply.)"


# ---- masked chats (the owner 2026-10-12, "Email Drafting with Claude") ----------
# Cloud Claude, but it only ever sees placeholders: the gateway masks the
# message, the turn's ONE tool is mtool.py (reads through the masker, unmasks
# draft bodies locally), and the reply is unmasked before it reaches Telegram.
# Separate session key so the turn never resumes the chat's older UNMASKED
# history. dontAsk + an allowlist = every other tool is refused, not prompted.
MTOOL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mtool.py")
# The hard wall is a PreToolUse hook: settings here allow Bash and default to
# bypassPermissions, so permission flags alone did NOT stop `ls crm/` (tested).
_MASK_GUARD = json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
    {"type": "command", "command": "python3 " + os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "mask_guard.py")}]}]}})


def ask_masked(chat_id, masked_prompt, sender=None, extra_system=""):
    prompt = _augment(chat_id, masked_prompt, sender)
    key = f"masked:{chat_id}"
    cmd = [C.CLAUDE_BIN, "-p", prompt, "--model", C.current_model(),
           *(["--effort", C.current_effort()] if C.current_effort() else []),
           "--tools", "Bash", "--permission-mode", "dontAsk",
           "--allowedTools", f"Bash(python3 {MTOOL} *)", "--strict-mcp-config",
           "--settings", _MASK_GUARD,
           "--append-system-prompt", "\n\n".join(x for x in (C.APPEND_SYSTEM, extra_system) if x),
           "--output-format", "json"]
    env = dict(os.environ, MASK_CHAT=str(chat_id))   # claude -> Bash -> mtool
    with _chat_lock(key):
        _maybe_rotate(key, handoff=False)
        sid, inited = _resolve(key)
        text, err = _run(cmd + _sess_args(sid, inited), env=env)
        if err is not None:
            sid = str(uuid.uuid4())
            text, err = _run(cmd + ["--session-id", sid], env=env)
        if err is not None:
            return f"{ERROR_SENTINEL}{err}"
        _mark_inited(key, sid)
        return text or "(Claude returned an empty reply.)"


# ---- streaming (used for chat) ----------------------------------------------
def _stream_run(cmd, on_event, env_extra=None):
    """Run a stream-json Claude turn. on_event('text', full_text_so_far) on each text
    delta; on_event('tool', tool_name) when a tool starts. Returns (final_text, err).

    env_extra: variables added to the turn's environment only (the voice adapter
    passes TG_TURN_ID so a reminder the turn creates is stamped with it, #925)."""
    cmd, _stdin = _stdin_split(cmd)
    _env = None
    if env_extra:
        _env = dict(os.environ)
        _env.update({k: str(v) for k, v in env_extra.items() if v is not None})
    try:
        proc = subprocess.Popen(cmd, cwd=C.CLAUDE_WORKDIR, env=_env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, bufsize=1,
                                stdin=(subprocess.PIPE if _stdin is not None
                                       else None))
    except Exception as e:
        return None, str(e)
    if _stdin is not None:
        # Write and close in a thread: a 100 KB+ prompt can exceed the pipe
        # buffer, and the stream reader below must start at once.
        def _feed():
            try:
                proc.stdin.write(_stdin)
                proc.stdin.close()
            except Exception:
                pass
        threading.Thread(target=_feed, daemon=True).start()
    flag = {"timeout": False}

    def _kill():
        flag["timeout"] = True
        proc.kill()

    killer = threading.Timer(C.CLAUDE_TIMEOUT, _kill)
    killer.start()
    buf, final, err, raw = [], None, None, []
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            raw.append(line[:2000])
            del raw[:-60]                      # keep the tail, not the transcript
            try:
                e = json.loads(line)
            except Exception:
                continue
            t = e.get("type")
            if t == "stream_event":
                ev = e.get("event", {})
                et = ev.get("type")
                if et == "content_block_delta":
                    d = ev.get("delta", {})
                    if d.get("type") == "text_delta":
                        buf.append(d.get("text", "")); on_event("text", "".join(buf))
                elif et == "content_block_start":
                    cb = ev.get("content_block", {})
                    if cb.get("type") == "tool_use":
                        on_event("tool", cb.get("name", "tool"))
                    elif cb.get("type") == "text" and "".join(buf).strip():
                        # separate a new text block from earlier text (e.g. text
                        # before a tool call + text after it) so they don't mash.
                        buf.append("\n\n")
            elif t == "result":
                if e.get("is_error"):
                    err = str(e.get("result") or e.get("error") or "error")[:1000]
                else:
                    final = (e.get("result") or "").strip()
    finally:
        killer.cancel()
        proc.wait()
    if flag["timeout"]:
        return None, "⏳ timed out"
    stderr_txt = proc.stderr.read()
    if final is None and err is None:
        err = _err_text("", stderr_txt, proc.returncode)
    if err is not None:
        _log_raw(cmd, "\n".join(raw), stderr_txt, proc.returncode)
    # Deliver the full streamed transcript (all text blocks), not just the result
    # field — which is only the LAST block, so earlier narration would vanish from
    # the bubble when it's replaced at the end.
    full = "".join(buf).strip()
    return (full or final), err


def ask_stream(chat_id, prompt, on_event, sender=None, extra_system="", env_extra=None):
    prompt = _augment(chat_id, prompt, sender)
    flags = ["--output-format", "stream-json", "--include-partial-messages", "--verbose"]
    with _chat_lock(chat_id):
        prompt = _maybe_rotate(chat_id) + prompt
        sid, inited = _resolve(chat_id)
        text, err = _stream_run(_base_cmd(prompt, extra_system) + flags + _sess_args(sid, inited), on_event, env_extra)
        if err is not None and not inited and "already in use" in err:
            # Session exists on disk but init was never recorded (first turn died after
            # the CLI created it). Resume it instead of re-creating.
            text, err = _stream_run(_base_cmd(prompt, extra_system) + flags + ["--resume", sid], on_event, env_extra)
        if err is not None and "timed out" not in err:
            sid = str(uuid.uuid4())
            text, err = _stream_run(_base_cmd(prompt, extra_system) + flags + ["--session-id", sid], on_event, env_extra)
        if err is not None:
            return f"⚠️ Claude error: {err}"
        _mark_inited(chat_id, sid)
        return text or "(Claude returned an empty reply.)"
