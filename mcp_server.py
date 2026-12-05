#!/usr/bin/env python3
"""MCP server that drives a Ladybird browser through its WebDriver server.

On first use it starts ladybird-driver with a lasting profile and opens one browser
window that the person and every agent running this server share. Standard
library only.
"""
import argparse
import fcntl
import ipaddress
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_MESSAGE_BYTES = 4 * 1024 * 1024
ELEMENT_KEY = "element-6066-11e4-a52e-4f735466cecf"
DEBUG = os.getenv("LADYBIRD_MCP_DEBUG", "0") not in ("0", "", "false", "False")
FRAMING = "json"

# WebDriver key codepoints (https://w3c.github.io/webdriver/#keyboard-actions).
KEYS = {
    "enter": "", "return": "", "tab": "", "escape": "",
    "esc": "", "backspace": "", "delete": "", "space": "",
    "arrowup": "", "arrowdown": "", "arrowleft": "",
    "arrowright": "", "pageup": "", "pagedown": "",
    "home": "", "end": "", "shift": "", "control": "",
    "ctrl": "", "alt": "", "meta": "",
}


def _log(message: str) -> None:
    if DEBUG:
        print(f"[ladybird-mcp] {message}", file=sys.stderr, flush=True)


class ToolError(Exception):
    pass


class WebDriverError(ToolError):
    def __init__(self, error: str, message: str):
        self.error = error
        super().__init__(f"{error}: {message}" if message else error)


# --- Page scripts --------------------------------------------------------------

# Lists headings and the elements a person can act on, in document order, and
# returns the actionable ones so WebDriver hands back element references for them.
SNAPSHOT_JS = r"""
const maxItems = arguments[0], viewportOnly = arguments[1];
const SEL = 'a[href],button,input:not([type=hidden]),select,textarea,summary,' +
  '[role=button],[role=link],[role=tab],[role=menuitem],[role=menuitemcheckbox],' +
  '[role=checkbox],[role=radio],[role=switch],[role=option],[role=combobox],' +
  '[role=textbox],[role=searchbox],[role=slider],[contenteditable=""],' +
  '[contenteditable=true],[tabindex]:not([tabindex="-1"]),iframe,frame,' +
  'h1,h2,h3,h4,h5,h6,[role=heading],[role=dialog],[role=alertdialog],[role=alert]';
const found = [];
const seen = new Set();
(function collect(root) {
  for (const el of root.querySelectorAll(SEL)) if (!seen.has(el)) { seen.add(el); found.push(el); }
  for (const el of root.querySelectorAll('*')) if (el.shadowRoot) collect(el.shadowRoot);
})(document);
if (found.some(e => e.getRootNode() !== document)) {
  found.sort((a, b) => a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1);
}
const clean = s => (s || '').replace(/\s+/g, ' ').trim();
const cut = (s, n) => s.length > n ? s.slice(0, n - 1) + '…' : s;
function visible(el) {
  const r = el.getBoundingClientRect();
  if (r.width === 0 && r.height === 0) return false;
  const st = getComputedStyle(el);
  if (st.visibility === 'hidden' || st.display === 'none') return false;
  if (viewportOnly && (r.bottom < 0 || r.top > innerHeight || r.right < 0 || r.left > innerWidth)) return false;
  return true;
}
function nameOf(el) {
  let n = el.getAttribute('aria-label') || '';
  const lb = el.getAttribute('aria-labelledby');
  if (!n && lb) n = lb.split(/\s+/).map(id => { const e = document.getElementById(id); return e ? e.textContent : ''; }).join(' ');
  if (!n && el.labels && el.labels.length) n = el.labels[0].innerText || el.labels[0].textContent;
  if (!n && /^(INPUT|TEXTAREA)$/.test(el.tagName)) n = el.placeholder || '';
  if (!n && !/^(INPUT|SELECT|TEXTAREA)$/.test(el.tagName)) n = el.innerText || el.textContent || '';
  if (!n) n = el.getAttribute('title') || el.getAttribute('alt') || '';
  if (!n) { const i = el.querySelector && el.querySelector('img[alt]'); if (i) n = i.getAttribute('alt'); }
  if (!n && el.tagName === 'INPUT' && /^(submit|button|reset)$/.test(el.type)) n = el.value;
  if (!n && /^I?FRAME$/.test(el.tagName)) n = el.getAttribute('name') || el.getAttribute('src') || '';
  return cut(clean(n), 90);
}
function roleOf(el) {
  const r = el.getAttribute('role');
  if (r) return r;
  const t = el.tagName.toLowerCase();
  if (t === 'a') return 'link';
  if (t === 'button' || t === 'summary') return 'button';
  if (t === 'select') return el.multiple ? 'select:multiple' : 'select';
  if (t === 'iframe' || t === 'frame') return 'frame';
  if (t === 'textarea') return 'textbox';
  if (t === 'input') {
    const ty = (el.type || 'text').toLowerCase();
    if (ty === 'checkbox' || ty === 'radio') return ty;
    if (/^(submit|button|reset|image)$/.test(ty)) return 'button';
    if (ty === 'file') return 'file';
    return ty === 'text' ? 'textbox' : 'textbox:' + ty;
  }
  if (el.isContentEditable) return 'editable';
  return t;
}
const lines = [], elements = [];
let truncated = false;
const actionable = new Set();
for (const el of found) {
  if (!visible(el)) continue;
  const tag = el.tagName.toLowerCase();
  const role = el.getAttribute('role');
  if (/^h[1-6]$/.test(tag) || role === 'heading') {
    const lvl = /^h[1-6]$/.test(tag) ? +tag[1] : +(el.getAttribute('aria-level') || 2);
    const t = cut(clean(el.innerText || el.textContent), 120);
    if (t) lines.push('#'.repeat(lvl) + ' ' + t);
    continue;
  }
  if (role === 'dialog' || role === 'alertdialog' || role === 'alert') {
    lines.push('[' + role + '] ' + cut(clean(el.getAttribute('aria-label') || el.innerText), 160));
    continue;
  }
  // Skip a focusable wrapper inside an element already listed with the same name.
  const name = nameOf(el);
  let p = el.parentElement, dup = false;
  while (p) { if (actionable.has(p) && p.__mcpName === name) { dup = true; break; } p = p.parentElement; }
  if (dup) continue;
  if (elements.length >= maxItems) { truncated = true; break; }
  actionable.add(el); el.__mcpName = name;
  let line = '[' + (elements.length + 1) + '] ' + roleOf(el) + ' "' + name + '"';
  if (tag === 'a') {
    const href = el.getAttribute('href') || '';
    if (href && !href.startsWith('javascript:') && href !== '#') {
      let h = href;
      try { const u = new URL(el.href); h = u.origin === location.origin ? u.pathname + u.search + u.hash : u.href; } catch (e) {}
      line += ' -> ' + cut(h, 80);
    }
  }
  if (/^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName)) {
    if (el.type === 'checkbox' || el.type === 'radio') line += el.checked ? ' [checked]' : ' [unchecked]';
    else if (el.type === 'password') line += el.value ? ' value=<hidden>' : ' value=""';
    else if (el.tagName === 'SELECT') {
      line += ' value="' + cut([...el.selectedOptions].map(o => clean(o.text)).join(', '), 60) + '"';
      const opts = [...el.options].map(o => clean(o.text));
      line += ' options: ' + cut(opts.slice(0, 12).join(' | '), 200) + (opts.length > 12 ? ' | … (' + opts.length + ' in all)' : '');
    }
    else if (el.type === 'file') line += ' files="' + cut([...(el.files || [])].map(f => f.name).join(', '), 60) + '"';
    else line += ' value="' + cut(el.value || '', 60) + '"';
  }
  const ac = el.getAttribute('aria-checked'), ae = el.getAttribute('aria-expanded'), as = el.getAttribute('aria-selected');
  if (ac) line += ' [checked=' + ac + ']';
  if (ae) line += ' [expanded=' + ae + ']';
  if (as === 'true') line += ' [selected]';
  if (el.disabled || el.getAttribute('aria-disabled') === 'true') line += ' [disabled]';
  if (el === document.activeElement) line += ' [focused]';
  lines.push(line);
  elements.push(el);
}
const de = document.documentElement;
return {
  url: location.href, title: document.title, lines, elements, truncated,
  scroll: { y: Math.round(scrollY), height: Math.round(de.scrollHeight), viewport: innerHeight },
};
"""

