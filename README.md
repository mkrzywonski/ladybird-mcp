# ladybird-mcp

Local MCP server that opens a [Ladybird](https://ladybird.org) browser window you and
your AI agents use together. The agent drives it through Ladybird's WebDriver server
(`ladybird-driver`); you see the same window and can click, type, log in or solve a
captcha in it at any time.

- **Nothing to start by hand.** The first browser tool an agent calls starts
  `ladybird-driver` on a free loopback port with a lasting profile (`ai`) and opens
  the window.
- **One window for everyone.** The port, process group and WebDriver session live in
  `$XDG_RUNTIME_DIR/ladybird-mcp/shared-<profile>.json`, so Claude, Codex and any other
  agent running this server all drive the same window.
- **It stays open** when the agent that opened it exits, until `browser_close`.
- **Logins persist** in the `ai` profile, separate from your everyday Ladybird profile.

Python 3 standard library only.

## Requirements

- Python 3.
- Ladybird's WebDriver server, `ladybird-driver`, on `PATH` (or give its path with
  `--driver-command`). The official Ladybird builds include it; the AppImage keeps it
  inside the image. On NixOS, `update-ladybird.sh` from
  [ladybird-nixos](https://github.com/mkrzywonski/ladybird-nixos) installs the AppImage
  and a `~/.local/bin/ladybird-driver` wrapper that runs it via `appimage-run`.

## Setup

Claude Code:

```sh
claude mcp add --scope user ladybird -- python3 /path/to/ladybird-mcp/mcp_server.py
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.ladybird]
command = "python3"
args = ["/path/to/ladybird-mcp/mcp_server.py"]
```

Then ask the agent to open the shared browser.

### Options

| Option | Default | Purpose |
| --- | --- | --- |
| `--profile NAME` | `ai` | Browser profile of the shared window |
| `--driver URL` | — | Attach to a `ladybird-driver` you started yourself instead (loopback only) |
| `--allow-domain D` | — | Only let `browser_navigate` open these domains; repeatable |
| `--driver-command PATH` | `ladybird-driver` on `PATH` | The driver to start |
| `--headless` | off | Start without a window (testing) |
| `--state-dir DIR` | `$XDG_RUNTIME_DIR/ladybird-mcp` | Shared-session state (testing) |
| `--timeout S` | 30 | Seconds per WebDriver request |

The driver's output goes to `~/.local/state/ladybird/driver.log`.

## Tools

| Tool | What it does |
| --- | --- |
| `browser_open` { url? } | Open the shared window, or reuse it; optionally load a URL |
| `browser_close` | Close the window and stop the driver |
| `browser_status` | Is it open, and what page is it on (never opens it) |
| `browser_navigate` { url \| action: back/forward/refresh, force? } | Go somewhere |
| `browser_snapshot` { max_items?, viewport_only? } | Headings and actionable elements as text, numbered `[n]` |
| `browser_click` { ref \| selector, accept_dialogs?, prompt_text? } | Click |
| `browser_type` { ref \| selector, text, clear?, submit?, … } | Type into a field |
| `browser_press_key` { keys, … } | e.g. `Enter`, `Escape`, `ArrowDown`, `ctrl+a` |
| `browser_scroll` { direction \| ref \| selector } | Scroll the page or an element into view |
| `browser_read_text` { ref? \| selector?, max_chars? } | Visible text |
| `browser_screenshot` { ref? \| selector? } | PNG of the page area or one element |
| `browser_wait_for` { text?, selector?, timeout_ms? } | Wait for content to appear |
| `browser_frame` { action: enter/exit/top, ref \| selector \| index } | Work inside an `<iframe>` |
| `browser_mouse` { action: hover/double_click/right_click/drag, ref \| selector, to_ref \| to_selector, … } | Mouse beyond a plain click |
| `browser_select` { ref \| selector, options, by_value? } | Choose `<select>` option(s) by text or value |
| `browser_upload` { ref? \| selector?, paths } | Attach local files to a file input |
| `browser_tabs` { action: list/new/switch/close, … } | Tabs |
| `browser_dialog` { action: read/accept/dismiss, prompt_text? } | Answer a dialog the page opened |
| `browser_execute` { script, args? } | Run JavaScript in the page |

A snapshot line looks like `[7] button "Go"` or `[3] textbox "Search" value="hi"`; pass
`ref: 7` to click it. Refs reset with each snapshot and after navigation. Dropdowns list
their options, and iframes show up as `frame` entries.

**Frames.** Content inside an `<iframe>` (embedded logins, payment fields, many widgets)
is invisible to the other tools until `browser_frame` enters it; they then act inside
it, and replies say which frame you're in. Navigation and tab switches return to the
top-level page. The frame is WebDriver session state, so it is shared: when one agent
is inside a frame, so is any other agent using the window.

**Double-click.** Ladybird's WebDriver delivers the two clicks but no `dblclick` event,
so `browser_mouse` sends that event from the page.

**Uploads** go to the site only when the form is submitted. The server's instructions tell
agents to upload only files the person named.

## Dialogs

Ladybird 2026.49.1's WebDriver hangs for good when a page opens `alert()`, `confirm()`
or `prompt()` while a WebDriver click or key press is being dispatched; every later
command then times out ([#17107](https://github.com/LadybirdBrowser/ladybird/issues/17107)).
To avoid that, `browser_click`, `browser_type` and
`browser_press_key` replace those three functions for the length of the command: the
page gets an answer at once (Cancel by default, OK with `accept_dialogs: true`) and the
tool reports what was asked. Dialogs a page opens later, e.g. after a network request,
are real dialogs; read and answer them with `browser_dialog`.

A page that kept its own reference to `window.confirm` from before the command bypasses
this and can still hang the driver. If a tool says the browser did not answer in time,
answer the dialog in the window yourself, or `browser_close` and `browser_open`.

## Sites that block automated browsers

Many sites put up bot walls ("Access is temporarily restricted", Cloudflare's "Just a
moment...", captchas). The server doesn't try to hide that the browser is automated;
it helps agents back off and hand over to the person instead:

- **Detection.** After a page load, or a click that changes the page or opens a tab,
  the server looks for block pages, browser checks and challenges, and adds a warning
  to the tool's reply. A "Just a moment..." check gets up to 10 seconds to pass by itself
  first. A captcha embedded in an ordinary page (e.g. a contact form) gets a note, not
  a warning.
- **Backing off.** A site that blocked the browser is remembered for 15 minutes, in the
  shared state, so the block covers every agent. Loading or refreshing it is refused
  unless the call passes `force: true`, which is meant for after the person has passed
  the check in the window. A clean load of the site clears the record.
- **Pacing.** Page loads started by agents are at least 2 seconds apart.
- **Fallbacks.** The server's instructions tell agents never to solve captchas or work
  around bot checks themselves, and for read-only tasks to use a plain web fetch or
  another source when a site blocks the browser.

Some sites block Ladybird itself, with or without WebDriver: those are engine
fingerprint issues, tracked upstream in
[#12720](https://github.com/LadybirdBrowser/ladybird/issues/12720).

## Security

- While the window is open, any program on this machine can control it through the
  driver's loopback port, with no authentication, and so use any login in the `ai`
  profile. `browser_close` when you are done.
- `--driver` refuses non-loopback addresses.
- Pages see `navigator.webdriver = true`; some sites treat that as a bot.

## Testing

No automated suite. Run the server against a headless browser with its own profile and
state directory, so your shared window is not touched:

```sh
python3 mcp_server.py --headless --profile mcptest --state-dir /tmp/lb-mcp-test
```

and drive it with JSON-RPC lines on stdin (`initialize`, `tools/list`, `tools/call`).
Remove `~/.{local/share,config,cache}/Ladybird/Profiles/mcptest` afterwards.
