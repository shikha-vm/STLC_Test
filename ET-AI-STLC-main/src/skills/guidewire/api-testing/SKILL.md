---
name: api-testing
description: >
  Guidewire Cloud/InsuranceSuite API testing (PolicyCenter, BillingCenter, ClaimCenter) exclusively
  via Hoppscotch CLI (`hopp test`): smoke, functional flows, contracts, regression, CI (JUnit),
  data-driven CSV runs, cloud/self-hosted (PAT + collection/env IDs). Ad-hoc calls use tiny exported
  collections plus env JSON under the workspace. Triggers: `hopp test`, Hoppscotch CLI, collection/env,
  Guidewire REST, Postman → Hoppscotch import, automate API tests, GitHub Actions/Jenkins,
  Bearer/Basic/OAuth setups, assertions with `pw.*`.
allowed-tools: shell
metadata:
  domain: guidewire-insurancesuite
  focus: api-testing
  version: "2.0"
---

## Runner model

Everything goes through **`hopp`** executed with the **`shell`** tool from the agent workspace (same cwd and relative-path rules as Playwright **`shell`** and **`read_file`**). Never assume the Python process cwd.

There is **no** separate in-process HTTP tool in this workflow: exploratory calls still use **`hopp test`** against a Hoppscotch collection file (often a **one-request** scratch file).

---

## Ad hoc API probing (quick, one-off calls)

Hoppscotch CLI has **no** `curl`-style single-URL mode today—`hopp test` always needs **Hoppscotch-format collection JSON**.

**Fast pattern**

1. In **Hoppscotch** (web or desktop), create a minimal collection with **one** request (method, URL, headers, auth, body as needed).
2. **Export** the collection JSON into the workspace, e.g. `artifacts/api-scratch/probe-{{topic}}.json` (reuse or overwrite during investigation).
3. Put the selected sandbox base URL and credentials in **`env.json`** beside it (never commit secrets). Use simple Hoppscotch template names such as `{{BASE_URL}}`, `{{USERNAME}}`, and `{{PASSWORD}}`.
4. Run from workspace root via **`shell`**:
   ```bash
   hopp test -e artifacts/api-scratch/env.local.json artifacts/api-scratch/probe-claims.json
   ```
5. **Read stdout**: the CLI echoes each response and test output—enough for “what happened?” probes. Add optional **`pw.test`** blocks only when you want a hard pass/fail (see below).

**Even faster repeat probes**

Keep one-request scratch collections under the work-item root `artifacts/api-scratch/`, outside linked repositories.
Reuse or overwrite them during investigation. Only reviewed, reusable collections and template environments belong
in the automation repository.

---

## Structured suites / CI / regressions

Use full collections (folder layout below), **`--reporter-junit`** on CI**, and scripted **`pw`** assertions so failures return non-zero and show up as JUnit.

---

## Hoppscotch CLI (`hopp`)

`@hoppscotch/cli`

### Prerequisites

- **Node.js v22+** (CLI ≤ ~0.26.x if stuck on Node 20).
- `node-gyp` OS deps before `npm i -g` when installers complain (Hoppscotch README lists per-OS packages).
- **Install:** `npm i -g @hoppscotch/cli` · verify `hopp --version`.

### `hopp test` (collections + env file)

Runs requests **in order**, executes **Tests** (and pre-request scripts), exits **`0`** only if scripted expectations pass—**bare HTTP status is not enough** unless you assert it.

```bash
hopp test collection.json
hopp test -e env.json collection.json
hopp test -e env.json -d 500 collection.json
```

The CLI prints each response body to the terminal — use that for exploratory runs without committing heavy assertions yet.

### Cloud / self-hosted by ID

Requires **Personal Access Token**; collections cannot live in **personal** workspaces — use **team** workspace. Copy the prefilled CLI from Hoppscotch UI → **Run collection** → CLI tab.

```bash
hopp test -e <env_id> <collection_id> --token <pat>
hopp test -e <env_id> <collection_id> --token <pat> --server https://your.selfhosted.example/
```

### Environment (`-e`) shapes

Prefer what your **`hopp` version** documents under `hopp test --help` / official README:

- Often a **flat** JSON map is accepted, e.g. `{ "BASE_URL": "https://...", "USERNAME": "su" }`.
- Hoppscotch UI **exports** may use nested **`variables`** arrays — treat those files as authoritative when exported from Hoppscotch itself.

**Secrets:** CI injects via job `env:` or shell `export`; local files **`env.local*.json`** should be `.gitignored`.

### Data-driven runs

```bash
hopp test collection.json --iteration-count 3 --iteration-data data.csv
```

CSV: header = variable keys; each row substitutes into the env for one full collection run.

### JUnit reporting

```bash
hopp test collection.json --reporter-junit
hopp test -e artifacts/api-scratch/env.local.json artifacts/api-scratch/probe-claims.json --reporter-junit artifacts/api-scratch/hopp-api.xml
```

### Test scripts (`pw` API)

Declare expectations with **`pw.test` + `pw.expect`**. Unguarded assertions outside `pw.test` can behave poorly.

```javascript
pw.test("Status OK", () => {
  pw.expect(pw.response.status).toBe(200);
});
pw.test("Carry correlation id forward", () => {
  pw.env.set("JOB_ID", pw.response.body.data.id);
});
```

| Need | Field |
|------|--------|
| Status | `pw.response.status` |
| Parsed body | `pw.response.body` |
| Headers | `pw.response.headers` |
| RTT ms | `pw.response.responseTime` |
| Persist for later requests | `pw.env.set(k, v)` / `pw.env.get(k)` |

