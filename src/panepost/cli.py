"""panepost (`ag`) — a tmux-native control desk for mixed AI coding agents.

  ag ls [filter] [-t] [--json]   list agents grouped by tmux session; -t = flat, most recent first
  ag send [--dry-run] [--no-pane-refs] <target> <message>
                                 deliver without interrupting: Codex via native `codex queue`,
                                 others via tmux when the idle input box can be verified;
                                 append live locations for bare %N references (opt out with --no-pane-refs)
  ag me [--pane %N] [--copy]     this pane's reply line:  ag send %12 "…"   # claude work:api(1)-2(%12) · API review
  ag cp <target> [send|id|pane|addr|resume|cwd|name]   copy to clipboard (default: send line)
  ag where <target>              show the pane and a pasteable navigation command
  ag go <target>                 select that pane (and raise its terminal window when possible)
  ag new <dir> [--agent claude|codex|shell] [--session S] [--name N] [--go]
                                 start an agent in a directory (new tmux window / session)
  ag projects [--json] [-n N]    directories ranked by recent use (pinned first)
  ag pin [--rm] <dir>            pin a directory to the top of `ag projects`
  ag alias <name> <target>       stable alias (bound to the session id, survives resume)
  ag pick | ag pick-new          fzf pickers used by the tmux popups (prefix+A / prefix+N)
  ag scan [--quiet]              refresh the registry + periodic snapshot
  ag restore --plan [--from F] [--all] [--session S]
                                 print commands to rebuild sessions after a reboot (never executes)
  ag tmux-snippet | ag codex-hook-snippet   print config to add yourself
  ag hook codex <Event>          Codex hook entry: records pane <-> thread id (silent, never fails)
  ag --version

Targets: alias, %pane, session:window[.pane], session:window_name(index)-pane, session-id prefix (>=8), agent name, window name,
or a unique substring. A pasted `ag send X "…"  # …` line works as a target too.
Uses the visible terminal layout and local agent session metadata.
"""
import datetime, fcntl, glob, hashlib, json, os, platform, re, shlex, shutil, sqlite3, subprocess, sys, time, unicodedata

from . import __version__

H = os.path.expanduser("~")
for _d in ("/opt/homebrew/bin", "/usr/local/bin", os.path.join(H, ".local/bin")):
    if _d not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = os.environ.get("PATH", "/usr/bin:/bin") + os.pathsep + _d


def _load_config():
    path = os.environ.get("PANEPOST_CONFIG") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.join(H, ".config"), "panepost", "config.toml")
    try:
        import tomllib
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (ImportError, OSError, ValueError):
        return {}


CFG = _load_config()
STATE = os.path.expanduser(os.environ.get("PANEPOST_STATE") or CFG.get("state_dir") or os.path.join(
    os.environ.get("XDG_STATE_HOME") or os.path.join(H, ".local/state"), "panepost"))
REG = os.path.join(STATE, "registry.json")
SNAPS = os.path.join(STATE, "snapshots")
HOOKLOG = os.path.join(STATE, "codex-hooks.jsonl")
ALIASES = os.path.join(STATE, "aliases.json")
SENT = os.path.join(STATE, "sent.jsonl")
SENT_MAX_BYTES, SENT_KEEP_LINES = 8 * 1024 * 1024, 20000
PINS = os.path.join(STATE, "projects.json")
CREATED = os.path.join(STATE, "created.jsonl")
CLAUDE_SESS = os.path.join(H, ".claude/sessions")
SNAP_EVERY_S, SNAP_KEEP_S = 15 * 60, 7 * 86400
BUSY_RE = re.compile(r"esc to interrupt|Working \(|Thinking…|Reviewing approval")
# approval / question dialogs that need the human (Claude permission + questions, Codex approvals, opencode)
WAIT_RE = re.compile(r"Do you want to (proceed|make this edit|create)|Would you like to (run|make|apply|allow)|"
                     r"Enter to select|Esc to cancel|Press enter to confirm|Yes, and don't ask again|"
                     r"Allow (once|always)|requires approval")
ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07")
PROMPTS = {"codex": "›", "claude": "❯", "agy": ">"}
BOX_RULE = re.compile(r"[─━]{3,}")
AGY_MENU = re.compile(r"^\s*(?:Run this command\?|Allow access to this file\?|Requested Permission \(Editable\))\s*$|"
                      r"^\s*(?:↑/↓[ \t]+Navigate|enter confirm[ \t]+·[ \t]+esc back).*?$", re.M)
AGY_BUSY = re.compile(r"\besc to cancel\b|[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣻]\s*(?:Running|Thinking|Working)", re.I)
SEP = "\t"
CODEX_CFG = CFG.get("codex", {}) if isinstance(CFG.get("codex"), dict) else {}
AGENT_CMDS = {"claude": "claude", "codex": "codex"}
AGENT_CMDS.update(CFG.get("agents", {}) if isinstance(CFG.get("agents"), dict) else {})
TERMINAL = CFG.get("terminal", "auto")  # auto | ghostty | none


def codex_env():
    px = CODEX_CFG.get("proxy") or ""
    if not px:
        return None
    no = "localhost,127.0.0.1,::1"
    return dict(os.environ, HTTP_PROXY=px, HTTPS_PROXY=px, http_proxy=px, https_proxy=px, ALL_PROXY="",
                all_proxy="", NO_PROXY=no, no_proxy=no)