READ_TEXT_JS = "const el = arguments[0] || document.body; return el ? (el.innerText || el.textContent || '') : '';"

# Recognizes pages that block or challenge automated browsers: bot walls, Cloudflare
# and similar interstitials, and captchas. Phrases are only matched on short pages,
# so an article that merely mentions "captcha" is not taken for a block page.
BLOCK_CHECK_JS = r"""
const text = (document.body ? (document.body.innerText || '') : '').slice(0, 6000);
const title = document.title || '';
const short = text.length < 3000;
const hay = (title + '\n' + (short ? text : '')).toLowerCase();
const phrases = [
  ['interstitial', /just a moment\.\.\.|checking your browser|checking if the site connection is secure|verifying you are human\. this may take|please wait while we verify/],
  ['blocked', /access (is )?(temporarily )?(restricted|denied)|unusual (traffic|activity) from your (computer|device|network)|you have been blocked|sorry, you have been blocked|request (was )?blocked|attention required!? \| cloudflare|pardon our interruption|automated (bot )?(access|activity|queries)|are you a robot|not a robot|bot detection|error 1020|access to this page has been denied/],
  ['challenge', /verify (that )?you are (a )?human|press (&|and) hold|complete the security check|solve the (captcha|puzzle)|confirm you are human/],
];
for (const [kind, re] of phrases) {
  const m = hay.match(re);
  if (m) return { kind, evidence: m[0] };
}
const widgets = [
  ['iframe[src*="challenges.cloudflare.com"], #challenge-form, #cf-challenge-running, .cf-turnstile', 'Cloudflare challenge'],
  ['iframe[src*="hcaptcha.com"], .h-captcha', 'hCaptcha'],
  ['iframe[src*="recaptcha"], .g-recaptcha', 'reCAPTCHA'],
  ['#px-captcha, iframe[src*="captcha-delivery.com"]', 'PerimeterX/DataDome captcha'],
];
for (const [sel, name] of widgets) {
  const el = document.querySelector(sel);
  if (el) {
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) return { kind: short ? 'challenge' : 'captcha', evidence: name };
  }
}
return null;
"""

WAIT_JS = r"""
const text = arguments[0], selector = arguments[1];
if (selector) { try { if (!document.querySelector(selector)) return false; } catch (e) { return 'bad selector: ' + e.message; } }
if (text && !(document.body && (document.body.innerText || '').includes(text))) return false;
return document.readyState === 'complete' || document.readyState === 'interactive';
"""


# --- WebDriver client ----------------------------------------------------------

# Replaces alert/confirm/prompt for the length of one input command. Ladybird's
# WebDriver blocks for good when a dialog opens while it is dispatching a click or
# key press (seen in 2026.49.1; LadybirdBrowser/ladybird#17107), so during those
# commands the page gets an answer straight away and the call is recorded for the
# agent to report.
DIALOG_GUARD_JS = r"""
const accept = arguments[0], promptText = arguments[1];
if (window.__mcpDialogGuard) return;
const orig = { alert: window.alert, confirm: window.confirm, prompt: window.prompt };
const log = [];
window.__mcpDialogGuard = { orig, log };
window.alert = m => { log.push({ type: 'alert', message: String(m ?? '') }); };
window.confirm = m => { log.push({ type: 'confirm', message: String(m ?? ''), answer: accept }); return accept; };
window.prompt = (m, d) => {
  const answer = accept ? (promptText ?? d ?? '') : null;
  log.push({ type: 'prompt', message: String(m ?? ''), answer });
  return answer;
};
"""

DIALOG_RESTORE_JS = r"""
const g = window.__mcpDialogGuard;
if (!g) return [];
Object.assign(window, g.orig);
delete window.__mcpDialogGuard;
return g.log;
"""


