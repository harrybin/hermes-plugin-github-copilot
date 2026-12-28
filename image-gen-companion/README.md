# Copilot image generation for Hermes

This optional backend routes Hermes' built-in `image_generate` tool to `POST /v1/images/generations` on the local GitHub Copilot bridge. It does not replace the chat provider, and installing the chat provider does not enable it. It sends `{"prompt": "…"}` as UTF-8 JSON and saves the returned PNG in the active profile's `cache/generated/images/` for Hermes' attachment flow. The result does not echo the prompt.

## Release dependency

The model plugin's current bridge pin, **v2.0.0**, does not implement the image endpoint. This change leaves that pin alone. Image generation depends on an upstream [bridge release](https://github.com/paq85/github-copilot-openai-bridge/releases) that adds `POST /v1/images/generations` (expected to be a MINOR release; the tag does not yet exist). Before shipping image support with the managed bridge, update the pin to the published tag and verify the released pair. The companion can also use a trusted, explicitly configured local bridge that already implements the endpoint. HTTP 404 means you should check bridge compatibility before sending another prompt.

## Requirements and activation

- Hermes with the native `ImageGenProvider` plugin API and Pillow.
- The `copilot-bridge` model plugin **2.2.0 or later** in the same profile, with its `ensure_image_bridge` hook and existing bearer resolver. No separate image API key is needed.
- The profile's own Hermes process, not a process routing a turn into another profile. The registered API URL must use literal `127.0.0.1` or `::1` and end in `/v1`. Bootstrap and generation bypass proxy settings and do not follow redirects. Use only a trusted local listener: the health probe sends it the bearer and checks for HTTP 200; it does not prove process identity or image-route support.

Once an image-capable bridge is available, copy `plugin.yaml` and `__init__.py` from this directory into the target Hermes profile's `plugins/copilot-bridge-image/` directory. Run against that same profile (add `-p <profile>` for a named profile):

```sh
hermes plugins enable copilot-bridge-image
hermes config set image_gen.provider copilot-bridge-image
hermes config set image_gen.model copilot-native
```

`copilot-native` is a Hermes label, not a model sent to Copilot. Ensure the `image_gen` toolset is enabled on the target surface, and use a process that has loaded the plugin. To remove the companion, restore the previous `image_gen` settings and run `hermes plugins remove copilot-bridge-image` in each profile where you installed it. Generated files already in the profile's image cache are not removed.

## Behavior

Text-to-image only: no editing, reference images, upscaling or explicit image dimensions. The bridge chooses the dimensions; put composition guidance in the prompt. The companion accepts exactly one fully decodable PNG, with limits of 32 MiB for the JSON body, 20 MiB for PNG bytes and 16 million pixels. Each generation sends one POST and may spend Copilot credits depending on account eligibility and quota. The companion does not automatically retry or fall back.

The image POST uses a 610-second socket timeout (the bridge contract allows up to 600 seconds for generation, with time left for its reply). This is not a wall-clock deadline. A local `bridge_timeout` and an HTTP 504 from the bridge are distinct; neither means no credits were spent. Check before retrying.

## Offline integration tests

From this directory, using Hermes' Python environment:

```sh
PYTHONPATH=/path/to/hermes \
COPILOT_MODEL_PLUGIN_SOURCE=/path/to/hermes-plugin-github-copilot \
/path/to/hermes/python -m unittest discover -s tests -v
```

These tests copy both plugins into a disposable Hermes home, run real plugin discovery and `image_generate` dispatch, and verify exact cached bytes and gateway attachment-tag extraction against a loopback fixture. They make no Copilot requests and do not establish that the released bridge pair, a real Copilot account or live attachment delivery works.
