<div align="center">

<img src="brand/logo.png" alt="Morgenruf logo: a rooster in sunglasses holding a mug of coffee" width="240">

### Async standups, coffee chats and kudos for Slack. Free for every seat, hosted or self-hosted, MIT licensed.

An open-source alternative to Geekbot, Donut, Standuply and HeyTaco, in one app. Morgenruf collects async daily standups, pairs people for random coffee chats, handles peer recognition, and answers the questions that need all three at once. Add it to Slack on the free hosted instance in about two minutes, or run the same MIT code yourself on Docker or Helm and keep every answer in your own Postgres.

<a href="https://api.morgenruf.dev/install?utm_source=github&utm_medium=readme"><img alt="Add to Slack" height="40" width="139" src="https://platform.slack-edge.com/img/add_to_slack.png" srcset="https://platform.slack-edge.com/img/add_to_slack.png 1x, https://platform.slack-edge.com/img/add_to_slack@2x.png 2x"></a>

<sub>Free on the hosted instance CloudDrove runs, at any team size. Prefer your own servers? See [Quick Start](#quick-start).</sub>

[![Release](https://img.shields.io/github/v/release/morgenruf/morgenruf?label=release&color=2ea043)](https://github.com/morgenruf/morgenruf/releases) [![Tests](https://github.com/morgenruf/morgenruf/actions/workflows/test.yml/badge.svg)](https://github.com/morgenruf/morgenruf/actions/workflows/test.yml) [![codecov](https://codecov.io/gh/morgenruf/morgenruf/branch/main/graph/badge.svg)](https://codecov.io/gh/morgenruf/morgenruf) [![Docker pulls](https://img.shields.io/docker/pulls/morgenruf/morgenruf?color=2496ed&logo=docker&logoColor=white)](https://hub.docker.com/r/morgenruf/morgenruf) [![Helm chart](https://img.shields.io/badge/helm-charts.morgenruf.dev-0f1689?logo=helm&logoColor=white)](https://charts.morgenruf.dev) [![Status](https://img.shields.io/badge/status-live-2ea043)](https://status.morgenruf.dev) [![License: MIT](https://img.shields.io/github/license/morgenruf/morgenruf?color=blue)](LICENSE)

[**Website**](https://morgenruf.dev) · [**Documentation**](https://docs.morgenruf.dev) · [**Helm charts**](https://charts.morgenruf.dev) · [**Status**](https://status.morgenruf.dev) · [**Changelog**](CHANGELOG.md) · [**Roadmap**](ROADMAP.md)

[![Backed by CloudDrove](https://img.shields.io/badge/backed%20by-CloudDrove-1f6feb?labelColor=0d1117)](https://clouddrove.com) [![Commercial support](https://img.shields.io/badge/commercial%20support-available-2ea043?labelColor=0d1117)](#commercial-support)

<sub>*Morgenruf* (German), *morning call*. Built over a weekend at a Tim Hortons in Kitchener, Ontario 🇨🇦☕</sub>

</div>

---

<img src="docs/screenshots/today.jpg" alt="The Today page: this morning's answers with each person's mood, one marked blocked, and who is still to answer" width="100%">

## Why Morgenruf

Standup tools charge per person per month to send a message and collect a reply. Pairing tools charge again for the introductions. Recognition tools charge a third time. Morgenruf does all three for nothing: on the free hosted instance, or on your own infrastructure where the data never leaves it.

| | Morgenruf | Hosted SaaS |
|---|---|---|
| Cost per seat | none, any team size, hosted or self-hosted | a per-person monthly fee, per product |
| Where standup data lives | your Postgres, or the free hosted instance | the vendor's |
| Source | MIT, all of it | closed |
| Standups, pairing and recognition | one app | usually three subscriptions |
| Kubernetes and Helm | first class | rarely offered |
| AI assistant access | MCP server included | not offered |
| Leaving | it is already yours | export and migrate |

This table sticks to what is structural. For free plan limits and prices of eleven standup bots, each read from the vendor's own pricing page, see the [Slack standup bots comparison](https://morgenruf.dev/compare/standup-bots/?utm_source=github&utm_medium=readme). If a hosted tool does something you need and Morgenruf does not, [open an issue](https://github.com/morgenruf/morgenruf/issues/new/choose).

## What you get

Every screenshot below is a real Morgenruf screen or Slack message, filled with an invented team.

### Standups that put the blocker first

The summary lands in the channel once everyone has answered or the window closes. Anyone blocked is named at the top, so it gets read before the rest.

<img src="docs/screenshots/standup-summary.jpg" alt="The standup summary in Slack: who is blocked at the top, then each person's answers" width="560">

### Coffee chats that end in a meeting

The introduction names who was matched, gives them a starter question and offers hours that suit both timezones. The pair votes on one, and Zoom books it at that hour.

<img src="docs/screenshots/coffee-chat-intro.jpg" alt="The coffee chat introduction in Slack: who was matched, a starter question, and hours that suit both timezones" width="100%">

### Kudos that say why

`kudos @teammate` and a reason. The post names the person and quotes the reason, and the dashboard keeps two leaderboards: who was thanked most, and who thanks others most.

<img src="docs/screenshots/kudos-slack.jpg" alt="A kudos post in Slack naming the person and quoting the reason" width="100%">

<img src="docs/screenshots/kudos-leaderboards.jpg" alt="Kudos leaderboards: who was recognised most, and who recognises others most" width="100%">

### Insights that need two signals at once

Blockers repeated for days with nobody clearing them, and people who answer every standup but are never thanked. Neither shows up in a standup tool or a kudos tool alone.

<img src="docs/screenshots/insights.jpg" alt="Insights: a teammate filing standups with no recognition, and a blocker repeated for three days" width="100%">

### Celebrations around your working week

Birthdays and work anniversaries in a channel. One that falls on a weekend or a company holiday is posted on the last working day before it.

<img src="docs/screenshots/celebrations.jpg" alt="Coming up: two birthdays and two work anniversaries, one posted early on Friday" width="100%">

### Polls in the channel

`/morgenruf poll` and a question. Vote with buttons, watch the bars move, or keep results hidden until it closes. Anonymous votes cannot be tied to anyone once the poll closes.

<img src="docs/screenshots/poll-slack.jpg" alt="A poll in Slack with vote buttons, result bars and the names of who voted" width="560">

### One person per feature, not one admin for everything

Press a chip to put the team lead in charge of standups and someone in HR in charge of coffee chats and kudos. Neither of them can mint an API key or publish the workspace's standups.

<img src="docs/screenshots/members.jpg" alt="Member cards in the dashboard showing which features each person runs" width="100%">

---

## Modules

Morgenruf ships as five modules over one deployment and one database. Each one is independent: it owns its own migrations, Slack handlers, dashboard routes and scheduled jobs, and can be switched off without touching the others.

| Module | What it does | On by default |
|---|---|---|
| **Standups** | Async daily standups, summaries, mood, blockers, webhooks | Yes |
| **Coffee chats** | Random 1:1 pairings from a channel on a cadence, history-aware so the same two people are not matched twice in a row | No, needs extra scopes |
| **Kudos** | Peer recognition with a daily allowance, a custom token, and leaderboards for receivers *and* givers | Yes |
| **Celebrations** | Birthdays and work anniversaries posted in a channel, around your working days and company holidays | No, an admin turns it on |
| **Insights** | Questions that need two signals at once: blockers nobody has cleared in days, people who answer every standup and are thanked by nobody | Yes |

A module is only live when all four gates pass, checked in order:

1. **Deploy allowlist**: `MORGENRUF_MODULES=standup,kudos` ships a build with the others present but dark. Unset means no restriction.
2. **Granted scopes**: Coffee chats needs `mpim:write`, `mpim:history` and `users.profile:read`. A workspace that installed before those scopes existed stays dark until it re-authorises, rather than erroring at runtime.
3. **Workspace toggle**: per-workspace, from the dashboard.
4. **Module default**: what a workspace that has never chosen gets.

### Coffee chats

Pick a channel and a cadence. Everyone in it is paired and introduced in a group DM; when the count is odd, one group of three forms so nobody sits out. Matching is history-aware, so the same two people are not put together twice running.

**The introduction carries the meeting, not just the names.** A programme can hold a room everyone uses and a chat length, and where two people's working days overlap it proposes hours that suit both, each one a click away from their calendar. The wording is careful on purpose:

> These fit everyone's working hours. Nobody has checked your calendars, so pick whichever is actually free.

Without calendar access we can say an hour suits their timezones, never that they are free. Implying otherwise would be worse than offering nothing.

**Agreeing a time.** The pair is offered hours that suit both of them and votes with a button. When both pick the same one, that is the meeting. With Zoom connected, the meeting is created at that hour and the link goes back into the conversation; without it, the programme's own room is used, or none at all. Linking Zoom is per person, from the message itself, and revoking it affects nobody else.

Group size runs from 2 to 8. A remainder of two or more forms its own group rather than being folded into a larger one, so ten people in fours are 4, 4 and 2, not 5 and 5. Anyone can ask for a different match, once per round.

Three days later the bot nudges pairs that have not met, and closes the round on day six by asking whether they did. That answer is reported four ways rather than two: **met**, **did not meet**, **no reply**, and **not delivered**. The last is a delivery failure on our side, not people failing to show up, and folding it into "did not meet" would blame them for our bug.

**Run now** starts a round without waiting for the cadence, so a programme can be tried the day it is set up. **Snooze** takes someone out for a fortnight from the Slack App Home, which is where they will think to look.

**Match on working hours** is a per-programme switch, off by default and worth leaving off unless you know it applies. A nine-to-five in Toronto and one in Kolkata share no hours at all, so turning it on for a team spread that widely stops matching them entirely.

### Kudos

`kudos @teammate nice work on the deploy` in a DM to the bot. Or, in any channel Morgenruf is in, write `@teammate`, your kudos emoji and a reason (`@sam 🍁 great lesson today`): it counts as a kudos for everyone mentioned, and Morgenruf adds a ✅ to the message. Reacting to a message with the kudos emoji works too. Any emoji can be the token. Each person gets a daily allowance that resets at midnight *in their own timezone*, and unused ones do not carry over. That is what makes people spend them.

The person you thank gets a DM with who it is from and why. To share kudos with everyone too, pick a **Kudos channel** under **Kudos → The token your team gives**. Only channels Morgenruf is in are listed, so invite it to the channel first.

**Using the Morgenruf icon as your kudos token:** download it from **Kudos → The token your team gives**, add it in Slack under **Customize workspace → Add custom emoji** with the name `morgenruf`, and the bot picks it up within a day on its own. It falls back if the emoji is ever removed, so a workspace never ends up posting `:morgenruf:` as literal text.

Setting the token by hand switches that off and keeps whatever you choose. Changing the daily allowance does not: the settings form submits every field, and treating any save as a token choice used to opt workspaces out of the emoji they had just imported.

### Celebrations

Birthdays and work anniversaries, posted in a channel you choose, from the dates in the member profile. Off until a workspace admin turns it on.

- **One post per kind per day.** Two birthdays on the same day are one message, a birthday double; three or more are listed together. Anniversaries count the years, and a start date less than a year ago is skipped.
- **Around your calendar.** Set the working days (Monday to Friday by default, Sunday to Thursday, or any other week) and keep a list of company holidays, typed in or imported as `date,name`. A celebration on a weekend or a holiday is posted on the last working day before it: on Friday, "Tomorrow is..." for Saturday and "On Sunday it's..." for Sunday; before a run of holidays, "On 25 December it's...".
- **Its own clock.** Posts go out at a time you pick (09:00 by default) in a timezone you pick, separate from any standup's.
- **Never twice.** Each post is recorded before it is sent, so a restart or a second pod does not repeat it. If the bot was down at post time, it catches up within the next few hours.
- **🎉 on every post**, added by the bot so people pile on. That needs the `reactions:write` scope. A workspace that installed before the scope existed still gets the posts, and gets the reaction once an admin re-authorises Slack.
- **Asking for dates.** Once Celebrations is on, each person with neither date on file gets one DM asking for them, with **Add my dates** (opens the profile form) and **Skip me** (turns celebrating off for them). **Ask for dates**, on the Celebrations and Members pages, sends it again to whoever is still missing dates, at most once per person every 30 days, and shows how many people and the message first. Joining the celebrations channel asks too.
- **HR can run it.** Celebrations is delegable: a workspace admin gives someone the Celebrations grant from **Members**, and they look after the settings, the holidays and asking for dates without being a workspace admin.
- Nobody who chose "Don't celebrate me publicly", nobody who has left and no deactivated member is ever posted.

Invite @Morgenruf to the channel so it can post there.

### Member profile

Every member has a short profile: birthday, start date, role, location and "ask me about". It is part of the core rather than a module, because several features read it: Celebrations now, and intros and onboarding buddies next.

People fill it in themselves from the **Your profile** section of the Slack App Home, with `/morgenruf profile`, or on **My profile** in the dashboard. All three open the same form and go through the same validation.

A workspace admin can edit anyone's profile from **Members**, and import dates for the whole company from the HR tool's export:

```csv
email,birthday,start_date
priya@example.com,03-14,2023-03-01
tom@example.com,1990-07-04,2021-09-13
```

People are matched by email. The import shows a preview first (matched, unmatched, invalid) and saves nothing until you confirm, and it never replaces what someone entered themselves unless you tick **Overwrite entries members made themselves**.

What is stored, and for how long:

- **Birthdays are day and month only.** A full date in the CSV has its year dropped before it is saved. There is no column for a year.
- **Start dates keep their year**, because anniversaries count years.
- **Removed when someone leaves.** When the Slack sync sees a person has gone, their profile is marked, and a nightly job deletes it 30 days later. Coming back within those 30 days keeps it.
- **Uninstalling** removes every profile along with the rest of the workspace's data.
- Anyone can clear their own dates at any time, and "Don't celebrate me publicly" is one checkbox.

Profiles are readable over MCP with `get_member_profiles`.

### The smaller things

| | |
|---|---|
| **Edit window** | Answers stay editable for a configurable period after filing |
| **Per-user timezone** | `timezone Europe/London` in a DM. Kudos allowances and coffee chat hours use it, and so does a standup set to local time |
| **Local standup times** | A standup can ask each person at 09:00 in their own timezone, with one report for the whole team in a reference timezone (the editor picks the westernmost one). Reminders and nudges follow each person's clock too. The editor warns when the report would post before someone has been asked |
| **Mood** | An optional fourth question, tracked over time |
| **Auto-linking** | Jira and GitHub references in an answer become links |
| **Webhooks** | HMAC-signed, on `standup.completed` |
| **Automation rules** | "If nobody answers by 10, post in #leads" |
| **CSV export** | Every page that shows numbers can hand them over |
| **App Home** | Workspace status, pause and snooze, inside Slack |
| **Public feed** | An optional read-only URL for today's standups |
| **Postgres** | Full history, migrations applied on start |

---

## Quick Start

**Don't want to run anything?** [Add to Slack](https://api.morgenruf.dev/install?utm_source=github&utm_medium=readme) installs Morgenruf on the free hosted instance. Invite `@Morgenruf` to a channel and create a standup from the dashboard. Everything below is for running it yourself.

**1. Create the Slack app.** [api.slack.com/apps](https://api.slack.com/apps) → **Create New App** → *From manifest*, and paste [`slack-manifest.yaml`](./slack-manifest.yaml). Add `https://<your-domain>/oauth/callback` under **OAuth & Permissions**, then copy the client id, client secret and signing secret.

**2. Run it.** Pick whichever of these you already have.

<details open>
<summary><b>Kubernetes (Helm)</b></summary>

```bash
helm repo add morgenruf https://charts.morgenruf.dev
helm repo update

helm upgrade --install morgenruf morgenruf/morgenruf \
  --namespace morgenruf --create-namespace \
  --set slack.clientId="YOUR_CLIENT_ID" \
  --set slack.clientSecret="YOUR_CLIENT_SECRET" \
  --set slack.signingSecret="YOUR_SIGNING_SECRET" \
  --set externalDatabase.url="postgresql://user:pass@host:5432/morgenruf" \
  --set flaskSecretKey="$(openssl rand -hex 32)" \
  --set app.url="https://api.your-domain.com"
```

`flaskSecretKey` signs dashboard sessions, so generate a real one rather than leaving it blank. Details and every value in [**Kubernetes Deployment**](#kubernetes-deployment).

</details>

<details>
<summary><b>Docker Compose</b></summary>

```bash
git clone https://github.com/morgenruf/morgenruf.git
cd morgenruf/app
cp .env.example .env     # Slack credentials and APP_URL go in here
docker compose up -d
```

Slack has to reach you over HTTPS, so expose it with a tunnel while you try it: `cloudflared tunnel --url http://localhost:3000`, then set that URL as `APP_URL`. Full walkthrough in [**Docker and Mac quickstart**](#docker-and-mac-quickstart).

</details>

<details>
<summary><b>From source</b></summary>

For development, install Tilt, uv, Node.js 24, pnpm, and Docker, then start the complete stack from the repository root:

```bash
tilt up
```

Open <http://localhost:3006/dashboard/>. Tilt handles dependencies, a dedicated local Postgres database, migrations, Flask restarts, and Vite hot reload. Add Slack credentials in `app/.env` when you need login or bot features. See [Development setup](CONTRIBUTING.md#development-setup) for tunnels, port overrides, and shutdown. If Yaoki or another project already uses Tilt port 10350, run `tilt up --port 10351`.

For Slack development, configure a [stable HTTPS URL with a named Cloudflare tunnel](CONTRIBUTING.md#stable-https-url-for-slack-development). Tilt can start the tunnel automatically, and its hostname stays the same across restarts so Slack's OAuth and request URLs stay valid.

To build the production containers from the current checkout instead, use the local Compose configuration:

```bash
cd app
cp .env.example .env
# Set DB_PASSWORD and FLASK_SECRET_KEY to generated secrets in .env.
# Set APP_URL=http://localhost:3006 for the local port.
docker compose -p morgenruf -f docker-compose.yml -f docker-compose.local.yml up -d --build
```

The database is included, and the separate migration service applies the schema before the backend starts. The frontend gateway opens the application at `http://localhost:3006/dashboard/`. See [Development setup](CONTRIBUTING.md#development-setup) for the Python environment, tests, and local service commands.

</details>

**3. Install it into Slack.** Open `https://<your-domain>/` and authorise. The person who installs it is the first admin.

---

## Who can change what

Two roles, plus a grant per feature.

| | Workspace admin | Feature admin | Member |
|---|---|---|---|
| Standups: create, edit, delete, automation rules | yes | with the standups grant | no |
| Coffee chats: programmes, members, run a round now | yes | with the coffee chats grant | no |
| Kudos: allowance, token and channel | yes | with the kudos grant | no |
| Celebrations: settings, working days, holidays, asking for dates | yes | with the celebrations grant | no |
| Member profiles: edit anyone's, import dates | yes | no | their own only |
| Roles, invitations, API keys, webhooks, the public feed, feature switches | yes | no | no |
| Reading any page | yes | yes | yes |

A workspace admin hands a feature over from **Members**: each card carries a chip per feature, pressed to give it and pressed again to take it back. The team lead runs the standups, someone in HR runs coffee chats and kudos, and neither of them can mint an API key or publish the workspace's standups at a public URL.

The person who installed the app always counts as an admin, whatever the members table says, so a workspace cannot lock itself out. Demoting the last admin is refused for the same reason.

---

## Standup Format

The bot DMs each member 4 questions:

```
✅ What did you complete yesterday?
🎯 What are you working on today?
🚧 Any blockers?
🎭 How are you feeling today? (😊 Great / 😐 Okay / 😔 Struggling)
```

Then posts a formatted summary to the configured channel:

```
📋 Standup — Alice  |  April 5, 2026

✅ Yesterday
  Deployed Terraform module, PR #42 merged

🎯 Today
  Load balancer configuration

🚧 Blockers
  Waiting on AWS quota approval

🎭 Mood: 😊
```

---

## DM Commands

| Command | Description |
|---------|-------------|
| `standup` | Start your standup now |
| `skip` | Skip today's standup |
| `I'm away` / `I'm back` | Go on vacation (no standup DMs) / return from it |
| `timezone <tz>` | Set your personal timezone (e.g. `timezone Europe/London`) |
| `kudos @teammate <reason>` | Give someone recognition (also `/kudos`) |
| `help` | Show available commands |

A keyword only counts when it is the whole message (any case, trailing punctuation ignored), so "I need help with the deploy" is an ordinary message. While you are answering a standup, `skip` and `pass` are answers (`pass` leaves the question blank), `help` shows help without using up the answer, and `standup` tells you one is already in progress. `I'm away` closes the open standup, like the **I'm away** button.

`/morgenruf profile` opens your member profile, and `/morgenruf help` (or `/morgenruf` on its own) lists what Morgenruf can do in your workspace, following which features are switched on.

Coffee chat replies are buttons rather than typed commands: **We met**, **Not this time**, **Skip this round** and **Pause** appear on the messages the bot sends, so nothing there can collide with `skip`.

---

## MCP Server

Morgenruf exposes its data to AI assistants over MCP, so you can ask questions in plain language instead of reading dashboards. Generate a key in the dashboard under **MCP**, then point your client at `https://api.morgenruf.dev/mcp` with an `Authorization: Bearer <key>` header.

**`tools/list` is per-workspace.** Only modules that pass all four activation gates advertise their tools, so an assistant is never offered a tool for a feature the workspace has switched off.

| Area | Tools |
|---|---|
| Standups | `get_standups`, `get_today_standups`, `get_blockers`, `get_participation`, `get_members`, `search_standups`, `get_workspace_summary`, `get_mood_summary` |
| Member profiles | `get_member_profiles` (read only; birthdays as MM-DD, never a year) |
| Kudos | `get_kudos_leaderboard`, `get_recent_kudos`, `get_kudos_settings` |
| Coffee chats | `list_coffee_chat_programs`, `get_coffee_chat_rounds`, `get_coffee_chat_attendance`, `get_coffee_chat_pairs` |
| Insights | `get_stuck_blockers`, `get_unrecognised_contributors` |

Questions these make answerable: *"who has been blocked on the same thing for days?"*, *"who answers standup every day and has never been thanked?"*, *"which coffee chat pairings never actually happened?"*

Full reference: [docs.morgenruf.dev/mcp.html](https://docs.morgenruf.dev/mcp.html)

---

## Docker Images

The Flask backend and React frontend run as separate services behind one public origin. The frontend image serves static Vite assets and proxies authentication, APIs, and integration callbacks to the backend.

```bash
docker pull morgenruf/morgenruf:latest
docker pull morgenruf/morgenruf-frontend:latest
```

Docker Compose and the Helm chart configure both services. For production, pin both images to the same immutable release: set `MORGENRUF_VERSION` in Compose, or set both `image.tag` and `frontend.image.tag` in Helm. Keep `APP_URL` set to the public frontend origin. Existing Slack and Zoom callback paths are unchanged.

Upgrade both services together. To roll back, restore both image tags (or use `helm rollback`) together; this frontend migration does not change the database schema. The `morgenruf` service keeps its name and port and now points at the frontend, which serves the dashboard and proxies every backend route it does not handle itself, so an existing ingress or tunnel needs no change. The backend is reachable directly on `morgenruf-backend` for anything that wants it. CI first stages both images under `build-<commit SHA>` tags, scans and signs their digests, and promotes matching release tags only after both builds and the backend, frontend, API contract, and browser checks pass. Staging tags are for the release pipeline; deploy the matching version or `sha-` tags.

### GitHub Actions / CI

Both images are built and pushed on every push to `main` and on version tags (`v*`) via `.github/workflows/docker.yaml`. Frontend CI checks TypeScript, lint, unit and browser tests, the production build, and generated API drift.

If you fork this repo, add the following secrets under **Settings → Secrets and variables → Actions**:

| Secret | Value |
|---|---|
| `DOCKERHUB_USERNAME` | `morgenruf` |
| `DOCKERHUB_TOKEN` | Your DockerHub access token |

## Docker and Mac quickstart

The fastest way to run Morgenruf locally or on a Mac server.

### Prerequisites
- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (Mac/Linux/Windows)
- A Slack app: [create one](https://api.slack.com/apps) using the manifest at `slack-manifest.yaml`

### 1. Clone and configure

```bash
git clone https://github.com/morgenruf/morgenruf
cd morgenruf/app
cp .env.example .env
# Edit .env with your Slack credentials
```

### 2. Start

```bash
docker compose up -d
```

That's it. The bot is now running at `http://localhost:3000`.

### 3. Expose to the internet (required for Slack webhooks)

Slack needs to reach your bot. Options:

**Cloudflare Tunnel (recommended: free, no port forwarding):**
```bash
brew install cloudflare/cloudflare/cloudflared
cloudflared tunnel --url http://localhost:3000
# Copy the https://xxxx.trycloudflare.com URL
# Set APP_URL=https://xxxx.trycloudflare.com in .env
# docker compose up -d app
```

**ngrok:**
```bash
ngrok http 3000
# Copy the https URL and set APP_URL in .env
```

### 4. Configure your Slack app

Set these URLs in your Slack app settings:
- **Event Subscriptions Request URL:** `https://your-tunnel-url/slack/events`
- **OAuth Redirect URL:** `https://your-tunnel-url/oauth/callback`
- **Interactivity Request URL:** `https://your-tunnel-url/slack/interactions`

Then click **"Add to Slack"** from `https://your-tunnel-url/install`.

**Socket Mode (no inbound traffic from Slack).** If your organization does not
want Slack calling into the server, use Socket Mode instead of the two request
URLs above:

1. In your Slack app, open **Socket Mode** and turn it on.
2. Under **Basic Information → App-Level Tokens**, create a token with the
   `connections:write` scope.
3. Set `SLACK_APP_TOKEN=xapp-...` in `.env` (Helm: `slack.appToken`) and restart.

The bot then opens an outbound websocket to Slack, and `/slack/events` and
`/slack/interactions` are no longer served. The dashboard and the OAuth
redirect still run over HTTP, but only browsers reach them, so they can stay
behind your private access. Slack does not list Socket Mode apps in its
directory, so this is for self-hosted installs only.

### Mac as a permanent server

To run on a Mac Mini or Mac server permanently:

```bash
# Start on boot
brew services start docker  # or use Docker Desktop login items

# Keep containers running
docker compose up -d --restart-policy always
```

---

## Kubernetes Deployment

> **On the bundled database.** `postgresql.enabled=true` runs a single StatefulSet using the official `postgres` image, which is what this project's own production deployment uses. It replaced a Bitnami subchart whose images were withdrawn from Docker Hub, so any chart before **0.9.0** fails on that path with `ErrImagePull`. It is there for trials; anything with real data behind it should use `externalDatabase.url`.
>
> The password is required when the bundled database is enabled. Generate one with `openssl rand -hex 16` and keep it in your values file: changing it later will not change the password already initialised inside the volume.

Morgenruf ships a production-ready Helm chart. Its source is [morgenruf/helm-charts](https://github.com/morgenruf/helm-charts), published at [charts.morgenruf.dev](https://charts.morgenruf.dev).

### Database (recommended: external PostgreSQL)

> **We recommend using an external PostgreSQL instance** rather than the bundled sub-chart. The bundled sub-chart is convenient for testing but adds operational complexity in production. Bitnami images were also removed from Docker Hub, which can cause pull failures.

**Good options:**
- [CloudNativePG](https://cloudnative-pg.io/) operator (k8s-native)
- [Supabase](https://supabase.com) / [Neon](https://neon.tech) (managed, free tiers)
- AWS RDS / Google Cloud SQL / Azure Database
- Plain `postgres:16` StatefulSet in your cluster

Once you have a database, create the database and user:

```sql
CREATE DATABASE morgenruf;
CREATE USER morgenruf WITH PASSWORD 'strongpassword';
GRANT ALL PRIVILEGES ON DATABASE morgenruf TO morgenruf;
```

### Install

```bash
helm repo add morgenruf https://charts.morgenruf.dev
helm repo update

helm upgrade --install morgenruf morgenruf/morgenruf \
  --namespace morgenruf \
  --create-namespace \
  --set slack.clientId="YOUR_CLIENT_ID" \
  --set slack.clientSecret="YOUR_CLIENT_SECRET" \
  --set slack.signingSecret="YOUR_SIGNING_SECRET" \
  --set externalDatabase.url="postgresql://morgenruf:pass@host:5432/morgenruf" \
  --set flaskSecretKey="$(openssl rand -hex 32)" \
  --set app.url="https://api.your-domain.com"
```

> **Migrations** run automatically as an init container on every pod start, and are idempotent and safe.

### Cloudflare Zero Trust (no ingress controller)

If you use Cloudflare Tunnel instead of an ingress controller:

```bash
# Disable ingress in Helm
--set ingress.enabled=false

# Then add a Public Hostname in Cloudflare Zero Trust dashboard:
# Hostname: api.your-domain.com
# Service:  http://morgenruf-frontend.morgenruf.svc.cluster.local:8080
```

### Gateway API (HTTPRoute)

If your cluster uses [Gateway API](https://gateway-api.sigs.k8s.io/) instead of (or in addition to) Ingress, enable the chart's HTTPRoute and point it at your Gateway:

```bash
helm upgrade --install morgenruf morgenruf/morgenruf \
  --namespace morgenruf \
  --create-namespace \
  --set ingress.enabled=false \
  --set httpRoute.enabled=true \
  --set httpRoute.hostName="api.your-domain.com" \
  --set httpRoute.gateway.name="morgenruf-gateway" \
  --set httpRoute.gateway.namespace="morgenruf" \
  # ... plus required slack / database / app.url values
```

Requires Gateway API CRDs and an existing Gateway that matches `httpRoute.gateway`. Disable Ingress when HTTPRoute owns the hostname so you don't double-route the same host.

### values.yaml reference

```yaml
# Required ─────────────────────────────────────────────
slack:
  clientId: ""           # Slack app → Basic Information → Client ID
  clientSecret: ""       # Slack app → Basic Information → Client Secret (32 chars)
  signingSecret: ""      # Slack app → Basic Information → Signing Secret

externalDatabase:
  url: ""                # postgresql://user:pass@host:5432/db

flaskSecretKey: ""       # openssl rand -hex 32

app:
  url: "https://api.your-domain.com"   # Public HTTPS URL for OAuth redirects

# Optional ─────────────────────────────────────────────
resend:
  apiKey: ""             # Resend API key for welcome emails (free tier ok)

ingress:
  enabled: true          # set false for Cloudflare Tunnel / Gateway API / custom routing
  className: "nginx"
  hosts:
    - host: api.your-domain.com

httpRoute:
  enabled: false         # set true for Gateway API HTTPRoute
  hostName: "api.your-domain.com"
  gateway:
    name: morgenruf-gateway
    namespace: morgenruf
```

> ⚠️ **Common mistake:** `slack.clientSecret` and `slack.signingSecret` are **different values**. Both are found on your Slack app's **Basic Information** page. Client Secret: 32 hex chars (e.g. `346a428c78b0d8c84b70e74d12a58ab5`). Signing Secret: 32 hex chars, listed separately under "App Credentials"

---

## Helm Chart Structure

Source: [morgenruf/helm-charts](https://github.com/morgenruf/helm-charts), in `morgenruf/`.

```
morgenruf/
├── Chart.yaml
├── values.yaml
└── templates/
    ├── deployment.yaml   ← init container runs migrations
    ├── service.yaml
    ├── ingress.yaml
    ├── httproute.yaml    ← Gateway API HTTPRoute (optional)
    ├── redis.yaml
    ├── configmap.yaml
    └── secret.yaml
```

---

## Deploy

---

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `SLACK_CLIENT_ID` | ✅ | Slack app client ID |
| `SLACK_CLIENT_SECRET` | ✅ | Slack app client secret |
| `SLACK_SIGNING_SECRET` | ✅ | Request signing secret (not needed with Socket Mode) |
| `SLACK_APP_TOKEN` | | App-level token (`xapp-...`). Turns on Socket Mode, see below |
| `DATABASE_URL` | ✅ | PostgreSQL connection URL |
| `APP_URL` | ✅ | Public base URL (e.g. `https://api.morgenruf.dev`) |
| `FLASK_SECRET_KEY` | ✅ | Random secret for session cookies |
| `PORT` | | HTTP port (default: `3000`) |
| `RESEND_API_KEY` | | For welcome emails (optional) |
| `ZOOM_CLIENT_ID` | | Zoom account linking (optional, see below) |
| `ZOOM_CLIENT_SECRET` | | Zoom account linking (optional, see below) |

---

## Zoom meetings (optional)

Each person connects their own Zoom account from the Morgenruf tab in Slack. After that, a coffee chat gets a real meeting **scheduled for the time the pair agree**, hosted on the account of whoever in the pairing has connected.

Leave the two variables unset and the feature is absent rather than broken: no button appears and nothing fails.

1. Create a **user-managed** OAuth app at <https://marketplace.zoom.us/develop/create>.
2. Set its redirect URL to `<APP_URL>/connect/zoom/callback`.
3. Give it the scopes `meeting:write:meeting` and `user:read:user`.
4. Set `ZOOM_CLIENT_ID` and `ZOOM_CLIENT_SECRET`, or `zoom.clientId` and `zoom.clientSecret` in the Helm chart.

Both must be set. With only one, the feature stays off rather than half on.

**Distribution.** An unpublished Zoom app can only be installed by users inside your own Zoom account, which is enough to try it. Letting other workspaces connect requires publishing the app on the Zoom Marketplace, which goes through their review.

Anyone can disconnect their own account from the same Morgenruf tab. Zoom refresh tokens also expire after 90 days unused, and the tab says "reconnect" rather than showing an unlinked state, so a link that aged out is distinguishable from one that was never made.

The dashboard shows Zoom's own mark next to the setting, from [Simple Icons](https://simpleicons.org) (CC0), as it does for Slack, Google Meet and Microsoft Teams. It marks the integration, never Morgenruf itself: Zoom's Partner Brand Guide governs use of the mark, and their app review keeps another company's logo off your app icon.

---

## Google Chat (Beta)

Morgenruf supports Google Chat via the Chat REST API and a service account.

> **Note:** Google Chat bot integration requires **Google Workspace** (not free Gmail accounts).

### Setup

1. **Create a GCP project** at [console.cloud.google.com](https://console.cloud.google.com)
2. **Enable the Chat API**: _APIs & Services → Library → Google Chat API → Enable_
3. **Create a service account**: _IAM & Admin → Service Accounts → Create_
4. **Download the JSON key** for the service account
5. **Set the env var**: paste the entire JSON as a single line:
   ```bash
   GOOGLE_CREDENTIALS='{"type":"service_account","project_id":"...","private_key":"...","client_email":"...",...}'
   ```
6. **Configure the bot in Google Chat Admin**: _admin.google.com → Apps → Google Chat → Manage bots_
   - Set the **Webhook URL** to: `https://your-domain.com/google/events`
   - Enable _Direct messages_ and _Space messages_
7. **Restart Morgenruf**: the Google Chat blueprint is registered automatically when `GOOGLE_CREDENTIALS` is set.

### Commands (in Google Chat DM or Space)

| Command | Description |
|---------|-------------|
| `/standup` | Start your daily standup |
| `/skip` | Skip today's standup |
| `/help` | Show available commands |

---

## FAQ

### Is Morgenruf really free?

Yes, for any number of people, and there are no paid plans. The hosted instance CloudDrove runs is free, and self-hosted you pay only for your own server and database. It is MIT licensed, so every feature is in this repository.

### Can I run it without Kubernetes?

Yes. Docker Compose is a `cp .env.example .env` and a `docker compose up -d` away, and it runs happily on a spare Mac mini or a small VPS. The Helm chart is there for people who already have a cluster, not as the only route.

### Where is my standup data stored?

Self-hosted, in your own Postgres. The install talks to Slack only, plus Zoom, email (Resend), an AI provider or PostHog analytics if the operator turns those on; all are off by default. On the free hosted instance, answers are stored on servers CloudDrove operates in a Canadian data centre, as the [privacy policy](https://morgenruf.dev/privacy/) sets out.

### Is this a Donut alternative? A Geekbot alternative?

It covers what teams use those for: Geekbot and Standuply for async standups, Donut for random coffee chats and introductions, HeyTaco for kudos. Running one app rather than three is most of the point, along with owning the data. It is not a clone of any of them, and if something you rely on is missing, say so in an issue.

### Does it work with Microsoft Teams or Google Chat?

Google Chat is in beta: standups collected and posted, `/standup` and `/kudos` commands. Microsoft Teams is not supported as a platform; a Teams meeting link can be used as a coffee chat room, which is a different thing. Slack is the first-class platform.

### What Slack permissions does it need?

The manifest in [`slack-manifest.yaml`](./slack-manifest.yaml) is the full list. Coffee chats need three extra scopes (`mpim:write`, `mpim:history`, `users.profile:read`), and a workspace that installed before those existed keeps the feature dark until it re-authorises rather than failing at runtime. Celebrations uses `reactions:write` for its 🎉, and posts without it until a workspace re-authorises.

### Can I let someone run standups without making them an admin?

Yes, that is what the per-feature grants are for. See [**Who can change what**](#who-can-change-what).

### Does it need a public URL?

Slack needs to reach it over HTTPS. A Cloudflare tunnel is enough, including for a machine with no open ports and no ingress controller, and that path is documented.

### Will it work for a team of five? Of five hundred?

Both. Delivery is per-person and resumable, so a large channel is a queue rather than a burst, and a restart mid-round picks up where it stopped instead of messaging everyone twice.

---

## Built in Canada, over coffee

Morgenruf was written over a weekend at a Tim Hortons in Kitchener, Ontario, which is also where the name comes from: *Morgenruf* is German for *morning call*, and Kitchener was Berlin, Ontario until 1916. The rooster in the logo is holding a double-double.

Canadian open source, MIT licensed, no venture funding, no per-seat pricing and no paid tier waiting to charge you once your team grows: the hosted instance is free too. Built and maintained by [Anmol Nagpal](https://github.com/anmolnagpal) at [CloudDrove](https://clouddrove.com) in Waterloo Region, with [commercial support](#commercial-support) for teams who would rather not run it themselves. If you are also building open-source developer tools in Canada, [say hello](https://github.com/morgenruf/morgenruf/discussions).

---

## Repository Structure

```
morgenruf/
├── app/
│   ├── src/            ← Python bot (Flask + slack-bolt)
│   ├── openapi.json    ← Generated browser API contract
│   └── Dockerfile
├── frontend/           ← React + Vite application, shared UI, feature modules
├── scripts/            ← API generation and drift checks
├── pnpm-workspace.yaml ← Frontend workspace commands
├── brand/              ← Logo & brand assets
├── slack-manifest.yaml ← Slack app manifest
├── CHANGELOG.md
└── README.md
```

---

## What's next

Announcements land in [Discussions](https://github.com/morgenruf/morgenruf/discussions) and in the [release notes](https://github.com/morgenruf/morgenruf/releases). Watch the repo if you want them as they happen. Nothing below is built yet, and the order follows what people ask for, so [saying you want one](https://github.com/morgenruf/morgenruf/discussions/new?category=ideas) moves it.

| Coming | What it is | State |
|---|---|---|
| **Intros** | A welcome card for each new joiner, built from their member profile | Designed |
| **Onboarding buddies** | A new hire paired with a buddy by the coffee chat matcher, with a checklist for their first weeks | Planned |
| **Calendar** | Hold the hour a coffee chat pair agreed on their calendars, not just in the message. Google Calendar first | Designed |
| **Meet and Teams rooms** | Created for a pairing the way Zoom already is. A pasted room link works today | Designed |
| **Microsoft Teams** | Teams as a platform alongside Slack: standups collected and posted, commands, Adaptive Cards | In progress |
| **Public REST API** | Read and write what the dashboard can, for teams that want to script it. The MCP server already covers reading | Planned |

Shipped so far, by release: [CHANGELOG.md](CHANGELOG.md). Longer-range thinking: [ROADMAP.md](ROADMAP.md).

---

## Commercial support

Morgenruf is MIT licensed and free to self-host, with no paid tier and nothing held back from this repository. That does not change.

It is built and maintained by [Anmol Nagpal](https://github.com/anmolnagpal) at [CloudDrove](https://clouddrove.com), a DevOps consultancy that runs Kubernetes for other people for a living, which is why the Helm chart and the migration story are the parts that get the most care.

If you would rather not run it yourself, CloudDrove can: installation, a managed cluster, upgrades, and someone to call. Write to [hello@clouddrove.com](mailto:hello@clouddrove.com).

| | Self-hosted | With CloudDrove |
|---|---|---|
| Licence | MIT, every feature | MIT, every feature |
| Price | free, any team size | quoted for the work |
| Who runs it | you | CloudDrove |
| Upgrades and migrations | you, `helm upgrade` | handled |
| Support | GitHub issues and discussions, best effort | contracted response |
| Your data | your database | your cloud account, your database |

Paid support funds the work but never gates it: a bug is a bug, and it gets fixed for everybody.

---

## Contributing

PRs welcome! See [CONTRIBUTING.md](./CONTRIBUTING.md) for guidelines.

---

---

## License

[MIT](./LICENSE)
