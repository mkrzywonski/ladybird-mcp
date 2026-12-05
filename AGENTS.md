# Repository Guidelines

## Project Structure
- `mcp_server.py`: single-file MCP server (stdio, newline JSON or Content-Length
  frames). The `Browser` class starts or attaches to `ladybird-driver` and talks
  WebDriver over HTTP; `tool_*` functions implement the tools; `TOOLS` lists their
  schemas.
- `README.md`: setup, tools, and the dialog and security notes.

## Coding Style
- Python standard library only; `snake_case`; small explicit functions.
- Tool errors raise `ToolError` with a short, actionable message; they reach the agent
  as `isError` results, never as protocol errors.

## Testing
No automated suite. Test against a headless browser with a throwaway profile and state
directory (see README "Testing"), never against the person's shared `ai` window. Kill
any leftover driver by its process group, and delete the test profile afterwards.

## Gotchas
- appimage-run starts the driver under `bwrap --die-with-parent`; the server launches
  it through `/bin/sh -c '"$@" & wait $!'` so the driver outlives the MCP server.
- A WebDriver click or key press that opens a native dialog hangs Ladybird's driver;
  keep input commands wrapped in `Browser.guarded`.
- In a real window, a WebDriver screenshot of a tab that is in the background never
  answers, and the session then hangs. `browser_screenshot` calls
  `Browser.bring_to_front` first, and `browser_click` follows tabs it opens. Test this
  with a headed browser: headless mode has no background tabs and doesn't show it.
- Block detection (`BLOCK_CHECK_JS`) matches phrases only on short pages, so articles
  about captchas aren't taken for block pages. Test it with local fixture pages, not
  by loading real sites that block bots: repeated hits extend their blocks.
- Switching tabs (including `bring_to_front`) puts WebDriver back on the top-level
  page; `bring_to_front` re-enters `Browser.frames` afterwards. Reset frames with
  `Browser.at_top()` whenever WebDriver itself does (navigation, tab switches).
- Ladybird 2026.49.1's driver: no `dblclick` from pointer actions (and no clicks at all
  without a pause between them), no Is Element Displayed, no Print Page.
