---
name: copilot-image-generation
description: Route Copilot image requests and requests using the configured copilot-bridge-image provider through Hermes' native tool.
version: 0.1.0
author: Harald Binkle (harrybin), Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [GitHub Copilot, image generation, Hermes]
    related_skills: []
---

# Copilot Image Generation

Use Hermes' native image tool with the GitHub Copilot bridge companion. This skill guides request routing; it does not install or activate the companion. Requests can use Copilot quota.

## When to Use

- Use for text-to-image requests that explicitly ask for GitHub Copilot. If another image backend is selected, report the mismatch and ask before switching.
- For a request without a named provider, use this skill only when the active profile's `image_gen.provider` is `copilot-bridge-image`. The Copilot chat provider alone is not a trigger.
- If the user explicitly requests another image provider while `copilot-bridge-image` is selected, report the mismatch and stop: do not call `image_generate` until the requested backend is selected, or the user explicitly chooses Copilot and consents to its endpoint as described below. Once another backend is selected, follow its workflow instead of this skill.
- Do not use for image editing, reference-image generation, upscaling, or editable designs.

## Procedure

1. **Check the profile and obtain consent before calling.** The `copilot-bridge` model plugin and `copilot-bridge-image` backend must be loaded in the same profile, in that profile's own Hermes process. `image_gen.provider` must select `copilot-bridge-image`; the chat provider alone does not select it. See `image-gen-companion/README.md` in the plugin repository for setup and compatible versions. Identify the exact registered loopback base URL (scheme, address, port and `/v1` path) from trusted local settings without probing. Obtain the user's explicit consent to use that exact trusted URL for the active profile before resolving a bearer, probing, bootstrapping, or sending a prompt. Do not treat installed plugins, a configured URL, or copied settings as consent. The fork does not store or enforce a consent receipt; this is an operator requirement. An authenticated probe sends the profile bearer to the listener and does not prove which process, profile, or Copilot account owns it. If the endpoint cannot be established or trusted, or consent is missing, stop.
2. **Check the current surface.** Confirm the `image_gen` toolset is enabled and this session exposes the built-in `image_generate` tool. The tool may be deferred; an exact `tool_search` result and `tool_describe` can establish exposure in this session. It is not an external connector. A missing tool can also reflect unmet backend requirements, so report any unverified prerequisites instead of assuming a surface limitation.
3. **Send one request.** Call `image_generate` with the user's text prompt. Do not attach references, request edits, or silently switch providers. One request may spend Copilot credits or quota.
4. **Report the evidence.** Use the surface's normal attachment flow for the returned image; never invent a path. Distinguish a generated file or attachment submission from rendering or delivery verified on the user's actual surface.

## Pitfalls

- HTTP 404 can mean the installed bridge lacks the image endpoint. Check release compatibility instead of resending the request.
- An HTTP 504 or local timeout may occur after generation has run and may spend quota. Do not retry automatically; explain the uncertainty and ask before another attempt.

## Verification

Confirm the tool reported success and returned one usable PNG. Claim delivery only if verified on the user's surface. An offline fixture can verify dispatch, caching and gateway attachment extraction, but not live Copilot eligibility, quota or attachment delivery.
