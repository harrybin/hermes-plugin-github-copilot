# GitHub Copilot for Hermes Agent

A [Hermes Agent](https://github.com/NousResearch/hermes-agent) model-provider plugin that lets
Hermes use your GitHub Copilot subscription. It runs the
[GitHub Copilot OpenAI bridge](https://github.com/harrybin/github-copilot-openai-bridge) for you:
the plugin downloads a pinned bridge release, installs it and starts it in the background, so there
is nothing to clone, build or run by hand.

## Why use this plugin?

- **Broad model choice:** Use the models available through your signed-in Copilot account, including
  Auto and any enabled Fusion tiers.
- **Flexible routing or predictable behavior:** Auto and Fusion route requests across models; choose
  a concrete model when you want a predictable model and context window for the conversation.
- **Optional image generation:** Add the native image companion separately; it must be enabled and
  selected on its own and requires an eligible Copilot account.
- **Managed bridge setup:** The plugin installs a pinned, integrity-checked bridge release and
  manages its startup, with no manual bridge clone or build.

These features are not exclusive to this plugin. Model and image-generation availability depends on
your Copilot account and the enabled configuration.

**Getting started?** Begin with [GitHubCopilot-To-Hermes-Bridge](https://github.com/harrybin/GitHubCopilot-To-Hermes-Bridge).
You do not need to manage this `hermes-plugin-github-copilot` repository; the plugin automatically
downloads, installs and runs the bridge as described below.

For text-to-image with an eligible Copilot account, see the optional [native image companion](#copilot-image-generation)
and the [Copilot image-generation skill](skills/copilot-image-generation/SKILL.md).

## Requirements

- Node.js 20.19+ on the 20.x line, or Node.js 22.12+ (Node.js 21 is not supported; tested on 24 and 26)
- GitHub Copilot access, signed in via the Copilot CLI on this machine

## Install

```bash
hermes plugins install harrybin/hermes-plugin-github-copilot --enable
```

That is the whole setup. Then pick the provider like any other, e.g.
`hermes --provider copilot-bridge -m auto` (or `hermes model` / `/model`, where it is listed as
**GitHub Copilot (bridge)**). The install asks no questions and needs no external API key. On first
use the plugin creates a random per-profile bridge key in `$HERMES_HOME/.copilot-bridge-key` (mode
0600 on POSIX) and adds only its local provider credential to the Hermes picker.

Plugins are **per Hermes profile**: install and enable the plugin in each profile that should use it.

```bash
# A specific profile
hermes -p <profile> plugins install harrybin/hermes-plugin-github-copilot --enable

# From a local checkout (on Windows use two slashes after file:, e.g. file://C:/...)
hermes -p <profile> plugins install "file://C:/path/to/hermes-plugin-github-copilot" --enable
```

`--enable` switches the plugin on right away; without it, run `hermes plugins enable copilot-bridge`.
Or in `config.yaml`:

```yaml
model:
  provider: copilot-bridge
  model: auto            # any id from the model picker
```

## How it works

- **Install only on first provider use.** Enabling/importing the plugin performs no download and
  starts no process. The first request for `copilot-bridge` fetches exactly the reviewed commit
  `0c28994a716cbe82e5156c13bb35ba5853e8965d` of bridge **v3.1.2** from the `harrybin` fork,
  verifies each of `server.mjs`, `package.json` and `package-lock.json` against hard-coded SHA-256
  hashes, then runs `npm ci --ignore-scripts --omit=dev`. It keeps the installed tree in a per-user
  cache (`v3.1.2-0c28994a716c`). Old runtime directories are retained rather than recursively
  guessed and deleted.
- **Start on demand.** When you use the provider, the plugin starts the bridge on a profile-stable
  loopback port (or `COPILOT_BRIDGE_PORT`) and points Hermes at it. One bridge serves every process
  in the profile on that port and exits by itself after `COPILOT_BRIDGE_IDLE_MINUTES` without requests. The bridge requires the plugin's
  key, so a different server on the port is reported instead of used.
- **Hermes owns context compaction.** Bridge v1.5.0 and later turn off Copilot's own session compaction, so
  Hermes alone decides when and how to compact (its `compression` settings). If a prompt no
  longer fits (for example Fusion routed a turn to a model with a smaller window), the bridge
  answers with a context-length error and Hermes compacts and retries.
- **One Copilot session per Hermes conversation.** Every request carries the Hermes session id
  (`session_key`), so the bridge continues that conversation's own Copilot session and explains
  when it can't. Gateway restart never probes arbitrary listeners or terminates bridge processes;
  a running v3 bridge keeps its sessions until its idle timeout.
- **Local only, no windows.** The bridge listens on `127.0.0.1` only. On Windows, `npm ci` and
  the bridge start without a console window, so nothing pops up, even when Hermes has no console.
- **Packaged Hermes on Windows.** The Hermes desktop app puts its own bundled tools (node, npm,
  gh) first on its PATH, and those can't be started from a plugin ("Access is denied"). The plugin
  uses your own Node.js install and keeps Hermes' tool directories off the bridge's PATH, so the
  Copilot CLI doesn't pick up Hermes' bundled `gh` and report itself signed out.
- **Logs.** Download, `npm ci` and bridge output go to `$HERMES_HOME/logs/copilot-bridge.log`
  (requests, cache hits, cost, context fill).

| Env var | Default | Purpose |
| ------- | ------- | ------- |
| `COPILOT_BRIDGE_PORT` | profile-stable | Defaults to a deterministic 20000–39999 port derived from `HERMES_HOME`; set explicitly only if needed |
| `COPILOT_BRIDGE_BASE_URL` | unset | Use a bridge you run yourself; the plugin then never downloads or starts one |
| `COPILOT_BRIDGE_API_KEY` | generated per profile | Optional 32+ char override; stored by default in `.copilot-bridge-key` with owner-only permissions |
| `COPILOT_BRIDGE_IDLE_MINUTES` | `30` | Bridge exits after this many idle minutes (`0` = never) |
| `COPILOT_BRIDGE_STOP_ON_EXIT` | unset | Stop the bridge when the Hermes process that started it exits |
| `COPILOT_BRIDGE_RUNTIME_DIR` | per-user cache | Where downloaded bridge versions are installed |
| `COPILOT_BRIDGE_SOURCE` | unset | Development: install from a local bridge checkout instead of downloading the pinned release |
| `COPILOT_BRIDGE_USAGE_FILE` | `logs/copilot-bridge-usage.jsonl` under the shared Hermes data root | Override for both bridge and dashboard. Relative paths are based on that root; prefer absolute paths for self-managed bridges. |

What the bridge offers (model catalog, context sizes, Fusion, reasoning, vision, session
continuation, cost reporting) is documented in the
[bridge README](https://github.com/harrybin/github-copilot-openai-bridge#readme).

## Copilot image generation

Native Copilot image generation is supported by the [image companion](image-gen-companion/README.md)
together with an image-capable bridge. It generates a PNG from a text prompt, uses Copilot quota,
and requires an eligible signed-in account. The companion must be enabled and selected separately.

Model plugin **3.1.1** pins bridge **v3.1.2**, which cleans up temporary image session workspaces
and can exit when idle even if workspace removal fails. Installing the model plugin alone does not
enable image generation. If you run the bridge yourself, update it separately to the version
pinned by your model plugin.

Model plugin **3.1.0** introduced the image companion’s `ensure_image_bridge(endpoint, api_key=…)`
hook. It checks the registered loopback endpoint with an authenticated `/v1/sessions`
request, without following redirects or using environment proxies. On managed installs
it starts the bridge on that same registered port if needed; it never starts a
self-managed bridge. Normal chat clients still use the existing startup path.

The companion requires `POST /v1/images/generations`, which the fork's pinned bridge v3.1.2 serves.
Before probing, bootstrapping, resolving a bearer, or sending a prompt for image generation,
obtain the user's explicit consent to use the exact trusted loopback URL registered for the
active profile (including its port and `/v1` path). This is an operator requirement: the fork
companion does not store or enforce a consent receipt. A successful authenticated probe does not
establish ownership of the listener or identify the Copilot account it uses.

### Install the optional usage skill

Plugin installation does not make this skill available to the agent. From a reviewed checkout
of this repository, copy `skills/copilot-image-generation/` into the intended profile's `skills/`
directory, so that `<profile-home>/skills/copilot-image-generation/SKILL.md` exists. Use the
directory containing the profile's `config.yaml` as `<profile-home>`; `hermes config path`
(or `hermes -p <profile> config path` for a named profile) shows that config path.

Run `hermes skills list --source local` (or `hermes -p <profile> skills list --source local`)
to verify that `copilot-image-generation` is listed, then start a fresh agent session in that
profile. Copying the skill does not install or activate the image backend or change provider
selection. Follow the [companion setup](image-gen-companion/README.md) separately, only after
obtaining consent for the intended endpoint.

## Choosing a model: auto or a specific model, not a Fusion tier

Fusion tiers (`fusion`, `fusion-high`, `fusion-max`) route **each request** to a different
model, and Copilot enforces that model's context window per request. Hermes learns one context
window when a chat starts and keeps it for the whole session, so it cannot follow that. The
bridge therefore advertises one conservative window (200k) for `auto` and every Fusion tier (see
[the bridge README](https://github.com/harrybin/github-copilot-openai-bridge#context-windows-of-auto-and-fusion)).

Why Hermes can't track Fusion dynamically:

- Hermes fixes the window per chat at start. Nothing in the request tells it which model Fusion
  picked before the answer arrives.
- The only runtime adjustment is overflow recovery (`agent/turn_overflow.py`,
  `_adopt_provider_context_limit`): when the provider's error reports a limit, Hermes adopts it
  and saves it permanently (`save_provider_context_length`).
- Advertising 272k therefore only helps until the first Claude turn overflows; after that Hermes
  is pinned to 200k again.
- Hermes plugins get no agent or compressor handle, so a plugin cannot change the window per
  request.

**Recommendation:**

- **`auto`** - a safe general default: one conservative 200k window for the whole chat.
- **A specific model** (`claude-sonnet-5.5`, `gpt-6.1-sol`, ...) - best predictability: the
  catalog window matches the model that answers.
- **Context size: the "Large context" switch.** Hermes' model picker shows a Large context
  switch on any model whose provider also lists `<model>-900k`. Models with a size choice
  (e.g. `claude-haiku-5.5`) and Fusion Standard are listed that way: off is the default
  (smaller) tier, on is the long tier with its real window (e.g. 872k for Haiku, 900k for
  Fusion). Fusion High has no long tier: Copilot rejects prompts over 200k there. Older IDs
  (`fusion-1m`, `fusion-200k`, `<model>-1m`, `<model>-100k`) still work but are not listed.
- **Fusion tiers** - still route per request, so for long chats turn on Large context or pick
  a specific model.

## Cost

The bridge reports the AI units (AIU) Copilot billed for each request, and the plugin hands
Hermes the billed price: 1 AIU = US$0.01. Hermes stores it per turn as an **actual** cost,
even though Copilot is a subscription. A response without AI units (an older bridge) is left
unpriced.

## Model prices

The bridge lists Copilot's per-model token prices (AIU per million tokens, 1 AIU = US$0.01) and
the plugin passes them to Hermes' model picker, so the desktop's **Model pricing** setting shows
$/Mtok for each model. `-900k` entries show the long tier's prices; `auto` and Fusion route per
request and have no price. Hermes has no plugin hook for picker prices, so the plugin adds
itself to Hermes' price table (`hermes_cli.models_pricing`); a Hermes without that table shows
no prices. The picker fills prices in the background: open it twice, or press Refresh models.

## Usage dashboard

The plugin-managed bridge appends request metadata to `logs/copilot-bridge-usage.jsonl`
under the shared Hermes data root. A named profile (`<root>/profiles/<name>`) uses the same
file as the root, whether Hermes Desktop was installed by script or from the Microsoft Store.
Without `HERMES_HOME`, the native defaults are `%LOCALAPPDATA%/hermes` on Windows and
`~/.hermes` on macOS and Linux (including any `HERMES_DATA_DIR_SUFFIX`).

The dashboard shows shared bridge totals, plus any legacy usage log in the active profile.
No log files are moved or rewritten. A bridge already running at upgrade time keeps writing to
its original file until it exits; the next launch uses the shared path. Set
`COPILOT_BRIDGE_USAGE_FILE` in both environments if you manage the bridge yourself and want
the dashboard to read its file. For separate Hermes roots running concurrently, use distinct
bridge ports to avoid reusing one root's bridge from another root.

The usage logs never store prompts, responses or tool contents. The dashboard shows costs,
token/cache usage, latency, errors, session continuity and active bridge sessions.
The Copilot cost chip also shows **Last used** for the focused chat (including its earlier
segments after context compression): the latest
backend model reported by Copilot for that chat, not a prediction of which model
Fusion or Auto will pick next. Hover to see the route used for that request and
when it completed. The label refreshes within about five seconds while the chip
is visible and is omitted when there's no matching usage record.
Open **Copilot** from the Hermes Desktop sidebar or the command palette. If the desktop half is
not enabled yet, enable **Copilot Bridge** in **Capabilities > Plugins**. Data starts after bridge
v1.7.0 is running and a request is made.

## Troubleshooting

- **`Unknown provider 'copilot-bridge'`**: the plugin isn't installed and enabled in the profile you launched. Plugins don't carry across profiles; check with `hermes -p <profile> plugins list`.
- **GitHub Copilot (bridge) missing from the model picker** (desktop Settings, chat composer, `/model`): the pickers list only providers with a credential, and the desktop ones only credentials you added explicitly. The plugin adds its own key to the profile's credential pool as such an entry (`manual:copilot-bridge-plugin` in `hermes auth list`), since installing and enabling it is that explicit choice. Plugins before 1.0.2 didn't, so update the plugin (`hermes -p <profile> plugins update copilot-bridge`) and then run `hermes gateway restart`: the running gateway keeps the provider it loaded first, and closing the desktop app doesn't stop it. If you remove that credential with `hermes auth remove`, the plugin leaves it removed.
- **The bridge doesn't start**: check `copilot-bridge.log` in your Hermes home (`$HERMES_HOME/logs/`), which holds the download and `npm ci` output, and confirm `node --version` reports 20.19+ (20.x) or 22.12+. The first start needs access to `github.com` (download) and the npm registry.
- **`port 8788 is used by another server`**: something else listens on the port; set `COPILOT_BRIDGE_PORT` to a free port.
- **Bridge answers 500 with `Not authenticated`**: sign in with the Copilot CLI (`copilot` then `/login`) in a normal terminal, then try again.
- **Coming from the `copilot-proxy` plugin** (`paq85/copilot-openai-proxy`): this plugin replaces it under new names: provider `copilot-bridge` (was `copilot-proxy`) and `COPILOT_BRIDGE_*` settings (were `COPILOT_PROXY_*`), with no aliases. Install this plugin, change `model.provider: copilot-proxy` to `copilot-bridge` in your config, and remove the old plugin (the uninstall skill below removes its leftovers too).

## Uninstalling

Agents can do all of this for you: the repo ships a skill, [`skills/copilot-bridge-uninstall`](skills/copilot-bridge-uninstall/SKILL.md), whose script (`python skills/copilot-bridge-uninstall/scripts/uninstall_copilot_bridge.py`, dry run by default, `--apply` to delete) covers every item below across all profiles, and the legacy `copilot-proxy` plugin too. Copy the folder into a Hermes `skills/` directory to make it available as a skill.

`hermes plugins remove copilot-bridge` (or the desktop Plugins page) only deletes the plugin directory of **the profile you ran it in**. Hermes has no uninstall hook for model-provider plugins, so the plugin cannot clean up after itself. If "GitHub Copilot (bridge)" is still in the model picker afterwards, check these:

- **Another profile still has the plugin.** Plugins are per profile; run `hermes -p <profile> plugins list` for each one, and remove it everywhere (`plugins.enabled` in that profile's `config.yaml` should no longer list `copilot-bridge`).
- **The running Hermes process still has the provider registered.** Hermes discovers provider plugins by adding new ones and never un-registers a removed one, so the entry stays until you **restart the gateway** (`hermes gateway restart`; closing the desktop app leaves it running) and reopen the desktop app.
- **A stale running bridge remains detached.** Gateway startup never kills a listener. The old
  process exits after its configured idle timeout. To switch immediately, stop the node process that
  the user deliberately started, or use `COPILOT_BRIDGE_PORT` for a different bridge instance.
- **The bridge process** exits by itself when idle. The downloaded bridge cache, bridge log and
  usage JSONL can be deleted once that process has exited.

## Development

```bash
python -m unittest test_plugin -v                       # on Windows: py -3 test_plugin.py -v
COPILOT_BRIDGE_SOURCE=../github-copilot-openai-bridge python -m unittest test_plugin -v
```

The tests that start the bridge need Node.js, a signed-in Copilot CLI and access to GitHub (they
download the pinned release); with `COPILOT_BRIDGE_SOURCE` set, one of them installs from that
local bridge checkout instead. `AGENTS.md` has the versioning and release rules.

## Files

- `plugin.yaml`, `__init__.py` — the Hermes plugin (provider `copilot-bridge`)
- `bridge_process.py` — downloads, installs, starts and stops the bridge (no Hermes imports)
- `dashboard/` — usage dashboard backend API
- `desktop/` — Hermes Desktop usage dashboard
- `image-gen-companion/` — optional native image backend and its offline tests
- `test_plugin.py` — tests
- `skills/copilot-bridge-uninstall/` — agent skill that removes the plugin from every profile
- `skills/copilot-image-generation/` — agent skill for routing native image requests through Copilot
- `AGENTS.md` — guidance for coding agents
