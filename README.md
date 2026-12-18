# Courses FIT ČVUT (courses.fit.cvut.cz) MCP

An independent MCP server for the FIT CTU course catalogue and teaching materials. Use it with Codex, Claude Code, OpenCode or Antigravity CLI (`agy`) to search and browse course sites. Each client runs the server locally over stdio.

## Install

From this checkout, with Python 3.11 or later on Linux or macOS, run

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
```

Normal operation — catalogue search, semester discovery, course reading, PDF/text inspection, and FIT sign-in via `fit-courses-mcp login` — runs over pure HTTP without a browser.

Optional browser support (Playwright + Chromium) is only needed for browser-based sign-in (`fit-courses-mcp login --browser` or if FIT requires an interactive MFA step) or for a local confirmation dialog in MCP clients that do not support form elicitation:

```sh
.venv/bin/python -m pip install '.[browser]'
.venv/bin/playwright install chromium
```

An existing `google-chrome` or `chromium` on PATH also works when the `browser` extra is installed. On a minimal Linux system, Playwright can install Chromium's system dependencies with `playwright install --with-deps chromium`.

## Connect a client

To try public materials without signing in, run the corresponding command from this repository. The shell expands the executable path during registration, so the MCP works when launched from another directory.

```sh
codex mcp add fit-courses -- "$PWD/.venv/bin/fit-courses-mcp"
claude mcp add --transport stdio fit-courses -- "$PWD/.venv/bin/fit-courses-mcp"
opencode mcp add fit-courses -- "$PWD/.venv/bin/fit-courses-mcp"
agy mcp add fit-courses -- "$PWD/.venv/bin/fit-courses-mcp"
```

Claude Code and OpenCode register in the current project by default. Use `claude mcp add --scope user` or `opencode mcp add fit-courses --global` with the same server command to register across projects. Open a fresh client session after registration. In OpenCode v2, use `/mcps` to check the connection if the tools are still loading.

The `agy mcp add` command registers the server for your user account. Run `agy mcp list` to verify registration and use `/mcp` inside `agy` to check the live connection. For workspace-only setup, use `.agents/mcp_config.json` with an entry under `mcpServers.fit-courses`. Set `command` to the absolute executable path and use `args` for any server arguments. [Antigravity MCP documentation](https://antigravity.google/docs/mcp#antigravity-cli)

Codex 0.169.0, Claude Code 2.1.295, OpenCode 2.3.0 and Antigravity CLI 1.5.9 each retrieved the live catalogue entry for `BI-ML1.21` in smoke tests. The OpenCode check used direct tools, enabled with `"codemode": false` in the `mcp.servers.fit-courses` entry.

## Access protected materials

Your MCP client receives page text, search snippets, and PDF extracts. Depending on your client and model settings, retrieved content may be sent to a hosted AI provider and retained in conversation history. Before reading protected materials, check whether the course rules and your provider's data settings allow that use. [CTU guidelines for AI in study and teaching](https://www.cvut.cz/sites/default/files/content/d1dc93cd-5894-4521-b799-c7e715d3c59e/en/20240220-methodical-guideline-no-52023-rev2.pdf)

Sign in once from your terminal (recommended):

```sh
.venv/bin/fit-courses-mcp login
```

This prompts for your FIT username and password in the terminal, exchanges them through the official FIT sign-in flow for Courses-scoped OAuth tokens (`oauth_access_token` and `oauth_refresh_token`), and discards your password immediately. Only the Courses tokens are saved — in your OS keyring by default, or in a private `0600` file (`~/.config/fit-courses-mcp/tokens.json`, or `$XDG_CONFIG_HOME/fit-courses-mcp/tokens.json`) on headless systems without a keyring.

- No `--env-file` is needed when registering the server with your MCP client.
- When the short-lived access token expires, the server silently refreshes and rotates it over pure HTTP using the stored refresh token.
- If the saved session expires or you sign in after starting your MCP client, run `fit-courses-mcp login` in a terminal and retry — no client restart is required.
- Use `.venv/bin/fit-courses-mcp login --browser` to sign in through a browser window (needed for interactive MFA or if you prefer entering your password only on FIT's page; requires `.[browser]`), `--file` to store tokens in the private `0600` file instead of the OS keyring, `.venv/bin/fit-courses-mcp status` to check your saved session, and `.venv/bin/fit-courses-mcp logout` to clear stored tokens.

Running servers check the saved session before using protected or cached materials. After login or logout, rediscover any links from the previous session. If the account changes during a request, retry after `IDENTITY_CHANGED`. An interrupted renewal can be retried without entering a password. For a rate limit, wait for the reported delay first.

The server uses private lock files and a `tokens.state` file in the same configuration directory to coordinate local clients. The state file records which storage backend is active and a random revision. These files contain no passwords or tokens and can remain after logout. Use the same configuration directory for all clients. If logout reports that a backend could not be cleared, unlock it or restore access and run logout again. Logout clears local sessions. Explicit environment overrides remain active until you remove them and restart those clients.

### Secondary options (not recommended)

For backward compatibility, isolated overrides, or automated tests, the server still accepts `--env-file /absolute/path/to/.env` or `COURSES_*` environment variables (which override a saved session for that process without modifying it). These modes are **not recommended** for regular use:

| Mode | Configuration | Why it is not recommended |
|---|---|---|
| Cookie | Copy `oauth_access_token` from browser DevTools on `https://courses.fit.cvut.cz` into `COURSES_OAUTH_ACCESS_TOKEN`. | Requires manual DevTools copy-paste and expires frequently without persistent refresh tokens. |
| Password | Set `COURSES_USERNAME` and `COURSES_PASSWORD` in a private `chmod 600` `.env` file. | Stores your full CTU SSO password in plaintext on disk. |

