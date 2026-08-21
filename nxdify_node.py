import io
import re
import time
import asyncio
import logging
import concurrent.futures
from typing import Tuple
from PIL import Image
import torch
import numpy as np
import aiohttp

# All node output goes through this logger, prefixed so it's greppable in the
# ComfyUI console. ComfyUI configures root logging, so info+ shows by default.
logger = logging.getLogger("nxdify-hearmemanai")


def _log(msg):
    logger.info("[nxdify-hearmemanai] %s", msg)


def _warn(msg):
    logger.warning("[nxdify-hearmemanai] %s", msg)


def _err(msg):
    logger.error("[nxdify-hearmemanai] %s", msg)


PIAPI_BASE = "https://api.piapi.ai"

# PiAPI fetches reference images by URL, so every ref has to sit at a public host
# first. tmpfiles is tried first because its files expire on their own (~1h);
# catbox is the fallback for machines that cannot reach tmpfiles at all, and it
# keeps what you upload, so it is only used when tmpfiles is unreachable.
REF_HOST_ORDER = ("tmpfiles", "catbox")

# catbox's edge drops any request whose User-Agent identifies itself as Python
# (verified 2026-08-21: "python-requests/..." and "Python/3.12 aiohttp/..." get the
# HTTP/2 stream killed, while curl/Go/okhttp/browser UAs all get 200), so the node
# has to introduce itself as something else.
REF_HOST_USER_AGENT = "Mozilla/5.0 (compatible; ComfyUI-Nxdify-Nodes)"


def host_unreachable(e: Exception) -> bool:
    """True when the TCP/TLS connection itself failed — refused, reset, timed out.

    That means the host is blocked or down *for this machine*, so sitting through
    the backoff and asking it twice more only burns a minute. Skip to the next host.
    """
    return isinstance(e, (aiohttp.ClientConnectionError, OSError, asyncio.TimeoutError))
# PiAPI's Seedream 5 Pro task_type.
TASK_TYPE = "seedream-5-pro-less-restriction"

ASPECT_RATIOS = ["1:1", "16:9", "9:16", "4:5", "21:9", "3:2", "2:3", "4:3", "3:4"]
MAX_REFS = 10  # Seedream 5 Pro accepts up to 10 reference images


def build_task_body(prompt: str, image_urls, size: str, aspect_ratio: str) -> dict:
    """PiAPI unified-task-API body for a Seedream 5 Pro generation."""
    return {
        "model": "seedream",
        "task_type": TASK_TYPE,
        "input": {
            "prompt": prompt,
            "image_urls": image_urls,
            "size": size,
            "aspect_ratio": aspect_ratio,
            "output_format": "png",
        },
    }


def extract_image_urls(output) -> list:
    """Pull generated image URLs out of a completed task's output payload."""
    if not isinstance(output, dict):
        return []
    urls = output.get("image_urls")
    if isinstance(urls, list) and urls:
        return [u for u in urls if isinstance(u, str)]
    # tolerate an images:[{url}] shape too
    imgs = output.get("images")
    if isinstance(imgs, list):
        return [i.get("url") for i in imgs if isinstance(i, dict) and i.get("url")]
    return []