def sh(args, timeout=20, env=None):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
        return r.returncode, r.stdout, r.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 99, "", str(e)


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def append_jsonl(path, obj):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def record_send(obj):
    """Serialize append and rotation so another sender's receipt is retained."""
    os.makedirs(os.path.dirname(SENT), mode=0o700, exist_ok=True)
    fd = os.open(SENT + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        append_jsonl(SENT, obj)
        if os.path.getsize(SENT) <= SENT_MAX_BYTES:
            return
        with open(SENT, "rb") as f:
            f.seek(-(SENT_MAX_BYTES // 2), os.SEEK_END)
            f.readline()
            lines = f.readlines()[-SENT_KEEP_LINES:]
        tmp = "%s.tmp.%d" % (SENT, os.getpid())
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            f.writelines(lines)
        os.replace(tmp, SENT)


# ---------------------------------------------------------------- discovery
def proc_table():
    rc, out, _ = sh(["ps", "-A", "-o", "pid=,ppid=,comm="])
    procs, kids = {}, {}
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        pid, ppid, comm = int(parts[0]), int(parts[1]), os.path.basename(parts[2])
        procs[pid] = (ppid, comm)
        kids.setdefault(ppid, []).append(pid)
    return procs, kids


def agent_kind(comm):
    if comm == "claude" or re.match(r"^\d+\.\d+\.\d+$", comm):  # Claude Code's native binary is named by version
        return "claude"
    if comm == "codex":
        return "codex"
    if comm.startswith("opencode"):
        return "opencode"
    if comm in ("agy", "antigravity"):
        return "agy"
    if comm == "cursor-agent":
        return "cursor"
    if comm == "gemini":
        return "gemini"
    return None


def find_agent(pane_pid, procs, kids):
    queue, seen = [pane_pid], set()
    while queue:
        pid = queue.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        if pid in procs:
            k = agent_kind(procs[pid][1])
            if k:
                return k, pid
        queue.extend(sorted(kids.get(pid, [])))
    return None, None


def visible_undimmed(raw):
    """True if raw (with SGR escapes) contains visible non-space text outside dim mode.
    Placeholders and suggestions are drawn dim; a real draft is not."""
    dim, i, n = False, 0, len(raw)
    while i < n:
        if raw[i] == "\x1b":
            m = re.match(r"\x1b\[([0-9;]*)m", raw[i:])
            if m:
                codes = m.group(1).split(";") if m.group(1) else ["0"]
                j = 0
                while j < len(codes):
                    c = codes[j]
                    if c in ("38", "48") and j + 1 < len(codes):
                        j += 5 if codes[j + 1] == "2" else 3
                        continue
                    if c == "2":
                        dim = True
                    elif c in ("0", "22", ""):
                        dim = False
                    j += 1
                i += len(m.group(0))
                continue
            m = re.match(r"\x1b[\[\]][^a-zA-Z]*[a-zA-Z]", raw[i:])
            i += len(m.group(0)) if m else 1
            continue
        if not dim and not raw[i].isspace():
            return True
        i += 1
    return False


def footer_start(line):
    return " · " in line and ("~/" in line or " /" in line)


def input_box(lines, plain, kind, footer_index):
    """Return the bounds and content of a recognizable input box."""
    marker = PROMPTS.get(kind)
    if marker is None:
        return None
    for i in range(len(plain) - 1, -1, -1):
        text = plain[i].lstrip()
        if text != marker and not text.startswith(marker + " "):
            continue
        if kind in ("claude", "agy") and (i == 0 or not BOX_RULE.fullmatch(plain[i-1].strip())):
            return None
        for end in range(i + 1, len(plain)):
            if BOX_RULE.fullmatch(plain[end].strip()) or end == footer_index:
                first = lines[i].partition(marker)[2]
                return i, end, [first, *lines[i+1:end]]
        return None
    return None


def inspect_ui(raw, kind):
    lines = [line for line in raw.splitlines() if ANSI.sub("", line).strip()][-24:]
    plain = [ANSI.sub("", line) for line in lines]
    footer = ""
    footer_index = None
    if kind == "codex":
        for i in range(len(plain) - 1, -1, -1):
            if footer_start(plain[i]):
                footer_index = i
                footer = plain[i].strip()
                for continuation in plain[i+1:i+3]:
                    if continuation.lstrip().startswith(("← for agents", "? for shortcuts")):
                        break
                    footer += continuation.strip()
                break
    box = input_box(lines, plain, kind, footer_index)
    rows = None
    status_lines = plain
    if box is not None:
        start, end, rows = box
        status_lines = plain[:start] + plain[end:]
    tail = "\n".join(status_lines[-10:])
    waiting = bool(AGY_MENU.search(tail) if kind == "agy" else WAIT_RE.search(tail))
    busy = bool(BUSY_RE.search(tail) or (kind == "agy" and not waiting and AGY_BUSY.search(tail)))
    return busy, rows, footer, waiting


def parse_ui(raw, kind):
    """(busy, draft, footer, waiting) from the captured bottom of a pane."""
    busy, rows, footer, waiting = inspect_ui(raw, kind)
    return busy, any(map(visible_undimmed, rows)) if rows is not None else None, footer, waiting


def pane_ui(pane_id, kind):
    rc, raw, _ = sh(["tmux", "capture-pane", "-e", "-p", "-J", "-t", pane_id])
    return parse_ui(raw if rc == 0 else "", kind)


def claude_sessions():
    out = {}
    try:
        names = os.listdir(CLAUDE_SESS)
    except OSError:
        return out
    for n in names:
        if not re.match(r"^\d+\.json$", n):  # only <pid>.json; never touch anything else
            continue
        d = load_json(os.path.join(CLAUDE_SESS, n), None)
        if isinstance(d, dict) and d.get("pid"):
            out[int(d["pid"])] = d
    return out


def codex_db():
    if CODEX_CFG.get("state_db"):
        return os.path.expanduser(CODEX_CFG["state_db"])
    dbs = glob.glob(os.path.join(H, ".codex", "state_*.sqlite"))
    num = lambda p: int(re.search(r"state_(\d+)", p).group(1)) if re.search(r"state_(\d+)", p) else -1
    return max(dbs, key=num) if dbs else ""


def codex_threads():
    out, db = {}, codex_db()
    if not db or not os.path.exists(db):
        return out
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=2)
        since = int((time.time() - 45 * 86400) * 1000)
        for row in con.execute("select id, name, title, cwd, updated_at_ms from threads "
                               "where archived = 0 and updated_at_ms > ?", (since,)):
            out[row[0]] = {"id": row[0], "name": row[1] or "", "title": row[2] or "", "cwd": row[3] or "",
                           "updated_ms": row[4] or 0}
        con.close()
    except sqlite3.Error:
        pass
    return out


def codex_hook_map(procs):
    """codex pid -> latest hook record (only pids still alive as codex)."""
    out = {}
    try:
        with open(HOOKLOG) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                pid = r.get("codex_pid")
                if pid and procs.get(pid, (0, ""))[1] == "codex" and r.get("session_id"):
                    out[pid] = r
    except OSError:
        pass
    return out


def match_codex_footer(footer, cwd, threads):
    """Codex footer: 'model · <cwd> · <thread name> · …' -> (thread, source)."""
    parts = re.split(r"\s*·\s*", footer)
    if len(parts) < 3:
        return None, "unknown"
    # Narrow panes can wrap in the middle of a word or at a space.
    def compact(value):
        return re.sub(r"\s+", "", value or "")

    labels = {compact(parts[2]), compact("·".join(parts[2:]))} - {""}
    cands = [t for t in threads.values() if any(
        name and (name.startswith(label[:-1]) if label.endswith("…") and len(label) > 1 else name == label)
        for label in labels for name in (compact(t["name"]), compact(t["title"])))]
    path = os.path.expanduser(parts[1])
    full_path = path.startswith("/") and "…" not in path
    # The pane cwd can recover a space lost when its displayed path wrapped.
    directory = path if full_path and compact(path) != compact(cwd) else cwd
    same = [t for t in cands if directory and t["cwd"] == directory]
    if same or full_path:
        cands = same
    elif len(cands) == 1:
        return None, "unknown"
    if len(cands) == 1:
        return cands[0], "footer"
    if cands:
        return max(cands, key=lambda t: t["updated_ms"]), "ambiguous"
    return None, "unknown"


def state_of(p):
    if p.get("waiting"):
        return "wait"
    if p.get("draft"):
        return "draft"
    return "busy" if p.get("busy") else "idle"


def scan():
    fmt = SEP.join(["#{session_name}", "#{window_index}", "#{window_name}", "#{pane_index}", "#{pane_id}",
                    "#{pane_pid}", "#{pane_current_command}", "#{pane_current_path}", "#{window_layout}",
                    "#{pane_active}"])
    rc, out, err = sh(["tmux", "list-panes", "-a", "-F", fmt])
    if rc != 0:
        return {"ts": now_iso(), "tmux": False, "error": err.strip()[:200], "panes": []}
    procs, kids = proc_table()
    csess, threads, hooks = claude_sessions(), None, None
    panes = []
    for line in out.splitlines():
        f = line.split(SEP)
        if len(f) < 10:
            continue
        p = {"session": f[0], "window": int(f[1]), "window_name": f[2], "pane": int(f[3]), "pane_id": f[4],
             "pane_pid": int(f[5]), "command": f[6], "cwd": f[7], "layout": f[8], "active": f[9] == "1",
             "addr": "%s:%s.%s" % (f[0], f[1], f[3])}
        kind, apid = find_agent(p["pane_pid"], procs, kids)
        p["kind"], p["agent_pid"] = kind, apid
        footer = ""
        if kind:
            busy, draft, footer, waiting = pane_ui(p["pane_id"], kind)
            p.update(busy=busy, draft=draft, waiting=waiting)
        if kind == "claude":
            s = csess.get(apid) or {}
            p.update(id=s.get("sessionId"), name=s.get("name") or "", id_source="claude-sessions" if s else "unknown",
                     agent_cwd=s.get("cwd"), last_ms=s.get("updatedAt") or s.get("statusUpdatedAt"))
            if s.get("status") == "busy":
                p["busy"] = True
        elif kind == "codex":
            if threads is None:
                threads, hooks = codex_threads(), codex_hook_map(procs)
            h = hooks.get(apid)
            if h:
                t = threads.get(h["session_id"]) or {"id": h["session_id"], "name": "", "title": "",
                                                     "cwd": h.get("cwd", ""), "updated_ms": 0}
                src = "hook"
            else:
                t, src = match_codex_footer(footer, p["cwd"], threads)
            if t:
                p.update(id=t["id"], name=t["name"] or t["title"][:40], agent_cwd=t["cwd"], last_ms=t["updated_ms"])
            p["id_source"] = src
        if kind:
            p["state"] = state_of(p)
        panes.append(p)
    return {"ts": now_iso(), "tmux": True, "boot": boot_time(), "panes": panes}


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def boot_time():
    if platform.system() == "Darwin":
        rc, out, _ = sh(["sysctl", "-n", "kern.boottime"])
        m = re.search(r"sec = (\d+)", out)
        return int(m.group(1)) if m else 0
    try:
        for line in open("/proc/stat"):
            if line.startswith("btime"):
                return int(line.split()[1])
    except OSError:
        pass
    return 0


def write_registry(reg):
    save_json(REG, reg)
    if not reg.get("tmux") or not any(p.get("kind") for p in reg["panes"]):
        return None
    os.makedirs(SNAPS, mode=0o700, exist_ok=True)
    snaps = sorted(os.listdir(SNAPS))
    nowt = time.time()
    for s in snaps:
        fp = os.path.join(SNAPS, s)
        if nowt - os.path.getmtime(fp) > SNAP_KEEP_S:
            os.unlink(fp)
    last = os.path.join(SNAPS, snaps[-1]) if snaps else None
    if last and os.path.exists(last) and nowt - os.path.getmtime(last) < SNAP_EVERY_S:
        return None
    fp = os.path.join(SNAPS, time.strftime("%Y%m%dT%H%M%S") + ".json")
    save_json(fp, reg)
    return fp


# ---------------------------------------------------------------- targets
def agents(reg):
    return [p for p in reg["panes"] if p.get("kind")]


def normalize_target(target):
    """Accept bare targets and pasted reply lines like  ag send %12 "…"   # claude api @ tmux work:1.2"""
    target = re.sub(r"^\s*ag send\s+", "", target)
    m = re.match(r'^(\S+)\s+["“…#]', target)
    if m:
        target = m.group(1)
    m = re.match(r"^\s*(%\d+)", target)
    if m:
        target = m.group(1)
    return target.strip()


def resolve(target, reg, depth=0):
    ags = agents(reg)
    al = load_json(ALIASES, {})
    if target in al and depth == 0:
        return resolve(al[target], reg, 1)
    # A copied reply line may outlive its tmux server. Bind its pane ID to the
    # recorded location so a reused numeric ID alone cannot select a recipient.
    pasted = re.match(r'^\s*ag send\s+(%\d+)\s+.*?\s+# \S+ (.+?)\((%\d+)\)(?: · .*|\s*)$', target)
    if pasted:
        pane_id, location, labeled_id = pasted.groups()
        return [p for p in ags if p["pane_id"] == pane_id == labeled_id and display_address(p) == location]
    target = normalize_target(target)
    t = target.lower()
    tests = [
        lambda p: p["pane_id"] == target,
        lambda p: p["addr"] == target or "%s:%s" % (p["session"], p["window"]) == target
        or display_address(p) == target,
        lambda p: p.get("id") and len(target) >= 8 and p["id"].startswith(target),
        lambda p: (p.get("name") or "").lower() == t,
        lambda p: p["window_name"].lower() == t,
        lambda p: t in (p.get("name") or "").lower() or t in p["window_name"].lower()
        or t in os.path.basename(p["cwd"]).lower(),
    ]
    for test in tests:
        hit = [p for p in ags if test(p)]
        if hit:
            return hit
    return []


def me(reg):
    """Identify the caller. Codex tool calls may run under a shared exec server whose TMUX_PANE / ancestry
    belongs to another pane, so prefer the per-call thread id and treat a Codex ancestor as unknown."""
    threads = {os.environ[k] for k in ("CODEX_THREAD_ID", "CODEX_SESSION_ID") if os.environ.get(k)}
    if threads:
        if len(threads) != 1:
            return None
        thread = next(iter(threads))
        hits = [p for p in reg["panes"] if p.get("kind") == "codex" and p.get("id") == thread]
        if len(hits) == 1 and hits[0].get("id_source") in ("hook", "footer"):
            return hits[0]
        return None
    procs, _ = proc_table()
    lineage, pid = set(), os.getpid()
    while pid and pid not in lineage and len(lineage) < 64:
        lineage.add(pid)
        parent, comm = procs.get(pid, (0, ""))
        if agent_kind(comm) == "codex":
            return None
        pid = parent
    hits = [p for p in reg["panes"] if p.get("pane_pid") in lineage]
    return hits[0] if len(hits) == 1 else None


def label_text(value):
    """Keep externally supplied titles on one line inside the ag header."""
    value = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(value))
    return " ".join(value.replace("】", "］").replace("]", "］").split())


def display_address(p):
    session, window_name = p.get("session"), p.get("window_name")
    if session and window_name and p.get("window") is not None and p.get("pane") is not None:
        return f"{label_text(session)}:{label_text(window_name)}({p['window']})-{p['pane']}"
    return label_text(p.get("addr") or p["pane_id"])


def label(p):
    if not p:
        return "unknown"
    location = f"{p.get('kind') or 'shell'} {display_address(p)}({p['pane_id']})"
    name = label_text(p.get("name") or "")
    return f"{location} · {name}" if name else location


# A display-only index: never rewrite a user's prose, command, path, or URL.
PANE_REF_LIMIT = 12
PANE_REF_SCAN_MAX_CHARS = 65536  # leave unusually large payloads untouched
PANE_REF_HEADER = "[ag pane references (at send time)]"
PANE_REF_RE = re.compile(r"%(?:0|[1-9][0-9]*)(?![0-9A-Za-z_%$]|\.[0-9A-Za-z_])")
PANE_REF_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
PANE_REF_URL = re.compile(r"(?<![A-Za-z0-9+.-])(?:[A-Za-z][A-Za-z0-9+.-]*://|www\.)[^\s<>\"'`，。！？；、：）】》]+", re.I)
PANE_REF_JOBSPEC = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:kill|fg|bg|wait|jobs|disown)\s+(?:(?:-s\s+[A-Za-z0-9]+|-[A-Za-z0-9]+|--)\s+)*%[0-9]+(?![0-9A-Za-z_])")
PANE_REF_COMMAND_LINE = re.compile(
    r"^\s*(?:\$\s+)?(?:ag|tmux|printf|echo|curl|wget|python[0-9.]*|bash|sh|zsh|ssh|git|sed|awk|grep|rg)\s+")