class Browser:
    """One shared Ladybird window, reached through ladybird-driver.

    Managed mode (default): the first tool that needs the browser starts
    ladybird-driver on a free loopback port with a lasting profile, and opens its
    window. The port, the driver's process group and the session id live in a state
    file, so every MCP server process (Claude, Codex, ...) uses the same window, and
    the window outlives the agent that opened it until browser_close.

    Attach mode (--driver URL): use a driver the person started themselves.
    """

    def __init__(self, opts: argparse.Namespace):
        self.attach_url = opts.driver.rstrip("/") if opts.driver else None
        self.base = self.attach_url
        self.allow_domains = [d.lower().lstrip(".") for d in opts.allow_domain]
        self.timeout = opts.timeout
        self.profile = opts.profile
        self.headless = opts.headless
        self.driver_command = opts.driver_command
        self.session_id: Optional[str] = None
        self.refs: Dict[int, str] = {}
        # Frames entered with browser_frame, outermost first: (element id, label).
        self.frames: List[Any] = []
        runtime = os.getenv("XDG_RUNTIME_DIR") or f"/tmp/ladybird-mcp-{os.getuid()}"
        self.state_dir = opts.state_dir or os.path.join(runtime, "ladybird-mcp")
        if self.attach_url:
            parsed = urllib.parse.urlparse(self.attach_url)
            name = f"attach-{parsed.hostname}-{parsed.port}.json"
        else:
            name = f"shared-{self.profile}.json"
        self.state_path = os.path.join(self.state_dir, name)
        state_home = os.getenv("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
        self.log_path = os.path.join(state_home, "ladybird", "driver.log")
        # Never send driver traffic through an http_proxy from the environment.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # HTTP
    def _http(self, method: str, path: str, body: Any = None, timeout: Optional[float] = None) -> Any:
        if not self.base:
            raise ToolError("No shared browser is open. Use browser_open.")
        data = None if body is None else json.dumps(body).encode("utf-8")
        if method == "POST" and data is None:
            data = b"{}"
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json; charset=utf-8"})
        _log(f"{method} {path}")
        try:
            with self.opener.open(req, timeout=timeout or self.timeout) as resp:
                payload = resp.read()
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            try:
                value = json.loads(payload.decode("utf-8")).get("value", {})
            except (ValueError, AttributeError):
                raise ToolError(f"WebDriver HTTP {exc.code}: {payload[:200]!r}")
            raise WebDriverError(value.get("error", f"http {exc.code}"), value.get("message", ""))
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            if "timed out" in str(reason):
                raise ToolError(f"The browser did not answer in time ({reason}). If the window shows a "
                                "dialog, answer it there; otherwise browser_close and browser_open restart it.")
            raise ToolError(f"Cannot reach the Ladybird WebDriver server at {self.base} ({reason}). "
                            + ("Use browser_open to start the shared browser again." if not self.attach_url
                               else "Is ladybird-driver still running?"))
        try:
            return json.loads(payload.decode("utf-8")).get("value")
        except ValueError:
            raise ToolError(f"WebDriver sent a non-JSON reply: {payload[:200]!r}")

    # State file
    def _read_state(self) -> Dict[str, Any]:
        try:
            with open(self.state_path) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def _write_state(self, **changes: Any) -> None:
        state = self._read_state()
        state.update(changes)
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        tmp = f"{self.state_path}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump(state, fh)
        os.replace(tmp, self.state_path)

    def _clear_state(self) -> None:
        try:
            os.unlink(self.state_path)
        except FileNotFoundError:
            pass

    # Driver process (managed mode)
    @staticmethod
    def _pid_alive(pid: Any) -> bool:
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _reachable(self, base: str) -> bool:
        try:
            req = urllib.request.Request(base + "/status", method="GET")
            with self.opener.open(req, timeout=3) as resp:
                resp.read()
            return True
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
            return False

    def _find_driver_command(self) -> str:
        for candidate in (self.driver_command, shutil.which("ladybird-driver"),
                          os.path.expanduser("~/.local/bin/ladybird-driver")):
            if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        raise ToolError("ladybird-driver was not found on PATH. Install Ladybird, or start the MCP "
                        "server with --driver-command /path/to/ladybird-driver.")

    def _launch_driver(self) -> None:
        command = self._find_driver_command()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        argv = [command, "--port", str(port), "--profile", self.profile]
        if self.headless:
            argv.append("--headless")
        os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
        with open(self.log_path, "ab") as log:
            log.write(f"\n=== {time.strftime('%F %T')} {' '.join(argv)}\n".encode())
            log.flush()
            # The driver must outlive this MCP server. appimage-run starts it under
            # `bwrap --die-with-parent`, so a shell that stays alive is put in between
            # as bwrap's parent: run directly, the driver died with the agent that
            # opened the window. A new session and process group keep it clear of the
            # agent's terminal signals and let browser_close end the whole tree.
            proc = subprocess.Popen(["/bin/sh", "-c", '"$@" & wait $!', "ladybird-mcp-driver", *argv],
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        base = f"http://127.0.0.1:{port}"
        deadline = time.time() + 60
        while time.time() < deadline:
            if proc.poll() is not None:
                raise ToolError(f"ladybird-driver exited with status {proc.returncode}. See {self.log_path}.")
            if self._reachable(base):
                self.base = base
                self.session_id, self.refs, self.frames = None, {}, []
                self._write_state(port=port, pgid=proc.pid, session_id=None, profile=self.profile)
                return
            time.sleep(0.25)
        self._kill_group(proc.pid)
        raise ToolError(f"ladybird-driver did not start listening within 60s. See {self.log_path}.")

    def _kill_group(self, pgid: Any) -> None:
        if not self._pid_alive(pgid):
            return
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return
        for _ in range(20):
            if not self._pid_alive(pgid):
                return
            time.sleep(0.1)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def _ensure_driver(self, launch: bool) -> bool:
        if self.attach_url:
            return True
        state = self._read_state()
        if state.get("port") and self._pid_alive(state.get("pgid")):
            base = f"http://127.0.0.1:{state['port']}"
            if self._reachable(base):
                self.base = base
                return True
        if not launch:
            return False
        # Serialize launches so two agents starting at once share one browser.
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        with open(self.state_path + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self._read_state()
            if state.get("port") and self._pid_alive(state.get("pgid")):
                base = f"http://127.0.0.1:{state['port']}"
                if self._reachable(base):
                    self.base = base
                    return True
            self._kill_group(state.get("pgid"))
            self._launch_driver()
        return True

    # Session
    def _alive(self, session_id: str) -> bool:
        try:
            self._http("GET", f"/session/{session_id}/url", timeout=10)
            return True
        except WebDriverError as exc:
            # Only a gone session is dead; an open dialog or a closed current tab
            # makes this probe fail too, but the session is still usable.
            return exc.error != "invalid session id"

    def session(self, launch: bool = True) -> str:
        if not self._ensure_driver(launch):
            raise ToolError("No shared browser is open. Use browser_open.")
        for candidate in (self.session_id, self._read_state().get("session_id")):
            if candidate and self._alive(candidate):
                if candidate != self.session_id:
                    self.session_id, self.refs, self.frames = candidate, {}, []
                return candidate
        if not launch:
            raise ToolError("The shared browser window was closed. Use browser_open.")
        caps = {"capabilities": {"alwaysMatch": {
            "unhandledPromptBehavior": "ignore",
            "timeouts": {"pageLoad": 60000, "script": 30000, "implicit": 0},
        }}}
        try:
            value = self._http("POST", "/session", caps, timeout=90)
        except WebDriverError as exc:
            hint = ("Another program holds this driver's only session; close it or restart the driver."
                    if self.attach_url else "Try browser_close, then browser_open.")
            raise ToolError(f"Could not open the browser window ({exc}). {hint}")
        self.session_id, self.refs, self.frames = value["sessionId"], {}, []
        self._write_state(session_id=self.session_id)
        return self.session_id

    def close(self) -> str:
        state = self._read_state()
        if not self._ensure_driver(launch=False):
            self._clear_state()
            return "No shared browser was open."
        sid = self.session_id or state.get("session_id")
        if sid:
            try:
                self._http("DELETE", f"/session/{sid}", timeout=15)
            except ToolError:
                pass
        self.session_id, self.refs, self.frames = None, {}, []
        if self.attach_url:
            self._clear_state()
            return "Closed the browser window. The driver you started is still running."
        self._kill_group(state.get("pgid"))
        self._clear_state()
        self.base = None
        return "Closed the shared browser and stopped its driver."

    def cmd(self, method: str, path: str, body: Any = None, timeout: Optional[float] = None) -> Any:
        sid = self.session()
        try:
            return self._http(method, f"/session/{sid}{path}", body, timeout)
        except WebDriverError as exc:
            hint = {
                "stale element reference": "The page changed since the snapshot. Run browser_snapshot again.",
                "no such element": "Run browser_snapshot again to get current refs.",
                "unexpected alert open": "A dialog is open. Use browser_dialog to read and answer it.",
                "element click intercepted": "Something covers the element (a popup or banner?). Take a screenshot.",
                "element not interactable": "The element can't take input now (hidden, disabled or off-screen).",
                "no such window": "The current tab was closed. Use browser_tabs to switch to another.",
            }.get(exc.error)
            raise ToolError(f"{exc} {hint}" if hint else str(exc))

    def execute(self, script: str, args: Optional[List[Any]] = None, timeout: Optional[float] = None) -> Any:
        return self.cmd("POST", "/execute/sync", {"script": script, "args": args or []}, timeout)

    def guarded(self, action, accept: bool = False, prompt_text: Optional[str] = None) -> str:
        """Runs an input command with dialogs answered in-page; returns a note about any."""
        try:
            self.execute(DIALOG_GUARD_JS, [accept, prompt_text])
        except ToolError:
            pass  # e.g. a dialog is already open; the action will report it
        action()
        try:
            dialogs = self.execute(DIALOG_RESTORE_JS) or []
        except ToolError:
            dialogs = []  # navigated away: the guard went with the old page
        notes = []
        for d in dialogs:
            if d["type"] == "alert":
                notes.append(f"The page showed an alert: {d['message']!r}.")
            else:
                answer = d.get("answer")
                shown = "OK" if answer not in (False, None) else "Cancel"
                if d["type"] == "prompt" and answer is not None:
                    shown += f" with {answer!r}"
                notes.append(f"The page asked {d['type']}({d['message']!r}); answered {shown}.")
        if notes and not accept and any(d["type"] != "alert" for d in dialogs):
            notes.append("To answer OK instead, repeat the action with accept_dialogs: true "
                         "(after checking with the person if it deletes, sends or buys anything).")
        return (" " + " ".join(notes)) if notes else ""

    # Pacing and block handling. Shared through the state file, so a block that one
    # agent hit also stops the others from hammering the same site.
    MIN_NAV_GAP = 2.0          # seconds between page loads started by agents
    BLOCK_MEMORY = 15 * 60     # seconds a site stays marked as blocking us

    def pace(self) -> None:
        last = self._read_state().get("last_nav", 0)
        wait = last + self.MIN_NAV_GAP - time.time()
        if 0 < wait <= self.MIN_NAV_GAP:
            time.sleep(wait)
        self._write_state(last_nav=time.time())

    @staticmethod
    def _host(url: str) -> str:
        return (urllib.parse.urlparse(url).hostname or "").lower()

    def refuse_if_blocked(self, url: str, force: bool) -> None:
        host = self._host(url)
        since = self._read_state().get("blocked", {}).get(host)
        if since and time.time() - since < self.BLOCK_MEMORY and not force:
            mins = int((time.time() - since) // 60)
            raise ToolError(f"{host} blocked this browser {mins} min ago; loading it again would likely "
                            "extend the block. Ask the person to open it and pass the check in the window "
                            "(then call again with force: true), or get the content another way, such as "
                            "a plain web fetch or another source.")

    def check_block(self) -> str:
        """Looks for a block or challenge page in the current tab; returns a note."""
        try:
            found = self.execute(BLOCK_CHECK_JS)
            # Interstitials ("Just a moment...") often pass by themselves.
            deadline = time.time() + 10
            while found and found.get("kind") == "interstitial" and time.time() < deadline:
                time.sleep(1)
                found = self.execute(BLOCK_CHECK_JS)
            url = self.cmd("GET", "/url")
        except ToolError:
            return ""
        host = self._host(url)
        blocked = dict(self._read_state().get("blocked", {}))
        if not found:
            if host in blocked:
                del blocked[host]  # the person got through, or the block lapsed
                self._write_state(blocked=blocked)
            return ""
        kind, evidence = found.get("kind"), found.get("evidence")
        if kind == "captcha":
            return (f"\nNote: the page contains a captcha ({evidence}). If you need to get past it, "
                    "ask the person to solve it in the window; don't try to solve it yourself.")
        if host:
            blocked[host] = time.time()
            self._write_state(blocked=blocked)
        what = {"interstitial": "is stuck on a browser check",
                "challenge": "is asking for a human check",
                "blocked": "has blocked this browser"}.get(kind, "has blocked this browser")
        return (f"\nWARNING: {host or 'this site'} {what} (matched: {evidence!r}). Don't reload or retry; "
                "that tends to extend the block. Options: ask the person to pass the check in the window "
                "(their session cookies are kept in the profile), or for read-only tasks get the "
                "content another way, such as a plain web fetch or another source covering the same thing.")

    def bring_to_front(self) -> None:
        """Shows WebDriver's current tab. In a real window Ladybird 2026.49.1 never
        answers a screenshot of a tab that is in the background (e.g. after the
        person or a target=_blank link opened another tab), and every later
        command then hangs (LadybirdBrowser/ladybird#17109); switching to the tab
        first brings it to the front."""
        current = self.cmd("GET", "/window")
        self.cmd("POST", "/window", {"handle": current})
        # Switching tabs returns WebDriver to the top-level page; go back into the
        # frames the agent had entered.
        try:
            for frame_id, _ in self.frames:
                self.cmd("POST", "/frame", {"id": {ELEMENT_KEY: frame_id}})
        except ToolError:
            self.frames = []

    def at_top(self) -> None:
        """Navigation and tab switches put WebDriver back on the top-level page."""
        self.frames, self.refs = [], {}

    def frame_note(self) -> str:
        if not self.frames:
            return ""
        return "\nInside frame: " + " > ".join(label for _, label in self.frames) + " (browser_frame to leave)"

    # Element targets
    def element(self, args: Dict[str, Any]) -> str:
        if args.get("ref") is not None:
            ref = int(args["ref"])
            if ref not in self.refs:
                raise ToolError(f"Unknown ref {ref}. Run browser_snapshot first (refs reset on each snapshot).")
            return self.refs[ref]
        if args.get("selector"):
            value = self.cmd("POST", "/element", {"using": "css selector", "value": args["selector"]})
            return value[ELEMENT_KEY]
        raise ToolError("Give either ref (from browser_snapshot) or selector (CSS).")

    def check_url_allowed(self, url: str) -> None:
        if not self.allow_domains:
            return
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if not any(host == d or host.endswith("." + d) for d in self.allow_domains):
            raise ToolError(f"{host or url} is not in the allowed domains: {', '.join(self.allow_domains)}")


# --- Tools ---------------------------------------------------------------------

def _text(text: str) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _page_line(b: Browser) -> str:
    try:
        return f"{b.cmd('GET', '/title')} — {b.cmd('GET', '/url')}{b.frame_note()}"
    except ToolError as exc:
        if "unexpected alert open" not in str(exc):
            raise
        return "(a dialog is open in the page; read and answer it with browser_dialog)"


def tool_status(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    if not b._ensure_driver(launch=False):
        return _text("No shared browser is open. browser_open starts one.")
    try:
        b.session(launch=False)
    except ToolError as exc:
        return _text(str(exc))
    handles = b.cmd("GET", "/window/handles")
    mode = f"attached to {b.base}" if b.attach_url else f"profile '{b.profile}', driver {b.base}"
    return _text(f"Shared browser is open ({mode}).\nTabs: {len(handles)}\nPage: {_page_line(b)}")


def tool_open(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    was_open = b._ensure_driver(launch=False)
    if was_open:
        try:
            b.session(launch=False)
        except ToolError:
            was_open = False
    b.session()
    page = f"Page: {_page_line(b)}"
    if args.get("url"):
        page = tool_navigate(b, {"url": args["url"], "force": args.get("force")})["content"][0]["text"]
    state = "Reusing the shared browser window" if was_open else "Opened a shared browser window"
    return _text(f"{state} (profile '{b.profile}'). The person can see and use it too.\n{page}")


def tool_close(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    return _text(b.close())


def tool_navigate(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    action = args.get("action")
    url = args.get("url")
    force = bool(args.get("force"))
    if url:
        if "://" not in url and not url.startswith(("about:", "file:", "data:")):
            url = "https://" + url
        b.check_url_allowed(url)
        b.refuse_if_blocked(url, force)
        b.pace()
        b.cmd("POST", "/url", {"url": url}, timeout=90)
    elif action in ("back", "forward", "refresh"):
        if action == "refresh":
            b.refuse_if_blocked(b.cmd("GET", "/url"), force)
        b.pace()
        b.cmd("POST", f"/{action}", timeout=90)
    else:
        raise ToolError("Give url, or action: back, forward or refresh.")
    b.at_top()
    block = b.check_block()  # first: it may wait out a "Just a moment..." page
    return _text(f"Now at: {_page_line(b)}{block}")


def tool_snapshot(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    max_items = int(args.get("max_items") or 200)
    value = b.execute(SNAPSHOT_JS, [max_items, bool(args.get("viewport_only"))])
    b.refs = {i + 1: el[ELEMENT_KEY] for i, el in enumerate(value["elements"])}
    s = value["scroll"]
    head = [f"{value['title']} — {value['url']}",
            f"scroll {s['y']}/{max(s['height'] - s['viewport'], 0)}px, viewport {s['viewport']}px", ""]
    tail = [f"... more than {max_items} elements; raise max_items or use viewport_only."] if value["truncated"] else []
    if b.frames:
        head.insert(1, b.frame_note().strip())
    return _text("\n".join(head + value["lines"] + tail))


def tool_click(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    el = b.element(args)
    fallback = ""

    def click() -> None:
        nonlocal fallback
        try:
            b.cmd("POST", f"/element/{el}/click", timeout=45)
        except ToolError as exc:
            if "intercepted" not in str(exc) and "not interactable" not in str(exc):
                raise
            # Fall back to a DOM click, which ignores whatever covers the element.
            b.execute("arguments[0].click();", [{ELEMENT_KEY: el}])
            fallback = f" (WebDriver click failed: {str(exc).split('.')[0]}; used a JavaScript click instead)"

    before = set(b.cmd("GET", "/window/handles"))
    url_before = b.cmd("GET", "/url")
    dialogs = b.guarded(click, bool(args.get("accept_dialogs")), args.get("prompt_text"))
    time.sleep(0.3)
    # A link with target=_blank opens a new tab in front, while WebDriver stays on
    # the old one. Follow it, as the person would see it, and so that a screenshot
    # never targets the tab left behind (see Browser.bring_to_front).
    new_tabs = [h for h in b.cmd("GET", "/window/handles") if h not in before]
    followed = ""
    if new_tabs:
        b.cmd("POST", "/window", {"handle": new_tabs[-1]})
        b.at_top()
        followed = " It opened a new tab; now working in that tab (browser_tabs to go back)."
    block = ""
    try:
        if new_tabs or b.cmd("GET", "/url") != url_before:
            block = b.check_block()
    except ToolError:
        pass
    return _text(f"Clicked{fallback}.{dialogs}{followed} Now at: {_page_line(b)}{block}")


def tool_type(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    el = b.element(args)
    if args.get("clear", True):
        try:
            b.cmd("POST", f"/element/{el}/clear")
        except ToolError:
            pass  # contenteditable and some custom widgets can't be cleared
    text = str(args.get("text", ""))
    if args.get("submit"):
        text += KEYS["enter"]
    dialogs = b.guarded(lambda: b.cmd("POST", f"/element/{el}/value", {"text": text}, timeout=45),
                        bool(args.get("accept_dialogs")), args.get("prompt_text"))
    return _text("Typed" + (" and pressed Enter" if args.get("submit") else "") + "." + dialogs)


def tool_press_key(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    keys = []
    for part in str(args.get("keys", "")).split("+"):
        k = part.strip()
        if not k:
            continue
        keys.append(KEYS.get(k.lower(), k if len(k) == 1 else None))
        if keys[-1] is None:
            raise ToolError(f"Unknown key {k!r}. Known: {', '.join(sorted(KEYS))}, or one character.")
    if not keys:
        raise ToolError("Give keys, e.g. Enter, Escape, ArrowDown, ctrl+a.")
    actions = [{"type": "keyDown", "value": k} for k in keys] + [{"type": "keyUp", "value": k} for k in reversed(keys)]

    def press() -> None:
        try:
            b.cmd("POST", "/actions", {"actions": [{"type": "key", "id": "keyboard", "actions": actions}]}, timeout=45)
            b.cmd("DELETE", "/actions")
        except ToolError as exc:
            if "timed out" in str(exc) or "did not answer" in str(exc):
                raise
            active = b.cmd("GET", "/element/active")[ELEMENT_KEY]
            b.cmd("POST", f"/element/{active}/value", {"text": "".join(keys)}, timeout=45)

    dialogs = b.guarded(press, bool(args.get("accept_dialogs")), args.get("prompt_text"))
    return _text(f"Pressed {args['keys']}.{dialogs}")


def tool_scroll(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    if args.get("ref") is not None or args.get("selector"):
        el = b.element(args)
        b.execute("arguments[0].scrollIntoView({block: 'center'});", [{ELEMENT_KEY: el}])
        return _text("Scrolled the element into view.")
    direction = args.get("direction", "down")
    amount = {"down": "innerHeight * 0.8", "up": "-innerHeight * 0.8", "top": None, "bottom": None}
    if direction not in amount:
        raise ToolError("direction must be up, down, top or bottom.")
    if direction == "top":
        js = "scrollTo(0, 0);"
    elif direction == "bottom":
        js = "scrollTo(0, document.documentElement.scrollHeight);"
    else:
        js = f"scrollBy(0, {amount[direction]});"
    y = b.execute(js + " return [Math.round(scrollY), document.documentElement.scrollHeight - innerHeight];")
    return _text(f"Scrolled {direction}: at {y[0]}/{max(y[1], 0)}px.")


def tool_read_text(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    target = [{ELEMENT_KEY: b.element(args)}] if (args.get("ref") is not None or args.get("selector")) else []
    text = b.execute(READ_TEXT_JS, target) or ""
    max_chars = int(args.get("max_chars") or 20000)
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n... truncated at {max_chars} of {len(text)} characters"
    return _text(text)


def tool_screenshot(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    b.bring_to_front()
    if args.get("ref") is not None or args.get("selector"):
        data = b.cmd("GET", f"/element/{b.element(args)}/screenshot", timeout=60)
    else:
        data = b.cmd("GET", "/screenshot", timeout=60)
    return {"content": [{"type": "image", "data": data, "mimeType": "image/png"},
                        {"type": "text", "text": _page_line(b)}]}


def tool_wait_for(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    text, selector = args.get("text"), args.get("selector")
    deadline = time.time() + float(args.get("timeout_ms") or 10000) / 1000
    while True:
        result = b.execute(WAIT_JS, [text, selector])
        if isinstance(result, str):
            raise ToolError(result)
        if result:
            return _text(f"Ready. Page: {_page_line(b)}")
        if time.time() > deadline:
            raise ToolError(f"Timed out waiting for {'text ' + repr(text) if text else ''}"
                            f"{' and ' if text and selector else ''}{'selector ' + repr(selector) if selector else ''}.")
        time.sleep(0.25)


def tool_tabs(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    action = args.get("action", "list")
    if action == "new":
        handle = b.cmd("POST", "/window/new", {"type": "tab"})["handle"]
        b.cmd("POST", "/window", {"handle": handle})
        if args.get("url"):
            return tool_navigate(b, {"url": args["url"]})
    elif action == "switch":
        b.cmd("POST", "/window", {"handle": args.get("handle", "")})
    elif action == "close":
        remaining = b.cmd("DELETE", "/window")
        if remaining:
            b.cmd("POST", "/window", {"handle": remaining[0]})
    elif action != "list":
        raise ToolError("action must be list, new, switch or close.")
    if action != "list":
        b.at_top()
    current = b.cmd("GET", "/window")
    handles = b.cmd("GET", "/window/handles")
    lines = [f"{'*' if h == current else ' '} {h}" for h in handles]
    return _text("\n".join(lines) + f"\n\nCurrent (*): {_page_line(b)}")


def tool_dialog(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    action = args.get("action", "read")
    try:
        text = b.cmd("GET", "/alert/text")
    except ToolError as exc:
        if "no such alert" in str(exc):
            return _text("No dialog is open.")
        raise
    if action == "read":
        return _text(f"Dialog says: {text}")
    if args.get("prompt_text") is not None:
        b.cmd("POST", "/alert/text", {"text": str(args["prompt_text"])})
    if action not in ("accept", "dismiss"):
        raise ToolError("action must be read, accept or dismiss.")
    b.cmd("POST", f"/alert/{action}")
    return _text(f"{action.capitalize()}ed the dialog: {text}")


def tool_execute(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    value = b.execute(str(args.get("script", "")), args.get("args") or [])
    return _text(json.dumps(value, indent=1, ensure_ascii=False)[:50000])


FRAME_LABEL_JS = r"""
const f = arguments[0];
if (!f || !/^I?FRAME$/.test(f.tagName)) return null;
return f.getAttribute('title') || f.getAttribute('name') || f.id || f.getAttribute('src') || 'frame';
"""

FRAME_BY_INDEX_JS = "return document.querySelectorAll('iframe, frame')[arguments[0]] || null;"


def tool_frame(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    action = args.get("action", "enter")
    if action == "enter":
        if args.get("index") is not None and args.get("ref") is None and not args.get("selector"):
            found = b.execute(FRAME_BY_INDEX_JS, [int(args["index"])])
            if not found:
                raise ToolError(f"There is no frame number {args['index']} on this page.")
            el = found[ELEMENT_KEY]
        else:
            el = b.element(args)
        label = b.execute(FRAME_LABEL_JS, [{ELEMENT_KEY: el}])
        if label is None:
            raise ToolError("That element is not an <iframe> or <frame>.")
        b.cmd("POST", "/frame", {"id": {ELEMENT_KEY: el}})
        b.frames.append((el, str(label)[:80]))
        b.refs = {}
    elif action == "exit":
        if not b.frames:
            return _text("Already on the top-level page.")
        b.cmd("POST", "/frame/parent")
        b.frames.pop()
        b.refs = {}
    elif action == "top":
        b.cmd("POST", "/frame", {"id": None})
        b.at_top()
    else:
        raise ToolError("action must be enter, exit or top.")
    where = b.execute("return [document.title, location.href];")
    place = b.frame_note().strip() or "On the top-level page."
    return _text(f"{place}\nDocument: {where[0]} — {where[1]}\nRun browser_snapshot to see its elements.")


DBLCLICK_JS = r"""
const el = arguments[0], r = el.getBoundingClientRect();
el.dispatchEvent(new MouseEvent('dblclick', {bubbles: true, cancelable: true, composed: true, view: window,
  detail: 2, button: 0, buttons: 0, clientX: r.left + r.width / 2, clientY: r.top + r.height / 2}));
"""


def tool_mouse(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    action = args.get("action")
    if action not in ("hover", "double_click", "right_click", "drag"):
        raise ToolError("action must be hover, double_click, right_click or drag.")
    el = b.element(args)
    # Pointer actions need the element on screen.
    b.execute("arguments[0].scrollIntoView({block: 'center', inline: 'center'});", [{ELEMENT_KEY: el}])
    origin = {ELEMENT_KEY: el}
    move = {"type": "pointerMove", "origin": origin, "x": 0, "y": 0}
    note = ""
    if action == "hover":
        steps = [move]
    elif action == "right_click":
        steps = [move, {"type": "pointerDown", "button": 2}, {"type": "pointerUp", "button": 2}]
    elif action == "double_click":
        # Ladybird 2026.49.1 delivers the two clicks but never a dblclick event
        # (and without a pause between them, not even the clicks).
        steps = [move, {"type": "pointerDown", "button": 0}, {"type": "pointerUp", "button": 0},
                 {"type": "pause", "duration": 50},
                 {"type": "pointerDown", "button": 0}, {"type": "pointerUp", "button": 0}]
    else:
        to = {"ref": args.get("to_ref"), "selector": args.get("to_selector")}
        if to["ref"] is None and not to["selector"]:
            raise ToolError("drag needs to_ref or to_selector for where to drop.")
        target = b.element(to)
        steps = [move, {"type": "pointerDown", "button": 0},
                 {"type": "pointerMove", "origin": "pointer", "x": 5, "y": 5, "duration": 50},
                 {"type": "pointerMove", "origin": {ELEMENT_KEY: target}, "x": 0, "y": 0, "duration": 300},
                 {"type": "pointerUp", "button": 0}]

    def perform() -> None:
        try:
            b.cmd("POST", "/actions", {"actions": [{"type": "pointer", "id": "mouse",
                  "parameters": {"pointerType": "mouse"}, "actions": steps}]}, timeout=45)
        except ToolError as exc:
            if "move target out of bounds" in str(exc):
                raise ToolError("The drop target is off screen. Scroll so both elements are visible "
                                "(or make the window bigger), then try again.")
            raise
        finally:
            if action != "hover":
                try:
                    b.cmd("DELETE", "/actions")
                except ToolError:
                    pass
        if action == "double_click":
            b.execute(DBLCLICK_JS, [origin])

    dialogs = b.guarded(perform, bool(args.get("accept_dialogs")), args.get("prompt_text"))
    if action == "double_click":
        note = " (the dblclick event is sent from the page, as Ladybird's WebDriver doesn't generate one)"
    time.sleep(0.3)
    done = {"hover": "Hovering over", "right_click": "Right-clicked", "double_click": "Double-clicked",
            "drag": "Dragged"}[action]
    return _text(f"{done} the element{note}.{dialogs} Now at: {_page_line(b)}")


SELECT_JS = r"""
const sel = arguments[0], wanted = arguments[1], byValue = arguments[2];
if (sel.tagName !== 'SELECT')
  return {error: 'That is not a <select>. For a custom dropdown, click it, run browser_snapshot and click the option.'};
if (sel.disabled) return {error: 'That dropdown is disabled.'};
const opts = [...sel.options];
const norm = s => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
const picks = [], missing = [];
for (const w of wanted) {
  const o = byValue ? opts.find(o => o.value === w)
                    : (opts.find(o => norm(o.text) === norm(w)) || opts.find(o => norm(o.text).includes(norm(w))));
  if (o) picks.push(o); else missing.push(w);
}
if (missing.length)
  return {error: 'No option ' + missing.map(m => JSON.stringify(m)).join(', ') + '. Options: ' +
          opts.map(o => o.text.trim() + (byValue ? ' (' + o.value + ')' : '')).join(' | ')};
if (!sel.multiple && picks.length !== 1) return {error: 'This dropdown takes exactly one option.'};
if (picks.some(o => o.disabled)) return {error: 'That option is disabled.'};
const toggle = sel.multiple ? opts.filter(o => o.selected !== picks.includes(o)) : picks.filter(o => !o.selected);
return {toggle};
"""


def tool_select(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    el = b.element(args)
    wanted = args.get("options")
    if isinstance(wanted, str):
        wanted = [wanted]
    if not wanted:
        raise ToolError("Give options: the option text(s) to choose (or values, with by_value: true).")
    result = b.execute(SELECT_JS, [{ELEMENT_KEY: el}, [str(w) for w in wanted], bool(args.get("by_value"))])
    if result.get("error"):
        raise ToolError(result["error"])

    def choose() -> None:
        for option in result["toggle"]:
            b.cmd("POST", f"/element/{option[ELEMENT_KEY]}/click", timeout=45)

    dialogs = b.guarded(choose, bool(args.get("accept_dialogs")), args.get("prompt_text"))
    chosen = b.execute("return [...arguments[0].selectedOptions].map(o => o.text.trim());", [{ELEMENT_KEY: el}])
    return _text(f"Selected: {', '.join(chosen) or '(nothing)'}.{dialogs}")


FILE_INPUT_JS = r"""
const el = arguments[0];
if (el) return el.tagName === 'INPUT' && el.type === 'file' ? {ok: true, multiple: el.multiple} : {ok: false};
const all = [...document.querySelectorAll('input[type=file]')];
return {count: all.length, first: all[0] || null};
"""


def tool_upload(b: Browser, args: Dict[str, Any]) -> Dict[str, Any]:
    paths = args.get("paths")
    if isinstance(paths, str):
        paths = [paths]
    if not paths:
        raise ToolError("Give paths: the local file(s) to upload.")
    files = []
    for raw in paths:
        path = os.path.abspath(os.path.expanduser(str(raw)))
        if not os.path.isfile(path):
            raise ToolError(f"No such file: {path}")
        files.append(path)
    if args.get("ref") is not None or args.get("selector"):
        el = b.element(args)
        info = b.execute(FILE_INPUT_JS, [{ELEMENT_KEY: el}])
        if not info.get("ok"):
            raise ToolError("That element is not a file input. File inputs are often hidden behind an "
                            "\"Upload\" button; use selector 'input[type=file]' instead.")
    else:
        info = b.execute(FILE_INPUT_JS, [None])
        if info["count"] != 1:
            raise ToolError(f"This page has {info['count']} file inputs; say which with ref or selector.")
        el = info["first"][ELEMENT_KEY]
        info = b.execute(FILE_INPUT_JS, [{ELEMENT_KEY: el}])
    if len(files) > 1 and not info.get("multiple"):
        raise ToolError("This file input takes a single file.")
    b.cmd("POST", f"/element/{el}/value", {"text": "\n".join(files)}, timeout=60)
    names = b.execute("return [...arguments[0].files].map(f => f.name + ' (' + f.size + ' bytes)');",
                      [{ELEMENT_KEY: el}])
    return _text(f"Attached: {', '.join(names)}. Nothing is sent until the form is submitted.")


TARGET_PROPS = {
    "ref": {"type": "integer", "description": "Element number from the latest browser_snapshot."},
    "selector": {"type": "string", "description": "CSS selector, used when no ref is given."},
}
FORCE_DESC = ("Load a site even though it blocked this browser in the last 15 minutes. Only after the "
              "person has passed its check in the window or asked you to try again.")
DIALOG_PROPS = {
    "accept_dialogs": {"type": "boolean", "description": "Answer OK to confirm()/prompt() dialogs this "
                       "action opens. Default false: they are answered Cancel and reported."},
    "prompt_text": {"type": "string", "description": "Text to give a prompt() dialog when accepting."},
}

TOOLS = [
    ("browser_open", tool_open,
     "Open the shared Ladybird browser window (or reuse the one already open) that the person and "
     "you both use, optionally loading a URL. Other browser tools open it too if needed.",
     {"url": {"type": "string"}, "force": {"type": "boolean", "description": FORCE_DESC}}, []),
    ("browser_close", tool_close,
     "Close the shared browser window and stop its WebDriver server. Logins stay in the profile.", {}, []),
    ("browser_status", tool_status,
     "Say whether the shared browser is open and show its current page. Never opens it.", {}, []),
    ("browser_navigate", tool_navigate,
     "Open a URL in the shared Ladybird window, or go back, forward or refresh.",
     {"url": {"type": "string"},
      "action": {"type": "string", "enum": ["back", "forward", "refresh"]},
      "force": {"type": "boolean", "description": FORCE_DESC}}, []),
    ("browser_snapshot", tool_snapshot,
     "List the page's headings and the elements you can act on, each actionable one numbered "
     "[n] for browser_click / browser_type. Cheaper than a screenshot; take a new one after the page changes.",
     {"max_items": {"type": "integer", "description": "Most elements to list (default 200)."},
      "viewport_only": {"type": "boolean", "description": "Only what is on screen now."}}, []),
    ("browser_click", tool_click, "Click an element.", {**TARGET_PROPS, **DIALOG_PROPS}, []),
    ("browser_type", tool_type, "Type into a field. Clears it first unless clear is false.",
     {**TARGET_PROPS, **DIALOG_PROPS, "text": {"type": "string"},
      "clear": {"type": "boolean", "description": "Clear the field first (default true)."},
      "submit": {"type": "boolean", "description": "Press Enter afterwards."}}, ["text"]),
    ("browser_press_key", tool_press_key,
     "Press a key or chord in the focused element, e.g. Enter, Escape, ArrowDown, ctrl+a.",
     {"keys": {"type": "string"}, **DIALOG_PROPS}, ["keys"]),
    ("browser_scroll", tool_scroll, "Scroll the page, or scroll an element into view.",
     {**TARGET_PROPS, "direction": {"type": "string", "enum": ["up", "down", "top", "bottom"]}}, []),
    ("browser_read_text", tool_read_text, "Read the visible text of the page or of one element.",
     {**TARGET_PROPS, "max_chars": {"type": "integer", "description": "Default 20000."}}, []),
    ("browser_screenshot", tool_screenshot, "Screenshot of the page area (or of one element). Brings "
     "the tab you are working in to the front first, if the person was looking at another one.",
     TARGET_PROPS, []),
    ("browser_wait_for", tool_wait_for,
     "Wait until text appears on the page and/or a CSS selector matches.",
     {"text": {"type": "string"}, "selector": {"type": "string"},
      "timeout_ms": {"type": "integer", "description": "Default 10000."}}, []),
    ("browser_frame", tool_frame,
     "Work inside an <iframe> (embedded logins, payment fields, widgets): enter one (by ref from "
     "browser_snapshot, where frames are listed as 'frame', by selector, or by index), exit to the "
     "parent, or go back to the top. Other tools then act inside that frame.",
     {**TARGET_PROPS, "action": {"type": "string", "enum": ["enter", "exit", "top"]},
      "index": {"type": "integer", "description": "Frame number on the page, from 0, instead of ref."}}, []),
    ("browser_mouse", tool_mouse,
     "Hover (menus, tooltips), double-click, right-click, or drag an element onto another.",
     {**TARGET_PROPS, **DIALOG_PROPS,
      "action": {"type": "string", "enum": ["hover", "double_click", "right_click", "drag"]},
      "to_ref": {"type": "integer", "description": "For drag: ref of the drop target."},
      "to_selector": {"type": "string", "description": "For drag: CSS selector of the drop target."}},
     ["action"]),
    ("browser_select", tool_select,
     "Choose option(s) in a <select> dropdown by their text (or value). For a multiple select, "
     "the options given become the whole selection.",
     {**TARGET_PROPS, **DIALOG_PROPS,
      "options": {"type": "array", "items": {"type": "string"}},
      "by_value": {"type": "boolean", "description": "Match option values instead of their text."}},
     ["options"]),
    ("browser_upload", tool_upload,
     "Attach local file(s) to a file input. Only upload files the person named for this; a site "
     "receives them when the form is submitted. Without ref/selector, uses the page's only file input.",
     {**TARGET_PROPS, "paths": {"type": "array", "items": {"type": "string"},
                                "description": "Absolute paths (or ~/...)."}}, ["paths"]),
    ("browser_tabs", tool_tabs, "List, open, switch or close tabs of the shared window.",
     {"action": {"type": "string", "enum": ["list", "new", "switch", "close"]},
      "handle": {"type": "string", "description": "Tab handle for switch."},
      "url": {"type": "string", "description": "URL for a new tab."}}, []),
    ("browser_dialog", tool_dialog, "Read, accept or dismiss an alert/confirm/prompt dialog that is "
     "open in the window (one opened later by the page, not by a click or key press).",
     {"action": {"type": "string", "enum": ["read", "accept", "dismiss"]},
      "prompt_text": {"type": "string", "description": "Text to enter in a prompt() before accepting."}}, []),
    ("browser_execute", tool_execute,
     "Run JavaScript in the page and return its result (use `return`). Elements passed back as refs "
     "are not supported; prefer the other tools.",
     {"script": {"type": "string"}, "args": {"type": "array"}}, ["script"]),
]
HANDLERS = {name: handler for name, handler, *_ in TOOLS}


def tool_list() -> List[Dict[str, Any]]:
    return [{"name": name, "description": desc,
             "inputSchema": {"type": "object", "properties": props, "required": req}}
            for name, _, desc, props, req in TOOLS]


# --- MCP stdio -------------------------------------------------------------------

def read_message() -> Optional[Dict[str, Any]]:
    """Reads newline-delimited JSON (MCP stdio) or LSP-style Content-Length frames."""
    global FRAMING
    line = sys.stdin.buffer.readline()
    while line in (b"\r\n", b"\n"):
        line = sys.stdin.buffer.readline()
    if not line:
        return None
    if line.lstrip().startswith(b"{"):
        FRAMING = "json"
        return json.loads(line.decode("utf-8"))
    FRAMING = "lsp"
    headers = {}
    while line not in (b"\r\n", b"\n", b""):
        key, _, value = line.decode("ascii", "ignore").partition(":")
        headers[key.strip().lower()] = value.strip()
        line = sys.stdin.buffer.readline()
    length = int(headers.get("content-length", "0"))
    if not 0 < length <= MAX_MESSAGE_BYTES:
        raise ValueError("bad Content-Length")
    return json.loads(sys.stdin.buffer.read(length).decode("utf-8"))


def send_message(payload: Dict[str, Any]) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if FRAMING == "lsp":
        sys.stdout.buffer.write(f"Content-Length: {len(data)}\r\n\r\n".encode("ascii") + data)
    else:
        sys.stdout.buffer.write(data + b"\n")
    sys.stdout.buffer.flush()


def handle(b: Browser, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method, msg_id = msg.get("method"), msg.get("id")
    if method == "initialize":
        requested = (msg.get("params") or {}).get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        return {"protocolVersion": version, "capabilities": {"tools": {}},
                "serverInfo": {"name": "ladybird", "version": "0.1.0"},
                "instructions": "Drives one Ladybird window that the person sees and uses with you. "
                                "browser_open starts or reuses it; it stays open for the person and other "
                                "agents until browser_close. Use browser_snapshot to get numbered elements, "
                                "then click/type by ref; screenshots only when layout matters. Content inside an "
                                "iframe needs browser_frame first. Upload only files the person named. If a page "
                                "needs a login or captcha, ask the person to do it in the window; never try "
                                "to solve captchas or get around bot checks yourself. When a tool warns that "
                                "a site blocked the browser, don't retry it: ask the person, or for "
                                "read-only tasks use a plain web fetch or another source. Ask before "
                                "submitting anything that sends, buys, deletes or posts."}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": tool_list()}
    if method == "tools/call":
        params = msg.get("params") or {}
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in HANDLERS:
            raise LookupError(f"unknown tool {name}")
        try:
            return HANDLERS[name](b, args)
        except ToolError as exc:
            return {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}
        except (KeyError, TypeError, ValueError) as exc:
            return {"content": [{"type": "text", "text": f"Error: unexpected reply or bad argument: {exc!r}"}],
                    "isError": True}
    if msg_id is None:
        return None  # notification
    raise LookupError(f"method not found: {method}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", default=os.getenv("LADYBIRD_WEBDRIVER_URL"),
                        help="Attach to a ladybird-driver you started (e.g. http://127.0.0.1:5080) "
                             "instead of starting the shared browser on demand")
    parser.add_argument("--profile", default="ai", help="Browser profile for the shared window (default ai)")
    parser.add_argument("--driver-command", help="Path to ladybird-driver (default: found on PATH)")
    parser.add_argument("--headless", action="store_true", help="Start the browser without a window (tests)")
    parser.add_argument("--state-dir", help="Where the shared-session state lives "
                                            "(default $XDG_RUNTIME_DIR/ladybird-mcp)")
    parser.add_argument("--allow-domain", action="append", default=[],
                        help="Only let browser_navigate open these domains (and subdomains). Repeatable.")
    parser.add_argument("--timeout", type=float, default=30, help="Seconds per WebDriver request")
    opts = parser.parse_args()

    if opts.driver:
        host = urllib.parse.urlparse(opts.driver).hostname or ""
        try:
            loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            parser.error(f"--driver must be a loopback address, not {host!r}: the driver has no authentication")

    browser = Browser(opts)
    while True:
        try:
            msg = read_message()
        except (ValueError, json.JSONDecodeError) as exc:
            send_message({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
            continue
        if msg is None:
            return
        msg_id = msg.get("id")
        try:
            result = handle(browser, msg)
        except LookupError as exc:
            if msg_id is not None:
                send_message({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": str(exc)}})
            continue
        except Exception as exc:  # keep serving after an unexpected failure
            _log(f"internal error: {exc!r}")
            if msg_id is not None:
                send_message({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": repr(exc)}})
            continue
        if result is not None and msg_id is not None:
            send_message({"jsonrpc": "2.0", "id": msg_id, "result": result})


if __name__ == "__main__":
    main()
