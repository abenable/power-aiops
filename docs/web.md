# The web app

A browser front end for the same agent the Discord bot runs, for people who
would rather not use Discord. It lives in `web/` and talks to the agent only
through the [HTTP API](api.md). It has no agent logic of its own; its only
database holds the people who can sign in.

## What it does

| Page | Path | What's there |
|---|---|---|
| Chat | `/c/{thread}` | Ask questions and watch the answer stream in, with a card for every tool call. `/` opens a new conversation. Closing the tab leaves the agent working: open the conversation again, here or on another device, and it picks up the answer in progress. **Stop** stops the run. |
| History | `/conversations` | Every conversation the agent remembers, searchable and filterable by source: this app, Discord, or API and eval runs. |
| Upcoming | `/upcoming` | What the agent will do next without being asked: the alerts and due checks waiting in its inbox, with how often one has failed, and its goals, follow-ups and reports with their next time. Read only. |
| Reports | `/reports` | The daily or weekly digest the bot posts to Discord, rendered on demand, and incident reports: pick a container and it opens as a conversation. |
| Transcript | `/transcripts/{thread}` | One conversation laid out for review: per-turn outcome (answered, failed, no answer), duration, tool calls with arguments, results and latency, token counts, a per-tool table, and the raw JSON to download. An action the run holds waits at the top with **Approve** and **Deny**. |
| Users | `/users` | Admins only: add people, change their role, set a new password, remove them. |
| Sign in | `/login` | Email and password. The only page open to someone who is not signed in. |

The operating policy decides what waits for a person, the same rule as on
Discord. Reads run straight away. When the agent wants to take an action that
the policy holds for confirmation, the run pauses, a pop-up lists the held calls
with the policy's reason, and nothing runs until you approve or deny each one
(or all at once). You can also answer from the card in the chat. A denied call
does not run; the agent is told so and answers from what it has. A reload keeps
the pending calls, and a new question is refused until they are decided or their
time is over (`APPROVAL_EXPIRES_MINUTES`, 60). After that they can no longer be
approved, and the agent has to ask again.

The web server picks neither the tools nor the approvals. A web run gets every
tool the agent has in the current mode, and the API records it as the signed-in
user (`user:<email>`) on the `web` surface; see
[architecture.md](architecture.md#who-a-run-is-for). An API older than this web
app refuses the request, so the chat shows the error and nothing runs.

The chat also takes the Discord bot's commands: `/status`, `/containers`,
`/watchlist`, `/report <service>` (run by the agent, so a held action asks as
above), `/digest [daily|weekly]`, `/help`, and `/watch` / `/unwatch <container>`.
`/status`, `/containers`, `/watch` and `/unwatch` are run by the web server, and
it asks before each one.

Web conversations use thread ids starting `web-`, so they never share memory
with a Discord channel. A background run that a web chat delegated
(`bg:web-<id>:<n>`) opens as a chat too, so an action it holds can be approved
there; the Overview's Review button goes to it. **Live chat** (send a new
question, Stop, resume a stream) is for the person who started that web thread
(`user:<email>` on its first run) or an admin; anyone else is sent to the
transcript. Approving or denying a held action stays open to every signed-in
role (a teammate can clear a pause when the asker is away); a Discord DM's held
actions still need an admin. Discord and API threads open read-only as
transcripts; continuing them from the web would write into that channel's
history. So do incident, goal check and report threads, and the background runs
of all of these. When a run on one of them holds an action, its transcript lists
each held call with **Approve** and **Deny**, and sends the decisions together
once every call has one. That is the request the chat sends, from the same
roles, and the audit names who decided. The run then goes on as the run that
paused, so an incident's answer still goes to the incident channel and a DM's to
the DM. The transcript has no box for a new question. Command results are not
stored in agent memory, so a reloaded chat shows the investigations but not the
command output.

Discord DMs are for admins only. History lists them, their transcripts open,
the Upcoming page lists what is planned on them, and the Actions page and a transcript's audit panel show their runs' audit rows
(actions, and the notes written to memory) only for an admin; for an operator
the API leaves them out and answers `404`. There is no link from a Discord
account to a web user, so "only the person who wrote it" cannot be checked, and
the rule is admins instead. A thread counts as a DM when any run on it came from
one, a delegated run of a DM included. A Discord thread that no run has recorded
as a shared channel, such as one from before runs carried a surface, counts as a
DM too. Shared-channel, API and runtime threads stay open to every signed-in
user as transcripts; web threads appear in History for everyone, but only the
owner (or an admin) opens them as a live chat. The web server sets the API's
`include_dm` (on `/threads`, `/threads/{id}`, `/audit`, `/schedules` and a decision sent to
`/investigate/stream`) for an admin, so only an admin can approve or reject what
a DM run holds. Anyone holding the API key can set it too.

## Signing in and roles