def pane_reference_prose(message):
    """Conservatively mask code and URLs for pane-reference discovery only.

    This is not a parser for all natural language or shell formats. The exact
    original text is always delivered. Unknown or ambiguous references are
    never resolved by a fuzzy lookup or alias.
    """
    fence = None
    inline_ticks = None
    for line in message.splitlines():
        mark = PANE_REF_FENCE.match(line) if inline_ticks is None else None
        if fence:
            if mark and mark[1][0] == fence[0] and len(mark[1]) >= len(fence) and not mark[2].strip():
                fence = None
            continue
        if mark:
            fence = mark[1]
            continue
        if inline_ticks is None and (line.startswith(("    ", "\t")) or PANE_REF_COMMAND_LINE.match(line)):
            continue
        # Markdown code spans can cross line boundaries. An unclosed delimiter
        # protects the rest of the message to avoid guessing at code contents.
        chunks, pos = [], 0
        while pos < len(line):
            if inline_ticks is None:
                opening = re.search(r"`+", line[pos:])
                if not opening:
                    chunks.append(line[pos:])
                    break
                begin, end = pos + opening.start(), pos + opening.end()
                chunks.append(line[pos:begin])
                # Agents often wrap an actual pane identifier in Markdown
                # backticks. A span containing ONLY that identifier is still
                # a reference; command/format expressions remain masked.
                ticks = end - begin
                pair = re.search(r"(?<!`)`{" + str(ticks) + r"}(?!`)", line[end:])
                content = line[end:end + pair.start()] if pair else ""
                if pair and re.fullmatch(r"%(?:0|[1-9][0-9]*)", content):
                    chunks.append(" " * ticks + content + " " * ticks)
                    pos = end + pair.end()
                    continue
                chunks.append(" " * ticks)
                inline_ticks = ticks
                pos = end
            else:
                close = re.search(r"(?<!`)`{" + str(inline_ticks) + r"}(?!`)", line[pos:])
                if not close:
                    chunks.append(" " * (len(line) - pos))
                    break
                stop = pos + close.end()
                chunks.append(" " * (stop - pos))
                pos, inline_ticks = stop, None
        prose = PANE_REF_URL.sub(lambda hit: " " * len(hit[0]), "".join(chunks))
        yield PANE_REF_JOBSPEC.sub(lambda hit: " " * len(hit[0]), prose)