class NxdifyNode:
    """
    ComfyUI node for image generation with Seedream 5 Pro via PiAPI.
    Takes 1-10 reference images plus a prompt and returns a generated image.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                # Set how many reference slots you want (1-10) and click "Update inputs".
                # Seedream 5 Pro accepts up to 10 references. image_2..image_10 are added
                # dynamically by the JS extension and arrive via **kwargs.
                "inputcount": ("INT", {"default": 1, "min": 1, "max": MAX_REFS, "step": 1}),
                "image_1": ("IMAGE",),
                "prompt": ("STRING", {
                    "multiline": True,
                    "default": ""
                }),
                "piapi_api_key": ("STRING", {
                    "default": "",
                    "password": True
                }),
                "size": (["2K", "1K"], {
                    "default": "2K"
                }),
                "aspect_ratio": (ASPECT_RATIOS, {
                    "default": "1:1"
                }),
            },
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("image",)
    FUNCTION = "execute"
    CATEGORY = "image/generation"

    MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5MB
    POLL_INTERVAL = 3.0
    POLL_TIMEOUT = 300.0  # 5 min

    def compress_image_bytes_max(self, image_bytes: bytes, max_bytes: int) -> bytes:
        """
        Compress image to fit under max_bytes.
        Strategy:
        1. Try reducing JPEG quality (start at 92, down to 52)
        2. If still too large, downscale image (start at 100%, down to 45%)
        3. Repeat until under limit or minimums reached
        """
        if len(image_bytes) <= max_bytes:
            return image_bytes

        # Convert to PIL Image
        img = Image.open(io.BytesIO(image_bytes))
        img = img.convert("RGB")
        base_w, base_h = img.size

        quality = 92
        scale = 1.0

        for _ in range(20):  # Max 20 iterations
            w = max(1, int(base_w * scale))
            h = max(1, int(base_h * scale))

            # Resize if needed
            working = img if (w == base_w and h == base_h) else img.resize((w, h), Image.Resampling.LANCZOS)

            # Save as JPEG
            buf = io.BytesIO()
            working.save(buf, format="JPEG", quality=quality, optimize=True)
            data = buf.getvalue()

            if len(data) <= max_bytes:
                return data

            # Reduce quality first
            if quality > 52:
                quality = max(52, quality - 10)
                continue

            # Then downscale
            if scale > 0.45:
                scale = scale * 0.85
                quality = 92  # Reset quality
                continue

            # Can't compress further
            return data

        return image_bytes

    def tensor_to_bytes(self, tensor: torch.Tensor) -> bytes:
        """Convert a ComfyUI IMAGE tensor ([B,]H,W,C, range 0-1) to JPEG bytes."""
        if len(tensor.shape) == 4:
            tensor = tensor[0]  # Remove batch dimension -> (H, W, C)

        # ComfyUI IMAGE tensors are HWC — use directly, no permute.
        img_array = (tensor.cpu().numpy() * 255.0).astype(np.uint8)

        # Handle alpha channel if present
        if img_array.shape[2] == 4:
            # Convert RGBA to RGB with white background
            alpha = img_array[:, :, 3:4] / 255.0
            rgb = img_array[:, :, :3]
            img_array = (rgb * alpha + 255 * (1 - alpha)).astype(np.uint8)

        # Convert to PIL Image
        img = Image.fromarray(img_array)

        # Convert to RGB if needed
        if img.mode != "RGB":
            img = img.convert("RGB")

        # Save to bytes
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=95, optimize=True)
        return buf.getvalue()

    async def _upload_tmpfiles(self, data: bytes, session: aiohttp.ClientSession) -> str:
        """Host on tmpfiles.org and return the raw-bytes URL."""
        # tmpfiles' upload API only returns a *viewer* URL (tmpfiles.org/<id>/<file>)
        # that serves HTML — ByteDance rejects that as "FormatUnsupported". The real
        # raw-bytes link is a signed /dl/<token>/<id>/<file> URL that only appears
        # inside the viewer page's HTML, so we fetch the page and extract it.
        fd = aiohttp.FormData()
        fd.add_field("file", data, filename="image.jpg", content_type="image/jpeg")
        async with session.post("https://tmpfiles.org/api/v1/upload", data=fd) as resp:
            status = resp.status
            body = await resp.json(content_type=None)
        view_url = (body.get("data") or {}).get("url") if isinstance(body, dict) else None
        if status != 200 or not view_url:
            raise ValueError(f"tmpfiles upload failed ({status}): {str(body)[:120]}")

        async with session.get(view_url) as page:
            html = await page.text()
        m = re.search(r"https?://tmpfiles\.org/dl/[^\"'<> ]+", html)
        if not m:
            raise ValueError(f"tmpfiles: no /dl/ link found on {view_url}")
        return m.group(0)

    async def _upload_catbox(self, data: bytes, session: aiohttp.ClientSession) -> str:
        """Host on catbox.moe and return the raw-bytes URL."""
        # catbox answers with the file URL as plain text and serves the bytes under
        # the right content-type, so unlike tmpfiles there is no viewer page to scrape.
        fd = aiohttp.FormData()
        fd.add_field("reqtype", "fileupload")
        fd.add_field("fileToUpload", data, filename="image.jpg", content_type="image/jpeg")
        headers = {"User-Agent": REF_HOST_USER_AGENT}
        async with session.post("https://catbox.moe/user/api.php", data=fd, headers=headers) as resp:
            status = resp.status
            text = (await resp.text()).strip()
        if status != 200 or not text.startswith("http"):
            raise ValueError(f"catbox upload failed ({status}): {text[:120]}")
        return text

    async def upload_ref_with_retry(self, image_bytes: bytes, session: aiohttp.ClientSession, idx: int = 0, max_attempts: int = 3) -> str:
        """Host one reference image at a public URL, walking REF_HOST_ORDER until one takes it.

        Within a host, a flaky answer (5xx, malformed body) is retried with backoff.
        A refused connection is not — that host is unreachable from here, so we move on.
        """
        compressed = self.compress_image_bytes_max(image_bytes, self.MAX_IMAGE_SIZE)
        _log(f"ref #{idx}: hosting {len(compressed)} bytes (compressed from {len(image_bytes)})")

        failures = []
        for host in REF_HOST_ORDER:
            upload = getattr(self, f"_upload_{host}")
            for attempt in range(max_attempts):
                try:
                    url = await upload(compressed, session)
                    _log(f"ref #{idx}: hosted on {host} at {url}")
                    return url
                except Exception as e:
                    if host_unreachable(e):
                        _warn(f"ref #{idx}: {host} is unreachable from this machine ({e}); trying the next host")
                        failures.append(f"{host}: {e}")
                        break
                    if attempt == max_attempts - 1:
                        _warn(f"ref #{idx}: {host} failed after {max_attempts} attempts ({e}); trying the next host")
                        failures.append(f"{host}: {e}")
                        break
                    backoff = 2 + attempt * 3  # 2s, 5s
                    _warn(f"ref #{idx}: {host} attempt {attempt + 1} failed ({e}); retrying in {backoff}s")
                    await asyncio.sleep(backoff)

        joined = "; ".join(failures)
        _err(f"ref #{idx}: every reference host failed ({joined})")
        raise ValueError(
            f"Could not host reference image #{idx} on any of {', '.join(REF_HOST_ORDER)} ({joined}). "
            "PiAPI fetches reference images by URL, so at least one of these hosts has to be "
            "reachable from the machine running ComfyUI. A refused connection almost always means "
            "your network, ISP or region is blocking them rather than the host being down: check "
            "whether https://tmpfiles.org opens in a browser on that machine, then try a VPN or a "
            "different DNS resolver."
        )

    async def create_task(self, body: dict, api_key: str, session: aiohttp.ClientSession) -> str:
        """POST the task to PiAPI, return the task_id."""
        headers = {"X-API-Key": api_key, "Content-Type": "application/json"}
        _log(f"submitting task: model={body.get('model')} task_type={body.get('task_type')}")
        async with session.post(f"{PIAPI_BASE}/api/v1/task", json=body, headers=headers) as resp:
            json = await resp.json(content_type=None)
            code = json.get("code")
            if resp.status >= 400 or (code is not None and code != 200):
                msg = self._piapi_message(json, f"PiAPI create task failed ({resp.status})")
                _err(f"create task failed (HTTP {resp.status}, code {code}): {msg}")
                raise ValueError(msg)
            task_id = (json.get("data") or {}).get("task_id")
            if not task_id:
                _err("create task returned no task_id")
                raise ValueError("PiAPI create task: no task_id in response")
            _log(f"task created: {task_id}")
            return task_id

    async def poll_task(self, task_id: str, api_key: str, session: aiohttp.ClientSession) -> dict:
        """Poll until the task completes; return its output payload. Raise on failure/timeout."""
        headers = {"X-API-Key": api_key}
        started = asyncio.get_event_loop().time()
        deadline = started + self.POLL_TIMEOUT
        tick = 0
        while True:
            tick += 1
            async with session.get(f"{PIAPI_BASE}/api/v1/task/{task_id}", headers=headers) as resp:
                json = await resp.json(content_type=None)
                code = json.get("code")
                if resp.status >= 400 or (code is not None and code != 200):
                    msg = self._piapi_message(json, f"PiAPI get task failed ({resp.status})")
                    _err(f"poll failed for {task_id} (HTTP {resp.status}, code {code}): {msg}")
                    raise ValueError(msg)
            data = json.get("data") or {}
            status = str(data.get("status", "")).lower()
            elapsed = asyncio.get_event_loop().time() - started
            _log(f"poll #{tick} {task_id}: status={status or 'unknown'} (t+{elapsed:.0f}s)")
            if status == "completed":
                _log(f"task {task_id}: completed in {elapsed:.0f}s")
                return data.get("output") or {}
            if status == "failed":
                err = data.get("error") or {}
                msg = err.get("message") or err.get("raw_message") if isinstance(err, dict) else err
                _err(f"task {task_id} failed: {msg or 'unknown error'}")
                raise ValueError(f"PiAPI task failed: {msg or 'unknown error'}")
            if asyncio.get_event_loop().time() >= deadline:
                _err(f"task {task_id} timed out after {self.POLL_TIMEOUT}s (last status={status})")
                raise TimeoutError(f"PiAPI task {task_id} not done after {self.POLL_TIMEOUT}s")
            await asyncio.sleep(self.POLL_INTERVAL)

    @staticmethod
    def _piapi_message(json: dict, fallback: str) -> str:
        data = json.get("data") if isinstance(json, dict) else None
        err = (data or {}).get("error") if isinstance(data, dict) else None
        if isinstance(err, dict) and err.get("message"):
            return err["message"]
        top = json.get("error") if isinstance(json, dict) else None
        if isinstance(top, dict) and top.get("message"):
            return top["message"]
        msg = json.get("message") if isinstance(json, dict) else None
        if isinstance(msg, str) and msg != "success":
            return msg
        return fallback

    def pil_to_tensor(self, img: Image.Image) -> torch.Tensor:
        """Convert PIL Image to a ComfyUI IMAGE tensor: float32 [B, H, W, C], range 0-1."""
        # ComfyUI IMAGE tensors are HWC (not CHW) — no transpose.
        img_array = np.array(img).astype(np.float32) / 255.0
        return torch.from_numpy(img_array)[None,]

    async def process_async(
        self,
        images: list,
        prompt: str,
        piapi_api_key: str,
        size: str,
        aspect_ratio: str,
    ) -> torch.Tensor:
        """Async processing function."""
        if not piapi_api_key:
            _err("aborting: PiAPI API key is required")
            raise ValueError("PiAPI API key is required")
        if not prompt:
            _err("aborting: prompt is required")
            raise ValueError("Prompt is required")
        if not images:
            _err("aborting: at least one reference image is required")
            raise ValueError("At least one reference image is required")

        started = time.monotonic()
        preview = prompt.replace("\n", " ")[:80]
        _log(f"generation start: {len(images)} ref(s), size={size}, aspect={aspect_ratio}, prompt=\"{preview}\"")

        try:
            # Convert reference tensors to bytes
            refs = [self.tensor_to_bytes(img) for img in images]

            async with aiohttp.ClientSession() as session:
                # Host references at public URLs for PiAPI to fetch
                _log(f"hosting {len(refs)} reference(s) on {REF_HOST_ORDER[0]} (fallback: {', '.join(REF_HOST_ORDER[1:])})")
                image_urls = await asyncio.gather(
                    *(self.upload_ref_with_retry(b, session, idx=i + 1) for i, b in enumerate(refs))
                )

                # Submit + poll the Seedream 5 Pro task
                body = build_task_body(prompt, list(image_urls), size, aspect_ratio)
                task_id = await self.create_task(body, piapi_api_key, session)
                output = await self.poll_task(task_id, piapi_api_key, session)

                urls = extract_image_urls(output)
                if not urls:
                    _err(f"no images in task output: {output}")
                    raise ValueError("No images returned from PiAPI Seedream 5 Pro")
                _log(f"downloading result: {urls[0]}")

                async with session.get(urls[0]) as resp:
                    if resp.status != 200:
                        _err(f"result download failed: HTTP {resp.status}")
                        raise ValueError(f"Failed to download image: HTTP {resp.status}")
                    image_bytes = await resp.read()

            img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
            _log(f"done in {time.monotonic() - started:.0f}s: {img.width}x{img.height} image returned")
            return self.pil_to_tensor(img)
        except Exception as e:
            _err(f"generation failed after {time.monotonic() - started:.0f}s: {e}")
            raise

    def execute(
        self,
        inputcount: int,
        image_1: torch.Tensor,
        prompt: str,
        piapi_api_key: str,
        size: str,
        aspect_ratio: str,
        **kwargs,
    ) -> Tuple[torch.Tensor]:
        """Execute the node (synchronous wrapper for async processing)."""
        # Gather image_1..image_inputcount (dynamic slots arrive in kwargs). Skip
        # unconnected slots; cap at the model's 10-reference limit.
        images = [image_1]
        for i in range(2, min(inputcount, MAX_REFS) + 1):
            img = kwargs.get(f"image_{i}")
            if img is not None:
                images.append(img)
        _log(f"execute: inputcount={inputcount}, {len(images)} connected reference(s)")

        args = (images, prompt, piapi_api_key, size, aspect_ratio)
        # Handle event loop - check if one exists
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                # If loop is running, run in a fresh loop on another thread
                with concurrent.futures.ThreadPoolExecutor() as executor:
                    future = executor.submit(asyncio.run, self.process_async(*args))
                    result = future.result()
            else:
                result = loop.run_until_complete(self.process_async(*args))
        except RuntimeError:
            result = asyncio.run(self.process_async(*args))

        return (result,)


# Node export
NODE_CLASS_MAPPINGS = {
    "NxdifyNode": NxdifyNode
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "NxdifyNode": "Seedream 5 Pro - Nxdify by HearmemanAI"
}


if __name__ == "__main__":
    # ponytail: self-check for the two pure functions that carry the API contract.
    b = build_task_body("hi", ["u1", "u2"], "2K", "16:9")
    assert b["model"] == "seedream"
    assert b["task_type"] == "seedream-5-pro-less-restriction"
    assert b["input"]["image_urls"] == ["u1", "u2"]
    assert b["input"]["size"] == "2K" and b["input"]["aspect_ratio"] == "16:9"

    assert extract_image_urls({"image_urls": ["a", "b"]}) == ["a", "b"]
    assert extract_image_urls({"images": [{"url": "a"}, {"nope": 1}]}) == ["a"]
    assert extract_image_urls({}) == []
    assert extract_image_urls(None) == []
    print("ok")