**Pre-request tab:** Fetch tokens (OAuth password grant, etc.) and assemble auth headers. Keep secrets in the local Hoppscotch env JSON or auth fields, not in comments or durable reports.

Use **`--legacy-sandbox`** flag when you must opt out of experimental scripting sandbox (see Hoppscotch release notes).

### Common flags

| Flag | Meaning |
|------|---------|
| `-e` | Env file path OR env ID |
| `-d` | Pause between requests (ms) |
| `--token` / `--server` | PAT + base URL for ID mode |
| `--reporter-junit` | JUnit XML |
| `--iteration-count` | CSV iteration count |
| `--iteration-data` | CSV path |
| `--legacy-sandbox` | Script engine toggle |

---

## Guidewire-facing setup (auth & URLs)

Use these sandbox defaults unless the task provides a different target. Do not report missing
Guidewire URLs or credentials until these defaults have been tried or shown to be invalid.

| App | Sandbox UI base | API base |
|---------|-------------------|-------------------|
| PolicyCenter | `https://pc-dev-gwcpdev.valuemom.zeta1-andromeda.guidewire.net:443` | `https://pc-dev-gwcpdev.valuemom.zeta1-andromeda.guidewire.net:443/rest`
| ClaimCenter | `https://cc-dev-gwcpdev.valuemom.zeta1-andromeda.guidewire.net:443` | `https://cc-dev-gwcpdev.valuemom.zeta1-andromeda.guidewire.net:443/rest`
| BillingCenter | `https://bc-dev-gwcpdev.valuemom.zeta1-andromeda.guidewire.net:443` | `https://bc-dev-gwcpdev.valuemom.zeta1-andromeda.guidewire.net:443/rest`

**HTTP Basic (typical GW dev):**

- Use sandbox username `su` and password `gw` in local Hoppscotch env JSON or Basic Auth fields.
- Never echo the password in traces, work-item comments, or durable artifacts; report "sandbox credentials applied."

**Bearer / OAuth:**

- Pre-request script exchanges credentials for **`access_token`**, then **`pw.env.set("BEARER", token)`** and set `Authorization: Bearer {{BEARER}}` header on dependent requests—or use Hoppscotch Bearer auth slots if simpler.

Never log passwords, PATs, or raw tokens—refer to headers as “applied” without pasting secrets.

---

## Guidewire journeys (what good suites cover, follow requirements from the user)

Real flows span IDs end-to-end:

- **Accounts** (accountId, accountNumber)
- **Jobs / versions** (jobId, versionId)
- **Policies** (policyId, policyNumber)
- Contacts/drivers, **documents**, **composite** calls (assert every sub-response)

### What to test

- **Smoke:** shallow GETs, auth path, minimal create-read per app slice.
- **Functional:** lifecycle tests (jobs quote→bind), billing touchpoints, document flows, composites.
- **Negative:** malformed bodies (400 semantics), bogus IDs (404), conflicts (409/422), forbidden (403).
- **Contract:** invariant keys/types on critical payloads—not whole-body clones.
- **Perf (rare):** burst only when asked; sequential `hopp` runs are slow by design—parallelize collections only via CI matrix with isolated data.

---

## Collection layout (recommended)

Mirror mental model of Postman/Newman-era suites:

```
00_auth/
01_smoke/
02_accounts/
03_jobs_versions/
04_policy_claim_flows/
90_scratch/        # intentional “lab” + ad hoc exports live here sometimes
91_teardown/
```

---

## Postman migration

CLI ingests **Hoppscotch** JSON only:

1. Postman → Export **collection v2.1**.
2. Hoppscotch UI → Import from Postman; fix auth where advanced types failed.
3. Optional experimental script migration for `pm.*` → **`pw.*`** — review manually.
4. Export Hoppscotch JSON → **`hopp test -e env.json collection.json`**

### Quick `pm` → `pw` reference

| Postman | Hoppscotch |
|---------|------------|
| `pm.test` | `pw.test` |
| `pm.response.code` | `pw.response.status` |
| `pm.response.json()` | `pw.response.body` |
| `pm.environment.set/get` | `pw.env.set` / `pw.env.get` |

---

## CI outline

1. **`actions/setup-node`** (Node ≥ 22 recommended).
2. Install OS build deps once if `npm install -g @hoppscotch/cli` demands them.
3. `npm i -g @hoppscotch/cli`
4. `hopp test -e ${{ secrets-mapping }} collection.json --reporter-junit reports/api.xml`
5. Upload JUnit to your CI reporter / quality gate.

Secrets stay in CI vaults; wire them into **`env.json` generation step** **or** `export VAR=…` shells before invoking `hopp`.

---

## Deliverables

- Versioned **`*.hoppscotch`/exported JSON** collections + template env (**no secrets**).
- Scratch exports for exploratory stories when needed (git-ignore local env).
- Keep local environment files, generated reports, and scratch exports in the work-item root's `artifacts/`,
  outside linked repository checkouts. When running a checked-in collection, configure report output there.
- Lightweight **coverage map**: business flow ↔ folders ↔ endpoints.
- Regression evidence: JUnit attachments on builds when enforcing gates.

---

## Pitfalls

- Expecting **`hopp`** to fail on HTTP 404 without scripting — it won't unless **`pw`** says so.
- Shipping secrets inside collection JSON or committing `env.local.json`.
- Drift between Postman-era scripts and **`pw`** — re-run assertions after imports.
- Forgetting teardown / test data tagging (`AUT_<runId>`) on shared GW tenants — polluting QA.

---

## Troubleshooting cues

Common hits: **`node-gyp` build deps**, **`pw.expect` outside `pw.test`**, PAT workspace must be **team** (not personal), wrong **`--server`**, env format mismatch (`hopp test --help` for your pinned version beats stale docs snippets).