def pane_reference_label(p):
    """Use confirmed location, never a guessed Codex thread title."""
    def clean(value, limit):
        value = "".join(ch for ch in label_text(value) if unicodedata.category(ch) not in ("Cf", "Cs"))
        value = value.replace("【", "［").replace("[", "［")
        return value if len(value) <= limit else value[:limit - 1] + "…"
    loc = f"{clean(p.get('kind') or 'shell', 20)} {clean(display_address(p), 180)}({p['pane_id']})"
    name = p.get("name") or ""
    if p.get("kind") == "codex" and p.get("id_source") not in ("hook", "footer"):
        name = ""  # an ambiguous/unknown thread title is only a guess
    name = clean(name, 80)
    return f"{loc} · {name}" if name else loc


def pane_reference_footer(message, reg, sender=None):
    """Map distinct bare pane IDs to unique live Agent labels, no extra scan.

    A pane ID only describes the registry snapshot at send time, not a stable
    thread ID or historical identity. Never resolve it through user aliases.
    """
    if len(message) > PANE_REF_SCAN_MAX_CHARS or "%" not in message:
        return ""
    # A complete machine-readable JSON object/array is not prose.
    if message.lstrip().startswith(("{", "[")):
        try:
            if isinstance(json.loads(message), (dict, list)):
                return ""
        except (ValueError, RecursionError):
            pass
    by_id = {}
    for p in reg["panes"]:
        pid = p.get("pane_id") or ""
        if isinstance(pid, str) and re.fullmatch(r"%(?:0|[1-9][0-9]*)", pid):
            by_id.setdefault(pid, []).append(p)
    seen, entries = set(), []
    for line in pane_reference_prose(message):
        previous_end = -2
        for hit in PANE_REF_RE.finditer(line):
            pid, start = hit[0], hit.start()
            # Avoid percent escapes, path segments, identifiers, format
            # strings and %%16. Allow natural %16/%21 lists in prose only.
            before = line[start - 1] if start else ""
            if before and (before.isascii() and (before.isalnum() or before in "_%/\\:.-?&=+#@$)]")):
                if not (before == "/" and previous_end == start - 1):
                    continue
            previous_end = hit.end()
            if pid in seen or len(by_id.get(pid, ())) != 1:
                continue
            p = by_id[pid][0]
            # The sender's complete location is already in the message header.
            # Do not suppress a stale/historical address: the added index shows
            # today's snapshot, clearly separated from the original text.
            if (sender and pid == sender.get("pane_id")) or f"{display_address(p)}({pid})" in message:
                continue
            seen.add(pid)
            entries.append(f"{pid} → {pane_reference_label(p)}")
    if not entries:
        return ""
    lines = [PANE_REF_HEADER, *entries[:PANE_REF_LIMIT]]
    if len(entries) > PANE_REF_LIMIT:
        lines.append(f"{len(entries) - PANE_REF_LIMIT} additional locations omitted; use ag where to check live positions.")
    return "\n".join(lines)


def reply_line(p, tgt=None):
    return f'ag send {tgt or p["pane_id"]} "…"   # {label(p)}'