Every page, server function and API route needs a signed-in user, except the
sign-in page and the sign-in routes themselves (`/api/auth/*`, served by
[Better Auth](https://better-auth.com)). A page opened while signed out sends
you to `/login` and back again after you sign in; anything else gets `401`. If
your session ends while a page is open, the next thing you open takes you to
`/login`.
There is no sign-up: an admin adds people. Sign out from the menu under your
name at the bottom of the sidebar.

Each person has one of two roles:

| Role | Can |
|---|---|
| operator | See every page, chat with the agent, approve or reject held actions, and stop every action. |
| admin | Everything an operator can, and also change the autonomy mode, halt the agent, and manage users on the Users page. |

The web server checks the role on every call that needs admin, so an operator
gets `403` from any mode change but the stop (to observe), from the halt, and from every user-management route, whatever
the page shows. For an operator the mode control on the Actions page is
disabled, and the sidebar has no Users link. The last admin cannot be demoted,
and nobody can remove themselves, so there is always someone who can manage
users.

Settings has two controls. **Stop all actions**, for both roles, sets the
mode to observe from the agent's next step, the same as `/stop` on Discord.
The agent keeps answering but takes no action, and only an admin can raise the
mode again, on the Actions page. **Halt the agent**, for admins only, stops the
agent itself: every run in flight is cancelled, new runs are refused, and a run
that slips through ends before its next model call. The halt does not change
the mode, and **Lift the halt** puts the agent back in whatever mode it had, so
to keep it from acting afterwards, stop all actions as well. Operators see
whether the agent is halted but cannot change it. See
[architecture.md](architecture.md#the-halt).

When someone approves or rejects a held action, changes the mode, or halts the
agent, the web server tells the API who it was, and the audit log on the Actions page shows
it as, for example, `by able@example.com (admin)`. See
[api.md](api.md#who-acted-x-operator).

Signing in allows 3 tries per 10 seconds from one address, then answers `429`
until the window passes. A session ends 7 days after you sign in.
Passwords need at least 10 characters with a letter and a number (Users page
and the CLI both check). Setting someone else's password from the Users page
signs them out everywhere; removing them does too.

The app serves plain HTTP, so a password and the session cookie cross the
network unencrypted. On the testbed LAN or the router's wifi, someone capturing
traffic could read them. Tailscale encrypts its own traffic, so the tailnet
address is the safer one to use. When `WEB_HOST` is not loopback and
`BETTER_AUTH_URL` is not `https://…`, the web process logs a warning at start,
and the sign-in page shows the same warning in the browser.

### Adding people from the command line

The first admin has to come from the command line, since nobody can sign in
yet. The script asks for the password without showing it, or reads it from
stdin when piped, and never takes it as an argument:

```bash
# Built app, as in the container
node .output/users.mjs add able@example.com "Able" --role admin
node .output/users.mjs add peter@example.com "Peter"          # operator
node .output/users.mjs password able@example.com              # new password, signs them out

# Development, from web/
node scripts/users.ts add you@example.com "Your Name" --role admin
```

The database is `data/auth.db` under the working directory (`web/data/` in
development, `data/web/` on the host under Compose).

## Running it

It needs the API running. With the API on its defaults, the web app finds it
without configuration: it reads `API_PORT` and `API_KEY` from the repository's
`.env` and nothing else from that file.

```bash
docker compose up -d api        # or: uv run python -m agent api
cd web
npm install
npm run dev                     # http://localhost:3000
```

| Variable | Default | Meaning |
|---|---|---|
| `AGENT_API_URL` | `http://127.0.0.1:${API_PORT}` | Where the API is. Set it when the API is on another host or port. |
| `API_KEY` | from `.env` | Sent as `X-API-Key` when the API requires one. It stays on the web server. |
| `HOST` / `PORT` | `127.0.0.1` / `3000` in Compose | Where the built server listens. |
| `BETTER_AUTH_SECRET` | none | Signs session cookies. The built server refuses to start without it, or with one shorter than 32 characters; `npm run dev` uses a fixed development secret. Make one with `openssl rand -base64 32`. |
| `BETTER_AUTH_URL` | from each request | The usual address of the app, for example `http://192.168.88.10:3000`. |
| `BETTER_AUTH_TRUSTED_ORIGINS` | none | Other addresses it is opened at, comma separated. Needed once `BETTER_AUTH_URL` is set. |
| `AUTH_DB` | `data/auth.db` | The users and sessions database, relative to the working directory. |

`npm test` runs the transcript and command-parsing tests and the role checks
(against an in-memory database), and `npm run typecheck` checks types.

To look at a page without touching a running agent, its secrets or its users,
run both halves on spare ports against scratch files. `PYTHON_DOTENV_DISABLED=1`
and `env -i` keep the repository's `.env` out; the model address points
nowhere, so no run can reach a model. From the repository root:

```bash
S=/tmp/scratch && mkdir -p $S/data && cp policy.toml $S/
openssl rand -hex 16 > $S/key && openssl rand -hex 32 > $S/secret && openssl rand -hex 12 > $S/pw
(cd $S && env -i HOME=$HOME PATH=$PATH PYTHON_DOTENV_DISABLED=1 DATABASE_URL=sqlite:///$S/data/agent.db \
  POLICY_FILE=$S/policy.toml API_KEY=$(cat $S/key) LLM_PROVIDER=openai LLM_BASE_URL=http://127.0.0.1:9/v1 \
  DOCKER_HOST=tcp://127.0.0.1:9 $OLDPWD/.venv/bin/python -m uvicorn agent.api:app --port 8765) &
cd web
WEB="env -i HOME=$HOME PATH=$PATH AUTH_DB=$S/auth.db BETTER_AUTH_SECRET=$(cat $S/secret) AGENT_API_URL=http://127.0.0.1:8765 API_KEY=$(cat $S/key)"
$WEB node scripts/users.ts add admin@scratch.test "Scratch Admin" --role admin < $S/pw
$WEB npx vite dev --port 3765 --strictPort --host 127.0.0.1
```

Sign in at `http://127.0.0.1:3765/login` with the password in `$S/pw`. For a
screenshot, start `google-chrome --headless=new --remote-debugging-port=9333`
and drive it over the DevTools protocol: post the sign-in to
`/api/auth/sign-in/email` from the login page, open the page, then
`Page.captureScreenshot`.

## Deploying it

`docker compose up -d web` builds `web/Dockerfile` and runs it next to the API
on the host network. It binds to loopback unless `WEB_HOST` is set. Compose
passes it the three `BETTER_AUTH_*` settings from `.env` and mounts
`./data/web` for its database; it never sees the LLM or Discord secrets.

On `ctl`, in `~/agent`, set the secret and the addresses **before** this
reaches `main`. The automatic deploy recreates `web`, and without the secret
it exits at once, so the deploy fails and rolls back:

```bash
echo "BETTER_AUTH_SECRET=$(openssl rand -base64 32)" >> .env
echo "BETTER_AUTH_URL=http://192.168.88.10:3000" >> .env
echo "BETTER_AUTH_TRUSTED_ORIGINS=http://ctl:3000,http://192.168.88.20:3000,http://100.69.79.54:3000,http://ctl.springbok-shade.ts.net:3000" >> .env
```

Once the deploy is through, create the first admin. It asks for the password:

```bash
sudo docker compose exec web node .output/users.mjs add able@example.com "Able" --role admin
```

Then sign in at any of those addresses and add everyone else on the Users
page. If the only admin forgets their password:

```bash
sudo docker compose exec web node .output/users.mjs password able@example.com
```

`npm run build` produces a Node server in `.output/`, started with
`npm start` (which needs `BETTER_AUTH_SECRET`), and the user script as
`.output/users.mjs`. The build target comes from [Nitro](https://nitro.build). Set
`NITRO_PRESET` at build time (for example `bun`, `deno-server`, or a hosting
platform's preset) to target another runtime; the routes and code stay the
same.

## How it is built

TanStack Start with file-based routes in `web/src/routes/`:

- **Chat** renders its data on the server and its interface in the browser
  (`ssr: 'data-only'`), since it is a live stream with scroll anchoring. History
  and transcripts are fully server-rendered. The sidebar's recent list and API
  status stream in after the page shell.
- **Search params** (`q`, `source`, `page` on history; `view`, `turn` on
  transcripts) are validated with zod, and bad values fall back to defaults.
- **Server-only code** is in `web/src/server/*.server.ts`, which the build
  refuses to bundle for the browser. The API URL and key never leave the
  server. Typed server functions in `web/src/server/functions.ts` feed the
  loaders.
- **Sign-in** is Better Auth with its admin plugin, in
  `web/src/server/auth.server.ts`, storing users and sessions in SQLite through
  Node's built-in `node:sqlite`, so nothing is compiled for ARM. Its tables are
  created on first use. The two roles and what each may do are in
  `web/src/lib/roles.ts`. A request middleware in `web/src/start.ts` turns away
  anyone not signed in; server functions that need admin check the role
  themselves. The sign-in page is shadcn's `login-03` block, cut to email and
  password.
- **Streaming** goes through one server route, `POST /api/chat`. It relays the
  API's `/investigate/stream` events as an AI SDK UI message stream, which the
  chat renders with AI Elements (message, tool, confirmation, shimmer,
  prompt input) on shadcn/ui. The run belongs to the thread, not the request:
  when the browser goes away the response ends and the run goes on. A chat page
  that opens while its thread has a run in flight shows the transcript up to that
  run's question and rejoins it through `GET /api/chat/{thread}/stream`
  (`useChat`'s `resume`), which relays the API's
  `GET /threads/{thread}/stream`. Stop calls `DELETE /threads/{thread}/run`
  through the `stopRun` server function.

The look follows `web/DESIGN.md` (from `npx getdesign@latest add framer`) with
the palette cut to black, white and grays. The sidebar is shadcn's `sidebar-07`
block, collapsing to icons, with the Marconi Lab logo recoloured for the dark
background (`web/public/`).
