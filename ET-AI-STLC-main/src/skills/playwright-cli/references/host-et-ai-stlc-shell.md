# ET-AI-STLC: `shell` Tool for Playwright

Use **`shell`** for Playwright setup and execution. Treat this doc as authoritative over generic bash examples elsewhere in this skill.

## Allowed commands

Use repository-native **`npm run <script>`**, **`npm install`** / **`npm ci`**, **`node`**, **`npx playwright …`**, and **`playwright …`** for setup and focused execution. The executor shell also permits its configured build/test tools; use the project scripts rather than recreating their behavior one command at a time.

Do not assume a browser session persists across shell calls. Use one Playwright Test spec or one Node process to keep the browser alive for the whole flow. Use multi-call `playwright-cli` only when a persistent session has been verified.

Pair with **`@playwright/test`** when authoring regression: **`npx playwright test`**, **`npx playwright show-trace`**, **`npx playwright install`**, **`npx playwright codegen`**, **`npx playwright show-report`**.

## Forbidden in a single `shell` command string

- **Pipes** (`|`).
- **Redirection** (`>`, `<` — use CLI flags such as **`--filename=`** / **`snapshot --filename=`** instead; **`read_file`** / **`list_directory`** to consume outputs).
- **Command substitution** (`` `$()` ``) and **shell backticks**.
- **`..` in filesystem paths** in argv (stay under agent workspace roots).
- **Multiline** shell scripts.

Prefer one project script or Playwright command per tool call. If chaining is needed, each segment must satisfy the configured shell policy.

For a long-running spec or Node script, start one managed process with **`shell_start`** and poll it with **`shell_status`**. Avoid shell background operators (**`&`**) and heredocs in command strings.

Pass supported environment values through the shell tool's environment argument; do not use `export` prefixes in command strings.

## Workspace paths

Shell **cwd** and path checks anchor on the **agent workspace root**.
Pass `cwd` as `.` or a relative repository path such as `repos/<checkout>`; an absolute `/workspace/...` cwd is rejected by the shell tool.

- Screenshots / PDFs / traces / **`state-save`** / **`--filename`** targets belong under the work-item root's **`artifacts/...`**, outside linked **`repos/...`** checkouts. When invoking a test with repository cwd, configure its output to the workspace artifact directory; a relative `artifacts/...` path from that cwd would dirty the repository.
- **`view_image`**, **`read_file`**, and **`artifact_upload`** use the **same** relative-path convention where applicable.
- Absolute paths passed to Playwright must still **resolve inside** that workspace once normalized.

Translate upstream examples that mix **`|`**, **`>`**, **`test -f`** / **`||`**: use filesystem tools for file discovery and run the repository's existing scripts or a focused Playwright command.