# ---------------------------------------------------------------- formatting
def age(ms):
    if not ms:
        return "-"
    s = max(0, time.time() - ms / 1000)
    return "%ds" % s if s < 60 else "%dm" % (s // 60) if s < 3600 else "%dh" % (s // 3600) if s < 86400 else "%dd" % (s // 86400)


def pad(text, width):
    """Pad/truncate by terminal display width (CJK = 2 columns)."""
    out, w = "", 0
    for ch in text:
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if w + cw > width:
            break
        out, w = out + ch, w + cw
    return out + " " * (width - w)


def short(path):
    return path.replace(H, "~", 1) if path else ""


def recency_key(p):
    rank = {"wait": 0, "draft": 1, "busy": 2}.get(state_of(p), 3)
    return (rank, -(p.get("last_ms") or 0))


def idtxt(p):
    return (p.get("id") or "")[:8] + ("?" if p.get("id_source") in ("ambiguous", "unknown") else "")


# ---------------------------------------------------------------- commands
def cmd_ls(args):
    reg = scan()
    write_registry(reg)
    flt = [a for a in args if not a.startswith("-")]
    ags = agents(reg)
    if flt:
        ags = [p for p in ags if any(x.lower() in json.dumps(p, ensure_ascii=False).lower() for x in flt)]
    if "--json" in args:
        print(json.dumps(ags, ensure_ascii=False, indent=1))
        return 0
    if not reg.get("tmux"):
        print("tmux not running: %s" % reg.get("error"))
        return 1
    mine = me(reg)
    flag = lambda p: " <- me" if mine and mine["pane_id"] == p["pane_id"] else ""
    if "-t" in args:
        for p in sorted(ags, key=recency_key):
            print("%4s  %-5s %-8s %-9s %-18s %s %s%s" % (age(p.get("last_ms")), state_of(p), p["kind"], idtxt(p),
                  p["addr"], pad(p.get("name") or p["window_name"], 34), short(p["cwd"]), flag(p)))
        return 0
    cnt = {}
    for p in ags:
        cnt[p["kind"]] = cnt.get(p["kind"], 0) + 1
    print("%d agents  (%s)   %s" % (len(ags), ", ".join("%s %d" % kv for kv in sorted(cnt.items())), reg["ts"]))
    cur = None
    for p in sorted(ags, key=lambda p: (p["session"], p["window"], p["pane"])):
        if p["session"] != cur:
            cur = p["session"]
            print("\n[%s]" % cur)
        print("  %-11s %-8s %-9s %-5s %s %4s  %s%s" % (
            "%s.%s %s" % (p["window"], p["pane"], p["pane_id"]), p["kind"], idtxt(p), state_of(p),
            pad(p.get("name") or p["window_name"], 34), age(p.get("last_ms")), short(p["cwd"]), flag(p)))
    return 0


def checked_input(p, allow_busy=False):
    """Read the current input box after confirming the original pane identity."""
    pane = p["pane_id"]
    fmt = "#{pane_id}\t#{pane_pid}\t#{pane_in_mode}\t#{pane_dead}\t#{pane_current_command}"
    rc, out, _ = sh(["tmux", "display-message", "-p", "-t", pane, fmt])
    expected = (pane, str(p["pane_pid"]), "0", "0", p["command"])
    if rc or tuple(out.rstrip("\r\n").split("\t")) != expected:
        return None
    procs, kids = proc_table()
    if find_agent(p["pane_pid"], procs, kids) != (p["kind"], p["agent_pid"]):
        return None
    rc, raw, _ = sh(["tmux", "capture-pane", "-e", "-p", "-J", "-t", pane])
    if rc:
        return None
    busy, rows, _, waiting = inspect_ui(raw, p["kind"])
    return None if waiting or (busy and not allow_busy) else rows


def echo_remaining(rows, message):
    """Return unrendered text, or None for a conflicting input box."""
    remaining = message.strip()
    for row in rows:
        text = ANSI.sub("", row).strip()
        if not remaining.startswith(text):
            return None
        remaining = remaining[len(text):].lstrip(" ")
    return remaining


def tmux_type(p, msg):
    """Submit once, only after the complete typed message is in the input box."""
    if any(unicodedata.category(ch) == "Cc" for ch in msg):
        return 4, "message contains terminal control characters"
    rows = checked_input(p)
    if rows is None or any(map(visible_undimmed, rows)):
        return 4, "idle empty input box could not be verified"
    pane = p["pane_id"]
    literal = msg[:-1] + "\\;" if msg.endswith(";") else msg
    rc, _, _ = sh(["tmux", "send-keys", "-t", pane, "-l", literal])
    if rc:
        return rc, "input write uncertain; check the pane before retrying"
    for _ in range(12):
        time.sleep(0.1)
        rows = checked_input(p)
        remaining = echo_remaining(rows, msg) if rows is not None else None
        if remaining == "":
            break
        if remaining is None:
            return 4, "send stopped; PanePost may have left text in the input box"
    else:
        return 4, "send stopped; PanePost may have left text in the input box"
    rc, _, _ = sh(["tmux", "send-keys", "-t", pane, "Enter"])
    if rc == 0:
        for _ in range(12):
            time.sleep(0.1)
            rows = checked_input(p, allow_busy=True)
            if rows is not None and not any(map(visible_undimmed, rows)):
                return 0, "submitted to pane"
    return 4, "submit uncertain; check whether PanePost left a draft before retrying"


def can_native_queue(p):
    return p["kind"] == "codex" and p.get("id") and p.get("id_source") in ("hook", "footer")


def send_refusal(p):
    if p.get("waiting"):
        return "waiting-for-choice", "pane is waiting for a choice"
    if p.get("draft"):
        return "draft", "input box holds a draft"
    if p.get("busy"):
        return "busy", "pane is busy"
    if p.get("draft") is not False or p["kind"] not in PROMPTS:
        return "input-unknown", "idle empty input box could not be verified"
    return None


def cmd_send(args):
    dry = "--dry-run" in args
    args = [a for a in args if a != "--dry-run"]
    pane_refs = True
    while args and args[0] == "--no-pane-refs":
        pane_refs = False
        args = args[1:]
    if len(args) < 2:
        print("usage: ag send [--dry-run] [--no-pane-refs] <target> <message>", file=sys.stderr)
        return 2
    target, msg = args[0], " ".join(args[1:])
    reg = scan()
    hit = resolve(target, reg)
    if len(hit) != 1:
        print("target %s: %s" % ("ambiguous" if hit else "not found", target), file=sys.stderr)
        for p in hit[:12]:
            print("  %s %s" % (label(p), short(p["cwd"])), file=sys.stderr)
        return 3
    p, src = hit[0], me(reg)
    if src and src["pane_id"] == p["pane_id"]:
        print("refused: the target is yourself", file=sys.stderr)
        return 3
    sender, recipient = label(src), label(p)
    footer = pane_reference_footer(msg, reg, sender=src) if pane_refs else ""
    body = "[ag from %s] %s" % (sender, msg)
    if footer:
        body += "\n\n" + footer
    rec = {"ts": now_iso(), "from": sender, "to": recipient, "to_id": p.get("id"),
           "sha256": hashlib.sha256(body.encode()).hexdigest(), "chars": len(body)}
    queue = can_native_queue(p)
    refusal = send_refusal(p) if not queue else None
    if dry:
        how = "codex-queue" if queue else f"refused({refusal[0]})" if refusal else "tmux"
        print("dry-run from=%s -> %s  id=%s(%s) state=%s method=%s" % (
            sender, recipient, p.get("id"), p.get("id_source"), state_of(p), how))
        if footer:
            print(footer)  # preview only registry labels, not the original message
        return 0
    if queue:
        codex = CODEX_CFG.get("bin") or shutil.which("codex") or "codex"
        rc, _, _ = sh([codex, "queue", "--thread", p["id"], "--message", body], timeout=60, env=codex_env())
        rec.update(method="codex-queue", rc=rc, detail=[
            "accepted by the native queue" if rc == 0 else "native queue unsuccessful; check the original thread"])
    elif refusal:
        rec.update(method="refused", rc=4, detail=[refusal[1]])
    else:
        rc, detail = tmux_type(p, re.sub(r"\s*\n\s*", " ⏎ ", body))
        rec.update(method="tmux", rc=rc, detail=[detail])
    try:
        record_send(rec)
    except OSError:
        print("could not write the send receipt", file=sys.stderr)
    ok = rec["rc"] == 0
    print("%s %s -> %s  [%s] %s" % ("submitted/queued" if ok else "send unsuccessful", sender, recipient,
                                    rec["method"], " ".join(rec.get("detail") or [])))
    return 0 if ok else 4


def clients():
    rc, out, _ = sh(["tmux", "list-clients", "-F", "#{client_name}\t#{client_session}\t#{client_activity}"])
    return [l.split("\t") for l in out.splitlines() if l.count("\t") == 2]


def use_ghostty():
    if TERMINAL == "ghostty":
        return True
    return TERMINAL == "auto" and platform.system() == "Darwin" and os.path.isdir("/Applications/Ghostty.app")


def raise_ghostty(session):
    """Bring the Ghostty window that shows this tmux session to front (matched by window title)."""
    scr = ('tell application "Ghostty" to activate\n'
           'tell application "System Events" to tell process "ghostty"\n'
           '  repeat with w in windows\n'
           '    set t to name of w\n'
           '    if t is "tmux:%s" or t ends with "-t %s" or t ends with "-s %s" then\n'
           '      perform action "AXRaise" of w\n'
           '      return "raised"\n'
           '    end if\n'
           '  end repeat\n'
           'end tell\nreturn "activated"') % (session, session, session)
    rc, out, _ = sh(["osascript", "-e", scr], timeout=10)
    return out.strip() or "activate-failed"


def go_pane(p):
    sh(["tmux", "select-window", "-t", p["pane_id"]])
    sh(["tmux", "select-pane", "-t", p["pane_id"]])
    cl = [c for c in clients() if c[1] == p["session"]]
    if os.environ.get("TMUX"):  # inside tmux: don't hijack this window if another client already shows the target
        rc, cur, _ = sh(["tmux", "display", "-p", "#S"])
        if cur.strip() == p["session"]:
            return "selected"
        if not cl or not use_ghostty():
            sh(["tmux", "switch-client", "-t", p["pane_id"]])
            return "switched"
    if not use_ghostty():
        return "selected"
    if not cl:
        sh(["open", "-na", "Ghostty", "--args", "-e", "tmux", "attach", "-t", p["session"]])
        return "opened-new-window"
    return raise_ghostty(p["session"])


def cmd_go(args):
    reg = scan()
    hit = resolve(args[0], reg) if args else []
    if len(hit) != 1:
        print("target %s" % ("ambiguous" if hit else "not found"), file=sys.stderr)
        return 3
    print(go_pane(hit[0]))
    return 0


def cmd_where(args):
    if len(args) != 1 or not args[0].strip():
        print("usage: ag where <target>", file=sys.stderr)
        return 2
    reg = scan()
    hit = resolve(args[0], reg)
    if len(hit) != 1:
        print("target %s: %s" % ("ambiguous" if hit else "not found", label_text(args[0])), file=sys.stderr)
        for candidate in hit[:12]:
            print("  " + label(candidate), file=sys.stderr)
        return 3
    pane = hit[0]
    for target in (display_address(pane), pane["addr"]):
        if resolve(target, reg) == [pane]:
            print(label(pane))
            print("ag go " + shlex.quote(target))
            return 0
    print("no unique navigation target: " + label(pane), file=sys.stderr)
    return 3


SAFE_NAME = re.compile(r"[^A-Za-z0-9_\-一-鿿]+")


def cmd_new(args):
    """ag new <dir> [--agent claude|codex|shell] [--session S] [--name N] [--go]"""
    opts, pos, i = {}, [], 0
    while i < len(args):
        if args[i] in ("--agent", "--session", "--name"):
            opts[args[i][2:]] = args[i + 1] if i + 1 < len(args) else ""
            i += 2
        elif args[i] == "--go":
            opts["go"] = True
            i += 1
        else:
            pos.append(args[i])
            i += 1
    if not pos:
        print(cmd_new.__doc__, file=sys.stderr)
        return 2
    d = os.path.realpath(os.path.expanduser(pos[0]))
    if not os.path.isdir(d):
        print("no such directory: %s" % d, file=sys.stderr)
        return 2
    agent = opts.get("agent", "claude")
    if agent != "shell" and agent not in AGENT_CMDS:
        print("--agent must be shell or one of: %s" % ", ".join(sorted(AGENT_CMDS)), file=sys.stderr)
        return 2
    reg = scan()
    live = sorted({p["session"] for p in reg["panes"]})
    sess = opts.get("session") or ""
    if not sess:  # reuse the session that already hosts agents in this directory
        same = [p["session"] for p in reg["panes"] if p.get("kind") and os.path.realpath(p["cwd"]) == d]
        sess = same[0] if same else SAFE_NAME.sub("-", os.path.basename(d)).strip("-") or "work"
    sess = SAFE_NAME.sub("-", sess).strip("-")
    name = SAFE_NAME.sub("-", opts.get("name") or os.path.basename(d)).strip("-") or "win"
    if sess in live:
        rc, out, err = sh(["tmux", "new-window", "-t", sess + ":", "-n", name, "-c", d, "-P", "-F", "#{pane_id}"])
    else:
        rc, out, err = sh(["tmux", "new-session", "-d", "-s", sess, "-n", name, "-c", d, "-P", "-F", "#{pane_id}"])
    if rc != 0:
        print("tmux failed: %s" % err.strip(), file=sys.stderr)
        return 1
    pane = out.strip()
    if agent != "shell":  # typed into the interactive shell, so shell aliases/functions apply
        sh(["tmux", "send-keys", "-t", pane, AGENT_CMDS[agent], "Enter"])
    rec = {"ts": now_iso(), "dir": d, "agent": agent, "session": sess, "window": name, "pane_id": pane,
           "new_session": sess not in live}
    append_jsonl(CREATED, rec)
    print(json.dumps(rec, ensure_ascii=False))
    if opts.get("go"):
        go_pane({"pane_id": pane, "session": sess})
    return 0


def claude_project_usage():
    """dir -> last-used ms for Claude Code projects (~/.claude.json keys; newest transcript mtime)."""
    out = {}
    d = load_json(os.path.join(H, ".claude.json"), {})
    base = os.path.join(H, ".claude/projects")
    for path in (d.get("projects") or {}):
        folder = os.path.join(base, re.sub(r"[^A-Za-z0-9]", "-", path))
        try:
            ms = max(os.path.getmtime(os.path.join(folder, f)) for f in os.listdir(folder) if f.endswith(".jsonl")) * 1000
        except (OSError, ValueError):
            continue
        out[path] = ms
    return out


def project_list(reg=None):
    """Pinned dirs first (pin order), then by most recent use: live panes, Codex threads, Claude, `ag new`."""
    use = {}

    def bump(path, src, ms):
        if not path:
            return
        r = use.setdefault(path, {"dir": path, "last_ms": 0, "sources": set()})
        r["last_ms"] = max(r["last_ms"], ms or 0)
        r["sources"].add(src)
    reg = reg or scan()
    for p in reg["panes"]:
        if p.get("kind"):
            bump(p["cwd"], "live", p.get("last_ms") or 0)
    for t in codex_threads().values():
        bump(t["cwd"], "codex", t["updated_ms"])
    for path, ms in claude_project_usage().items():
        bump(path, "claude", ms)
    try:
        for line in open(CREATED):
            r = json.loads(line)
            bump(r.get("dir"), "ag-new", datetime.datetime.fromisoformat(r["ts"]).timestamp() * 1000)
    except (OSError, ValueError, KeyError):
        pass
    pins = [os.path.expanduser(d) for d in load_json(PINS, [])]
    rows = [dict(use.get(d, {"dir": d, "last_ms": 0, "sources": set()}), pinned=True) for d in pins]
    rows += [dict(r, pinned=False) for r in sorted((r for d, r in use.items() if d not in pins),
                                                    key=lambda r: -r["last_ms"])]
    tmp = ("/private/tmp", "/tmp", "/private/var", "/var/folders")
    return [{"dir": r["dir"], "short": short(r["dir"]), "pinned": r["pinned"], "last_ms": r["last_ms"],
             "source": "pinned" if r["pinned"] else "+".join(sorted(r["sources"]))}
            for r in rows if os.path.isdir(r["dir"]) and not r["dir"].startswith(tmp)]


def cmd_projects(args):
    n = int(args[args.index("-n") + 1]) if "-n" in args else 60
    out = project_list()[:n]
    if "--json" in args:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        for r in out:
            print("%s %4s  %-18s %s" % ("*" if r["pinned"] else " ", age(r["last_ms"]), r["source"][:18], r["short"]))
    return 0


def cmd_pin(args):
    pins = load_json(PINS, [])
    if args:
        rm = "--rm" in args
        d = os.path.realpath(os.path.expanduser([a for a in args if a != "--rm"][0]))
        pins = [x for x in pins if os.path.realpath(os.path.expanduser(x)) != d]
        if not rm:
            if not os.path.isdir(d):
                print("no such directory: %s" % d, file=sys.stderr)
                return 2
            pins.insert(0, d)
        save_json(PINS, pins)
    for x in pins:
        print("* " + short(x))
    return 0


COPY_FIELDS = ("send", "id", "pane", "addr", "resume", "cwd", "name")


def copy_text(p, what):
    tgt = p["id"][:8] if p.get("id") and p.get("id_source") in ("hook", "footer", "claude-sessions") else p["pane_id"]
    if what == "send":
        return reply_line(p, tgt)
    if what == "id":
        return p.get("id") or ""
    if what == "pane":
        return p["pane_id"]
    if what == "addr":
        return p["addr"]
    if what == "cwd":
        return p["cwd"]
    if what == "name":
        return p.get("name") or p["window_name"]
    if what == "resume" and p.get("id"):
        cmd = "claude --resume" if p["kind"] == "claude" else "codex resume" if p["kind"] == "codex" else None
        return "cd %s && %s %s" % (shlex.quote(p["cwd"]), cmd, p["id"]) if cmd else ""
    return ""


def clipboard(text):
    for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        if shutil.which(cmd[0]):
            subprocess.run(cmd, input=text, text=True)
            break
    if os.environ.get("TMUX"):
        sh(["tmux", "set-buffer", "--", text])


def cmd_cp(args):
    if not args:
        print("usage: ag cp <target> [%s]" % "|".join(COPY_FIELDS), file=sys.stderr)
        return 2
    what = args[1] if len(args) > 1 else "send"
    if what not in COPY_FIELDS:
        print("can copy: %s" % " / ".join(COPY_FIELDS), file=sys.stderr)
        return 2
    hit = resolve(args[0], scan())
    if len(hit) != 1:
        print("target %s" % ("ambiguous" if hit else "not found"), file=sys.stderr)
        return 3
    text = copy_text(hit[0], what)
    if not text:
        print("nothing to copy for %s" % what, file=sys.stderr)
        return 4
    clipboard(text)
    print("copied: " + text)
    return 0


def cmd_me(args):
    reg = scan()
    if "--pane" in args:
        i = args.index("--pane") + 1
        pane = args[i] if i < len(args) else None
        p = next((x for x in reg["panes"] if x["pane_id"] == pane), None)
    else:
        p = me(reg)
    if not p:
        print("caller identity unknown; use --pane %N", file=sys.stderr)
        return 3
    text = reply_line(p)
    if "--copy" in args:
        clipboard(text)
        sh(["tmux", "display-message", "-d", "2500", "copied: " + text])
    print(text)
    return 0


def self_cmd():
    return "%s -m panepost" % shlex.quote(sys.executable)


def cmd_pick(args):
    reg = scan()
    write_registry(reg)
    rows = ["%s\t%-18s %-8s %-5s %s %4s  %s" % (p["pane_id"], p["addr"], p["kind"], state_of(p),
                                              pad(p.get("name") or p["window_name"], 34), age(p.get("last_ms")),
                                              short(p["cwd"])) for p in sorted(agents(reg), key=recency_key)]

    def cp(what, lbl):
        return "execute-silent(%s cp {1} %s)+change-header(copied %s · Enter jump · Esc close)" % (self_cmd(), what, lbl)
    r = subprocess.run(["fzf", "--with-nth=2..", "--delimiter=\t", "--reverse", "--prompt=agent> ",
                        "--header=Enter jump · ^Y reply line · ^O session id · ^R resume cmd · ^X dir · ^P pane · Esc close",
                        "--bind", "ctrl-y:" + cp("send", "reply line"), "--bind", "ctrl-o:" + cp("id", "session id"),
                        "--bind", "ctrl-r:" + cp("resume", "resume command"), "--bind", "ctrl-x:" + cp("cwd", "dir"),
                        "--bind", "ctrl-p:" + cp("pane", "pane id")],
                       input="\n".join(rows), stdout=subprocess.PIPE, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        return 0
    return cmd_go([r.stdout.split("\t")[0].strip()])


def cmd_pick_new(args):
    rows = ["%s\t%s %4s  %s" % (r["dir"], "*" if r["pinned"] else " ", age(r["last_ms"]), r["short"])
            for r in project_list()]
    r = subprocess.run(["fzf", "--with-nth=2..", "--delimiter=\t", "--reverse", "--print-query", "--prompt=dir> ",
                        "--header=most recent first (* pinned) · Enter select · type a full path to use it · Esc cancel"],
                       input="\n".join(rows), stdout=subprocess.PIPE, text=True)
    lines = r.stdout.splitlines()
    if r.returncode not in (0, 1) or not lines:
        return 0
    d = lines[1].split("\t")[0] if len(lines) > 1 else os.path.expanduser(lines[0].strip())
    if not d or not os.path.isdir(d):
        return 0
    r = subprocess.run(["fzf", "--reverse", "--prompt=start> ", "--header=%s" % short(d)],
                       input="\n".join(sorted(AGENT_CMDS) + ["shell"]), stdout=subprocess.PIPE, text=True)
    agent = r.stdout.strip()
    if r.returncode != 0 or not agent:
        return 0
    return cmd_new([d, "--agent", agent, "--go"])


def cmd_scan(args):
    reg = scan()
    snap = write_registry(reg)
    if "--quiet" not in args:
        print(json.dumps({"agents": len(agents(reg)), "registry": REG, "snapshot": snap}, ensure_ascii=False))
    return 0 if reg.get("tmux") or "--quiet" in args else 1


def cmd_alias(args):
    al = load_json(ALIASES, {})
    if not args:
        print(json.dumps(al, ensure_ascii=False, indent=1))
        return 0
    if len(args) == 2 and args[1] == "--rm":
        al.pop(args[0], None)
    else:
        hit = resolve(args[1], scan()) if len(args) == 2 else []
        if len(hit) != 1:
            print("target %s" % ("ambiguous" if hit else "not found"), file=sys.stderr)
            return 3
        al[args[0]] = hit[0].get("id") or hit[0]["pane_id"]
    save_json(ALIASES, al)
    print(json.dumps(al, ensure_ascii=False))
    return 0


def pick_snapshot(path=None):
    if path:
        return load_json(path, None), path
    bt = boot_time()
    try:
        snaps = sorted(os.listdir(SNAPS), reverse=True)
    except OSError:
        snaps = []
    first = None
    for s in snaps:
        fp = os.path.join(SNAPS, s)
        d = load_json(fp, None)
        if d and d.get("boot") and d["boot"] < bt - 60:
            return d, fp  # newest snapshot from before the current boot
        first = first or (d, fp)
    return first or (load_json(REG, None), REG)


def restore_plan(snap, live=(), only=None):
    q = shlex.quote
    out = []
    by = {}
    for p in snap["panes"]:
        by.setdefault(p["session"], {}).setdefault(p["window"], []).append(p)
    for s, wins in sorted(by.items()):
        if only and s != only:
            continue
        out.append("\n# ---- %s%s" % (s, " (already running, skipped)" if s in live else ""))
        if s in live:
            continue
        first = True
        for w, ps in sorted(wins.items()):
            ps.sort(key=lambda p: p["pane"])
            p0 = ps[0]
            if first:
                out.append("tmux new-session -d -s %s -n %s -c %s" % (q(s), q(p0["window_name"]), q(p0["cwd"])))
                out.append("tmux move-window -s %s -t %s 2>/dev/null || true" % (q(s + ":^"), q("%s:%d" % (s, w))))
                first = False
            else:
                out.append("tmux new-window -d -t %s -n %s -c %s" % (q("%s:%d" % (s, w)), q(p0["window_name"]), q(p0["cwd"])))
            for p in ps[1:]:
                out.append("tmux split-window -d -t %s -c %s" % (q("%s:%d" % (s, w)), q(p["cwd"])))
            out.append("tmux select-layout -t %s %s" % (q("%s:%d" % (s, w)), q(p0["layout"])))
            for p in ps:
                tgt = q("%s:%d.%d" % (s, w, p["pane"]))
                if p.get("kind") == "claude" and p.get("id"):
                    out.append("tmux send-keys -t %s %s Enter" % (tgt, q("%s --resume %s" % (AGENT_CMDS["claude"], p["id"]))))
                elif p.get("kind") == "codex" and p.get("id"):
                    note = "" if p.get("id_source") in ("hook", "footer") else "   # unconfirmed (%s): check first" % p.get("id_source")
                    out.append("tmux send-keys -t %s %s Enter%s" % (tgt, q("%s resume %s" % (AGENT_CMDS["codex"], p["id"])), note))
                elif p.get("kind"):
                    out.append("# %s %s: no session id recorded, start it manually" % (tgt, p["kind"]))
    return out


def cmd_restore(args):
    if "--plan" not in args:
        print("only `ag restore --plan` is supported (prints commands, never executes)", file=sys.stderr)
        return 2
    src = args[args.index("--from") + 1] if "--from" in args else None
    snap, fp = pick_snapshot(src)
    if not snap:
        print("no snapshot available", file=sys.stderr)
        return 1
    live = set() if "--all" in args else {p["session"] for p in scan()["panes"]}
    only = args[args.index("--session") + 1] if "--session" in args else None
    print("# snapshot: %s  (%s)\n# plan only: review, then run section by section; running sessions are skipped." % (
        fp, snap.get("ts")))
    print("\n".join(restore_plan(snap, live, only)))
    return 0


def cmd_hook(args):
    """Codex hook: stdin JSON carries session_id; record pane / codex pid. Silent, always exits 0."""
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        d = json.loads(raw) if raw.strip() else {}
        sid = d.get("session_id") or d.get("sessionId") or d.get("thread_id")
        if not sid:
            return 0
        procs, _ = proc_table()
        pid, cpid = os.getpid(), None
        for _ in range(12):
            pid = procs.get(pid, (0, ""))[0]
            if not pid:
                break
            if procs.get(pid, (0, ""))[1] == "codex":
                cpid = pid
                break
        append_jsonl(HOOKLOG, {"ts": now_iso(), "event": args[1] if len(args) > 1 else "", "session_id": sid,
                               "pane": os.environ.get("TMUX_PANE"), "cwd": d.get("cwd") or os.getcwd(),
                               "codex_pid": cpid})
        if os.path.getsize(HOOKLOG) > 4 * 1024 * 1024:
            with open(HOOKLOG) as f:
                lines = f.readlines()[-3000:]
            tmp = HOOKLOG + ".tmp"
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                f.writelines(lines)
            os.replace(tmp, HOOKLOG)
    except Exception:
        pass
    return 0


def cmd_tmux_snippet(args):
    ag = shutil.which("ag") or "ag"
    print('''# panepost — add to ~/.tmux.conf, then: tmux source-file ~/.tmux.conf
# prefix + A : list agents (Enter jump; ^Y copy reply line)   prefix + N : start an agent in a directory
# prefix + a : copy this pane's reply line
bind-key A display-popup -E -w 90%% -h 75%% "%(ag)s pick || { echo; echo 'ag pick failed, press Enter'; read -r _; }"
bind-key N display-popup -E -w 80%% -h 70%% "%(ag)s pick-new || { echo; echo 'ag pick-new failed, press Enter'; read -r _; }"
bind-key a run-shell -b "%(ag)s me --pane '#{pane_id}' --copy >/dev/null"''' % {"ag": ag})
    return 0


def cmd_codex_hook_snippet(args):
    ag = shutil.which("ag") or "ag"
    hook = lambda ev: {"hooks": [{"type": "command", "command": "%s hook codex %s" % (ag, ev), "timeout": 2}]}
    print("# Merge into ~/.codex/hooks.json (append to existing arrays; keep your other hooks):")
    print(json.dumps({"hooks": {"SessionStart": [hook("SessionStart")], "UserPromptSubmit": [hook("UserPromptSubmit")]}},
                     indent=2))
    return 0


COMMANDS = {"ls": cmd_ls, "send": cmd_send, "go": cmd_go, "where": cmd_where, "pick": cmd_pick, "scan": cmd_scan,
            "restore": cmd_restore, "alias": cmd_alias, "hook": cmd_hook, "new": cmd_new,
            "projects": cmd_projects, "pick-new": cmd_pick_new, "pin": cmd_pin, "cp": cmd_cp, "me": cmd_me,
            "tmux-snippet": cmd_tmux_snippet, "codex-hook-snippet": cmd_codex_hook_snippet}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    if argv[0] in ("-V", "--version", "version"):
        print("panepost %s" % __version__)
        return 0
    if argv[0] not in COMMANDS:
        print("unknown command %s\n%s" % (argv[0], __doc__), file=sys.stderr)
        return 2
    return COMMANDS[argv[0]](argv[1:])
