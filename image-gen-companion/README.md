# Copilot Bridge Image Generation for Hermes

This companion routes the built-in `image_generate` tool to the GitHub Copilot bridge's native text-to-image endpoint. It does not replace the chat model provider. It sends `POST /v1/images/generations` with UTF-8 JSON (`{"prompt": "…"}`), reusing the installed `copilot-bridge` model plugin's image bootstrap and bearer-credential hooks. Validated PNGs are saved under the selected Hermes profile's `cache/generated/images/` for the normal Hermes attachment flow. The prompt is not echoed in the result.

## Requirements

- Hermes with the native `ImageGenProvider` plugin API and Pillow.
- The **same profile** needs an image-capable `copilot-bridge` model plugin with the `ensure_image_bridge` hook and a pin to a bridge that serves `POST /v1/images/generations`. The installed model plugin 3.0.0 lacks the hook. The draft model plugin 3.1.0 adds it but still pins bridge 3.0.1, which lacks the endpoint. Neither is a deployable pairing for image generation; an unpublished bridge checkout is not a release.
- The bridge API must use `127.0.0.1` or `::1` with a base path of `/v1`. Use the profile's own Hermes process, not a process routing a turn into a different profile. Bootstrap and image requests both go directly to the registered URL without using environment proxies or following redirects. Use only a trusted local listener: the probe sends the profile bearer key to that endpoint, and its authenticated version response is a compatibility check, not proof of process ownership or the listener's executable bytes.

## Install and select

For this uncommitted local copy, place only `plugin.yaml` and `__init__.py` in the intended profile's `plugins/copilot-bridge-image/` directory. Then run these commands against **that same profile**:

```sh
hermes plugins enable copilot-bridge-image
hermes config set image_gen.provider copilot-bridge-image
hermes config set image_gen.model copilot-native
```

For a named profile use `hermes -p <profile> …`. After publishing this directory as a Git repository, Hermes' normal one-command install and enable is `hermes plugins install <repo> --enable`; image-provider selection remains separate so installing this companion does not override an existing provider. `copilot-native` is a Hermes label, not a model sent to Copilot. Ensure `image_gen` is enabled on the target Hermes surface and start a fresh session in a process that has loaded the plugin. A running gateway may need to be restarted later, during a planned rollout.

The bridge chooses the image dimensions; put composition guidance in the prompt. Editing, reference images, and upscaling are not supported. The response must contain exactly one image in `data`, a decodable PNG. A response with zero or multiple entries is rejected without saving an image. Limits are 32 MiB for the JSON response, 20 MiB for the decoded PNG file and 16 million pixels. Each generation sends one POST and may spend Copilot credits. The plugin does not retry or fall back to another provider. If you see HTTP 404, check the deployed bridge version before sending another prompt.

The image POST uses a 610-second socket timeout (the bridge allows up to 600 seconds for generation, plus 10 seconds for the reply). This is not a wall-clock deadline or a change to the startup probe. `bridge_timeout` means the companion did not complete the request at the socket layer; HTTP 504 means the bridge responded with its own deadline error. Neither establishes that the request was free. Check before retrying.

## Offline integration tests

From this directory, using the Python interpreter for the installed Hermes runtime:

```sh
PYTHONPATH=/path/to/hermes \
COPILOT_MODEL_PLUGIN_SOURCE=/path/to/copilot-bridge-working-copy \
python -m unittest discover -s tests -v
```

The tests copy the real model-provider plugin into a disposable Hermes home, exercise native plugin discovery and `image_generate` dispatch, and use an authenticated ephemeral loopback test server. No production config, runtime, credentials, or Copilot credits are used.

## Release gate: verify the exact pair before rollout

1. With release authorization, review and publish the image-capable bridge first. Read the remote `v<version>` tag back and resolve it to the full reviewed commit. Compute SHA-256 for `server.mjs`, `package.json` and `package-lock.json` from that commit. Do not treat a local version string or a branch as a release.
2. In a separate model-plugin checkout, update `BRIDGE_VERSION`, `BRIDGE_COMMIT`, all three `BRIDGE_FILE_SHA256` entries, the manifest version and the README. With `COPILOT_BRIDGE_SOURCE` unset, verify `bridge_process.runtime_dir()` in a disposable `HERMES_HOME` and private `COPILOT_BRIDGE_RUNTIME_DIR`; this exercises the real immutable download, hash checks, `npm ci --ignore-scripts` and cache manifest without starting the bridge. Stage the resulting runtime and the SDK fixture (`images.test.mjs`) from that same reviewed bridge commit together in scratch.
3. Run this from the companion checkout using Hermes Python, Node with `--permission` and `--allow-net` (verified on Node 26), the reviewed model plugin, and the staged runtime. Use the same exact companion bytes you intend to deploy:

   ```sh
   PYTHONPATH=/path/to/hermes /path/to/hermes/python tests/verify_bridge_pair.py \
     exact-pin /path/to/repinned-model-plugin /path/to/staged-runtime .
   ```

   The probe refuses a pin mismatch before launch. It has a disposable Hermes home and random loopback port/key, launches the real bridge with its SDK fixture and without permission to spawn children, checks absent/wrong bearer rejection, then verifies Hermes writes the exact fixture PNG and reports the bridge's 504 without a second cached file. This exercises the self-managed endpoint path, not launcher ownership, Copilot entitlement, or live attachment delivery. `missing-hook`, `missing-route`, and `wrong-version` are negative checks. `candidate-probe-only` changes only the expected version in the disposable Python process for development diagnostics; it is **not** release evidence.
4. Release the compatible model plugin and companion only after the offline gate passes. Get separate approval for one potentially billed smoke through the intended Hermes surface in an isolated profile (verify actual usable PNG attachment and no retry), and for updates/restart in any live profile. Roll back to previous plugin refs and settings if needed. If a stale bridge owns the managed port, let it exit when idle or switch to an approved free loopback port; do not kill a process based on a port or the version probe.