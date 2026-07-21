# Nxdify Feature - Core Implementation

## Overview

Nxdify is a ComfyUI node that generates image variations with **Seedream 5 Pro** via
**PiAPI**. It takes 1-10 reference images and one prompt, and returns a single generated image.

## Inputs

| Input | Type | Notes |
|-------|------|-------|
| `inputcount` | INT (1-10) | How many reference slots to expose. Set it, then click **Update inputs**. |
| `image_1` ... `image_N` | IMAGE | The reference images. `image_1` is always present; `image_2`+ are added dynamically by the JS extension (KJNodes pattern) and arrive via `**kwargs`. |
| `prompt` | STRING (multiline) | Generation prompt |
| `piapi_api_key` | STRING (password) | Your PiAPI key |
| `size` | `2K` \| `1K` | Seedream 5 Pro output size |
| `aspect_ratio` | `1:1`, `16:9`, `9:16`, `4:5`, `21:9`, `3:2`, `2:3`, `4:3`, `3:4` | |

Unconnected slots within `inputcount` are skipped. Seedream 5 Pro accepts up to 10
references; the first is free, each additional costs $0.003.

## Generation flow

1. Each reference tensor is converted to JPEG bytes and compressed to ≤5MB.
2. References are hosted at public URLs on **tmpfiles.org** (PiAPI fetches references by
   URL). No key needed; the upload returns a viewer URL, so we rewrite `tmpfiles.org/` →
   `tmpfiles.org/dl/` for the raw bytes ByteDance requires (else "FormatUnsupported").
   tmpfiles is flaky, so uploads retry. Swap `upload_ref_with_retry` to R2/S3 if durability matters.
3. A task is submitted to the PiAPI unified task API and polled until completion.
4. The first output image is downloaded and returned as a ComfyUI tensor.

## PiAPI request

`POST https://api.piapi.ai/api/v1/task` with header `X-API-Key: <key>`:

```json
{
  "model": "seedream",
  "task_type": "seedream-5-pro-less-restriction",
  "input": {
    "prompt": "your prompt text",
    "image_urls": ["<ref_1>", "<ref_2>", "..."],
    "size": "2K",
    "aspect_ratio": "1:1",
    "output_format": "png"
  }
}
```

`task_type` is `seedream-5-pro-less-restriction`. Up to 10 `image_urls` are supported.

## Polling

`GET https://api.piapi.ai/api/v1/task/<task_id>` (same header). Status normalizes to
lowercase; terminal states are `completed` (read `output.image_urls`) and `failed`.
Poll every 3s up to a 5-minute timeout.

## The "?" affiliate funnel

`web/nxdify_help.js` draws a small orange `?` on the node (KJNodes-style). Clicking it
opens a popup: a one-line blurb, the PiAPI affiliate sign-up link, and a short tmpfiles
disclaimer. Wired via `WEB_DIRECTORY = "./web"` in `__init__.py`.

## Image compression

References are compressed to ≤5MB before hosting: reduce JPEG quality (92→52), then
downscale (100%→45%), up to 20 iterations. See `compress_image_bytes_max`.