When using a secondary mode, renewed tokens live only in process memory and require per-session renewal confirmation (via MCP form elicitation or optional `.[browser]` confirmation dialog). Use the CLI login, local configuration file, or sign-in browser for all secret values — never paste secrets into chat.

## Use the tools

Try **“Find BI-ML1.21 and show me its lecture pages”** or **“Find BI-3DT.1 in B232 and open its archived homepage.”**

| Tool | How to use it |
|---|---|
| `list_snapshots` | See published semester choices. `complete: false` means discovery was interrupted or unavailable. The list may still contain verified choices. |
| `find_courses` | Search courses (and the built-in `SZZ`/`SFE` state-exam portals) by code or Czech/English name. Use `active`, `language`, `snapshot` and `next_cursor` to filter and paginate. |
| `list_pages` | Supply an exact course or `SZZ`/`SFE` code and optional title query. Results include breadcrumbs. `complete: false` indicates a bounded or interrupted crawl. |
| `list_attachments` | Supply an exact course or `SZZ`/`SFE` code to list files linked from its pages (PDFs, archives, code), each with the first page found linking to it. Filter with `query` (title or filename) and `extension` (e.g. `pdf`). It reuses the `list_pages` crawl, so `complete: false` means some pages were not read. Pass a returned `url` to `get_attachment`. |
| `search_course_content` | Search for a word or phrase inside one course's or `SZZ`/`SFE`'s HTML pages. Results include matching snippets and source URLs. Follow `next_cursor` for more matches. |
| `search_attachments` | Search for a word or phrase inside the PDFs and text/code files that `list_attachments` finds. Each result is one file with its matching PDF pages and snippets. A call indexes up to 40 new files in about 40 seconds and caches text for up to 15 minutes within a 64 MiB estimated budget. Wait `retry_after_seconds` when rate limited. Narrow by extension if `cache_limited`. Otherwise repeat at cursor zero while `files_pending` decreases, then follow `next_cursor`. Truncated files make coverage incomplete. Open protected pages directly to sign in before searching. `files_failed` counts files that could not be read (too large, protected, or beyond the PDF worker limits). Narrow with `extension`. |
| `read_page` | Start with the course code, then follow a returned page URL in the same session and snapshot. Supply a heading or text offset for long pages. |
| `get_attachment` | Supply the course code and a discovered attachment URL. Extracts bounded text for PDFs (up to 30 pages / 16k chars per call, with `image_count`) and text/code/JSON files, or returns metadata for binary files. Continue with `next_page` and `next_offset`. |
| `get_attachment_image` | Render a single page of a discovered PDF attachment as a JPEG image for visual inspection of diagrams, scans, or formulas (requires `pdftoppm` from `poppler-utils`). |
| `download_attachment` | Save a discovered attachment (PDF, archive, code…) as a file in an absolute `directory`. The client asks you once per session to approve each folder (its subfolders included). Replacing a file requires `overwrite=true` and a separate confirmation every time. |
| `auth_status` | Inspect configured mode, last authentication outcome and renewal permission. `untested` is normal until a protected read. |

### Save files

`download_attachment` is the only tool that saves teaching materials to disk. Automatic sign-in renewal can update local session storage. Clients with MCP form elicitation (such as Claude Code) ask before the first save into a folder, and the approval lasts until the server restarts; a decline also lasts for the session. For clients without prompts, or to skip the question, append `--download-dir /absolute/folder` after the executable when registering the server: that folder is pre-approved and becomes the default when no `directory` is given. Choose a dedicated download folder. Approval applies to the resolved path and its subfolders. Files are created with private permissions. Publishing new files requires filesystem hard-link support. Clients without form prompts must choose a new filename if the destination exists. Downloads stream up to 200 MiB into a private temporary file in the approved folder. The completed file is published atomically. PDF extraction, rendering and indexing accept up to 20 MiB per file. Text and code extraction and indexing accept up to 1 MiB. Larger text files return metadata when their size is known, or a size error if the limit is reached while reading. They count as failed files in attachment searches.

External sites are returned as links. PDF text extraction uses a bounded worker and reports both `has_text` and `image_count`; use `get_attachment_image` when a slide or page relies on diagrams or scans. Course content search scans up to 100 HTML pages with a 20-second crawl budget after loading the homepage and reuses cached page text for up to two minutes within an estimated 32 MiB crawl cache. Links from the 128 most recently recorded course roots are retained for discovery. If a link expires, rediscover it on the course site. If `complete` is false, the result covers only the pages the crawl could read. To sign in for a protected subpage, open it directly with `read_page` and retry the search.

## Development

```sh
.venv/bin/python -m pip install -e '.[test]'
.venv/bin/python -m pytest -q
```

The offline tests use synthetic credentials and materials. Install `pdftoppm` (on Debian or Ubuntu, `sudo apt-get install poppler-utils`) for the rendering tests. CI builds the wheel and runs the offline suite on Python 3.11 and 3.14.

To rerun the packaged stdio smoke test against FIT, run `FIT_COURSES_LIVE=1 .venv/bin/python -m pytest -q tests/test_live.py`. Add `FIT_COURSES_LIVE_ENV_FILE="$PWD/.env"` to test a protected read using the credentials or cookie configured there. This check uses BI-ML1.21, SZZ, the B232 archive and, when enabled, BIE-BEK.21.

## License

The project code is available under the [MIT License](LICENSE). Course materials remain subject to their respective rights and terms.
