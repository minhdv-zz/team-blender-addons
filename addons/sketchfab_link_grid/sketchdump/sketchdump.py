#!/usr/bin/env python3
"""sketchDump — cross-platform (Linux / macOS / Windows) Sketchfab downloader.

This is a native re-implementation of the original Windows-only ``sketchDump.exe``
pipeline.  It keeps the same folder layout and the same third-party tools:

  * ``binzDecrypt.exe``  — decodes the ``*.binz`` streams (runs through Wine on
    Linux/macOS; on Windows it is executed directly).
  * ``osgConv/osgconv.exe`` — OSGJS -> glTF / FBX (also through Wine).
  * texture unscrambling  — re-implemented in pure NumPy (``sdtools.textures``)
    so the OpenGL/GLUT ``Rennervate.exe`` is no longer needed.
  * ``gltf2blend.exe``    — replaced by a direct Blender invocation
    (``sdtools.blender``), using ``[Paths] blender_location`` or ``blender``
    from ``PATH``.

Usage
-----
    python3 sketchdump.py                       # interactive
    python3 sketchdump.py <url> [<url> ...]     # one or more models
    python3 sketchdump.py -f urls.txt           # one URL per line

Configuration lives in ``config.ini`` (same keys as the original, plus a few
optional ones).  Command line flags override the ``[Questions]`` section.
"""

from __future__ import annotations

import argparse
import configparser
import html as html_lib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit, unquote

from PIL import Image

try:  # package-relative when imported, absolute when executed as a script
    from sdtools import textures as tex
    from sdtools import blender as blender_tool
except ImportError:  # pragma: no cover - script mode
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from sdtools import textures as tex
    from sdtools import blender as blender_tool

__version__ = "2.0-linux"

MODEL_INFO_URL = "https://sketchfab.com/i/models/{uid}"
TEXTURES_URL = "https://sketchfab.com/i/models/{uid}/textures"
EMBED_URL = "https://sketchfab.com/models/{uid}/embed"

MAIN_BINZ_FILES = ("file.binz", "model_file.binz", "model_file_wireframe.binz")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/58.0.3029.110 Safari/537.3"
)

BANNER = """
 Credits:
 - Rennervate / Sketchdump: @tracerx:matrix.org
 - binzdecrypt: @revetix:matrix.org
 - Plugins: -marin-
"""


class DownloadError(Exception):
    """Raised for expected, user-facing download problems."""


# ---------------------------------------------------------------------------
# Configuration & helpers
# ---------------------------------------------------------------------------

def load_config(path: str | Path) -> dict:
    parser = configparser.ConfigParser(interpolation=None)
    if not parser.read(str(path), encoding="utf-8"):
        raise DownloadError(f"Cannot read configuration file: {path}")

    paths = parser["Paths"] if parser.has_section("Paths") else {}
    tools = parser["Tools"] if parser.has_section("Tools") else {}
    agent = parser["User-Agent"] if parser.has_section("User-Agent") else {}
    questions = parser["Questions"] if parser.has_section("Questions") else {}

    def get(section, key, default=""):
        try:
            return str(section.get(key, default)).strip()
        except Exception:
            return default

    return {
        "addon_folder": get(paths, "addon_folder", "./downloads"),
        "blender_location": get(paths, "blender_location", "").strip("'\""),
        "rennervate_exe": get(tools, "rennervate_exe", "tools/Rennervate/Rennervate.exe"),
        "osgconv_exe": get(tools, "osgconv_exe", "tools/OsgConv/osgconv.exe"),
        "gltf2blend_exe": get(tools, "gltf2blend_exe", "tools/gltf2blend/gltf2blend.exe"),
        "binz_decrypt_exe": get(tools, "binz_decrypt_exe", "tools/binzDecrypt/binzDecrypt.exe"),
        "wine": get(tools, "wine", "") or get(tools, "wine_exe", ""),
        "user_agent": get(agent, "user_agent", DEFAULT_USER_AGENT) or DEFAULT_USER_AGENT,
        "download_textures_question": get(questions, "download_textures_question", "yes"),
        "convert_to_gltf_question": get(questions, "convert_to_gltf_question", "yes"),
        "convert_to_fbx_question": get(questions, "convert_to_fbx_question", "yes"),
        "convert_to_blend_question": get(questions, "convert_to_blend_question", "no"),
        "auto_clean": get("Cleanup", "auto_clean", "yes"),
    }


class HttpClient:
    """Tiny urllib wrapper with retries and progress.

    ``requests`` is deliberately not used: CloudFront answers Python-requests
    clients with an empty ``HTTP 202`` (soft block) while plain urllib works.
    """

    RETRY_STATUS = (202, 429, 500, 502, 503, 504)

    def __init__(self, user_agent: str):
        self.user_agent = user_agent or DEFAULT_USER_AGENT

    def _request(self, url: str, timeout: int = 60):
        req = urllib.request.Request(
            url,
            headers={"User-Agent": self.user_agent, "Accept": "*/*"},
        )
        return urllib.request.urlopen(req, timeout=timeout)

    def get(self, url: str, timeout: int = 60, retries: int = 5) -> tuple[int, bytes]:
        """Return ``(status, body)``; 404 is returned, not raised."""
        delay = 2.0
        last_error = None
        for attempt in range(retries):
            try:
                with self._request(url, timeout) as resp:
                    if resp.status in self.RETRY_STATUS and attempt < retries - 1:
                        last_error = f"HTTP {resp.status}"
                    else:
                        return resp.status, resp.read()
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    return 404, b""
                if exc.code not in self.RETRY_STATUS:
                    raise DownloadError(f"HTTP {exc.code} for {url}") from exc
                last_error = f"HTTP {exc.code}"
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
            if attempt < retries - 1:
                time.sleep(delay)
                delay = min(delay * 2, 20.0)
        raise DownloadError(f"Cannot reach {url} ({last_error})")

    def get_bytes(self, url: str, timeout: int = 120) -> bytes:
        status, body = self.get(url, timeout=timeout)
        if status != 200:
            raise DownloadError(f"HTTP {status} for {url}")
        return body

    def get_json(self, url: str, timeout: int = 60):
        body = self.get_bytes(url, timeout=timeout)
        try:
            return json.loads(body.decode("utf-8"))
        except ValueError as exc:
            raise DownloadError(f"Invalid JSON from {url}") from exc

    def download(self, url: str, dest: Path, timeout: int = 180) -> bool:
        """Stream ``url`` to ``dest``.  Returns False on 404."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        last_error: object = None

        for attempt in range(3):
            try:
                with self._request(url, timeout) as resp:
                    if resp.status == 404:
                        return False
                    if resp.status in self.RETRY_STATUS and attempt < 2:
                        last_error = f"HTTP {resp.status}"
                    else:
                        total = int(resp.headers.get("Content-Length") or 0)
                        done = 0
                        last = -1
                        with open(tmp, "wb") as fh:
                            while True:
                                chunk = resp.read(262144)
                                if not chunk:
                                    break
                                fh.write(chunk)
                                done += len(chunk)
                                if total:
                                    pct = int(done * 100 / total)
                                    if pct // 10 != last // 10:
                                        print(f"\r   {dest.name}: {pct:3d}%  {human_size(done)}", end="", flush=True)
                                        last = pct
                        if total:
                            print(f"\r   {dest.name}: 100%  {human_size(done)}" + " " * 12)
                        else:
                            print(f"   {dest.name}: {human_size(done)}")
                        os.replace(tmp, dest)
                        return True
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    return False
                if exc.code not in self.RETRY_STATUS:
                    raise DownloadError(f"Failed to download {url}: HTTP {exc.code}") from exc
                last_error = f"HTTP {exc.code}"
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc

            if attempt < 2:
                time.sleep(2 * (attempt + 1))

        try:
            tmp.unlink()
        except OSError:
            pass
        raise DownloadError(f"Failed to download {url} ({last_error})")


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num) < 1024.0:
            return f"{num:3.1f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024.0
    return f"{num:.1f} TB"


def safe_name(name: str) -> str:
    name = name.replace("\\", "/").split("/")[-1]
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name or "texture"


def unique_path(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem, suffix = candidate.stem, candidate.suffix
    index = 1
    while True:
        candidate = directory / f"{stem}_{index}{suffix}"
        if not candidate.exists():
            return candidate
        index += 1


_UID_RE = re.compile(r"[0-9a-f]{32}", re.IGNORECASE)


def parse_url(raw: str) -> tuple[str, str | None]:
    """Return ``(uid, slug_or_None)`` for any Sketchfab model link."""
    text = (raw or "").strip().strip("'\"")
    if not text:
        raise DownloadError("Empty URL")

    if _UID_RE.fullmatch(text):
        return text.lower(), None

    parts = urlsplit(text)
    segments = [unquote(p) for p in parts.path.split("/") if p]
    for segment in reversed(segments):
        if _UID_RE.fullmatch(segment):
            return segment.lower(), None
        match = _UID_RE.search(segment)
        if match and match.end() == len(segment):
            slug = segment[: match.start()].rstrip("-") or None
            return match.group(0).lower(), slug
    raise DownloadError(f"Not a Sketchfab model URL: {raw}")


def slugify(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9._-]+", "-", (name or "").strip()).strip("-._")
    return s or "model"


def _is_pe(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(2) == b"MZ"
    except OSError:
        return False


def find_wine(config: dict, explicit: str | None = None) -> str | None:
    for value in (explicit, config.get("wine"), os.environ.get("SD_WINE")):
        if value:
            found = shutil.which(value) if not os.path.isabs(value) else value
            if found and os.path.exists(found):
                return found
    return shutil.which("wine") or shutil.which("wine64")

# ---------------------------------------------------------------------------
# External tool runner (native binaries or Windows .exe through Wine)
# ---------------------------------------------------------------------------

class ToolRunner:
    def __init__(self, config: dict, wine: str | None = None, verbose: bool = False):
        self.config = config
        self.wine_arg = wine
        self.verbose = verbose
        self._wine: str | None = None

    def resolve(self, value: str) -> Path:
        p = Path(os.path.expanduser(os.path.expandvars(value)))
        if not p.is_absolute():
            p = Path.cwd() / p
        return p.resolve()

    @property
    def wine(self) -> str | None:
        if self._wine is None:
            self._wine = find_wine(self.config, self.wine_arg) or ""
        return self._wine or None

    def command(self, tool: Path, args, cwd: Path | str | None = None,
                wine_paths: bool = False) -> list[str]:
        args = [str(a) for a in args]
        if os.name != "nt" and _is_pe(tool):
            wine = self.wine
            if not wine:
                raise DownloadError(
                    f"'{tool.name}' is a Windows executable and Wine is not installed.\n"
                    "  Install it with:  sudo apt install wine64   (Debian/Ubuntu)\n"
                    "  or point [Tools] wine = /path/to/wine in config.ini"
                )
            if wine_paths:
                base = Path(cwd).resolve() if cwd else Path.cwd().resolve()
                args = [self._wine_path(a, base) for a in args]
            return [wine, str(tool), *args]
        return [str(tool), *args]

    @staticmethod
    def _wine_path(value: str, base: Path) -> str:
        """Give Wine a path it understands.

        Relative paths are safest (they follow the process' cwd, which Wine
        maps correctly); anything outside cwd is exposed on Wine's ``Z:``
        drive, which maps to the filesystem root.
        """
        try:
            path = Path(value)
            if not path.is_absolute():
                path = (base / path)
            resolved = path.resolve()
            try:
                return str(resolved.relative_to(base))
            except ValueError:
                return "Z:" + str(resolved).replace("/", "\\")
        except (OSError, ValueError):
            return value

    def run(self, tool: Path, args, cwd: Path | str | None = None,
            check: bool = True, timeout: int | None = 900,
            wine_paths: bool = False) -> subprocess.CompletedProcess:
        if not tool.exists():
            raise DownloadError(f"Tool not found: {tool}")

        env = dict(os.environ)
        env.setdefault("WINEDEBUG", "-all")
        env.setdefault("WINEDLLOVERRIDES", "mscoree,mshtml=")

        cmd = self.command(tool, args, cwd=cwd, wine_paths=wine_paths)
        if self.verbose:
            print("   $", " ".join(cmd))

        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=(os.name != "nt"),
        )
        try:
            output, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Kill the whole Wine process group, otherwise wine's crash dialog
            # (winedbg) would keep the terminal busy forever.
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.communicate()
            raise DownloadError(f"{tool.name} timed out after {timeout}s")

        result = subprocess.CompletedProcess(cmd, proc.returncode, output, "")
        if check and proc.returncode != 0:
            tail = "\n".join((output or "").splitlines()[-15:])
            raise DownloadError(f"{tool.name} failed (exit {proc.returncode}):\n{tail}")
        return result


# ---------------------------------------------------------------------------
# Downloader
# ---------------------------------------------------------------------------

class SketchfabDownloader:
    def __init__(self, config: dict, options: argparse.Namespace):
        self.cfg = config
        self.opt = options
        self.client = HttpClient(config["user_agent"])
        # Absolute on purpose: the Windows tools run with their own cwd, so any
        # relative path (e.g. the default "./downloads") would resolve wrongly.
        self.addon_folder = Path(os.path.expanduser(config["addon_folder"])).resolve()
        self.runner = ToolRunner(config, wine=options.wine, verbose=options.verbose)

        self.model_id: str = ""
        self.model_name: str = ""
        self.model_path: Path = Path(".")
        self.model_info: dict = {}
        self.file_url_prefix: str = ""
        self._embed_html: str | None = None
        self.outputs: dict[str, str] = {}

    # -- HTTP ---------------------------------------------------------------
    def download(self, url: str, dest: Path) -> bool:
        """Download ``url`` to ``dest``.  Returns False on a 404."""
        return self.client.download(url, dest)

    # -- model metadata -----------------------------------------------------
    def fetch_model_info(self, uid: str) -> dict:
        try:
            status, body = self.client.get(MODEL_INFO_URL.format(uid=uid))
        except DownloadError:
            raise
        if status == 202:
            raise DownloadError(
                "Sketchfab is temporarily rate limiting this connection (HTTP 202).\n"
                "  Wait a minute and try again."
            )
        if status != 200:
            raise DownloadError(
                f"Cannot get model data (HTTP {status}) for {uid}.\n"
                "  The model may be private, deleted or not downloadable."
            )
        try:
            return json.loads(body.decode("utf-8"))
        except ValueError as exc:
            raise DownloadError("Sketchfab returned invalid model data") from exc

    def parse_url(self, url: str) -> None:
        uid, slug = parse_url(url)
        info = self.fetch_model_info(uid)
        files = info.get("files") or []
        if not files:
            raise DownloadError(
                "This model has no downloadable files (it is probably not marked "
                "as downloadable on Sketchfab)."
            )

        self.model_id = uid
        self.model_info = info
        name = (slug or "").strip()
        # Sketchfab uses "none" as the slug for models without a custom URL;
        # fall back to the real model name so folders never collide.
        if name.lower() in ("", "none"):
            name = slugify(info.get("name") or info.get("uid") or uid).lower()
        # Keep the same folder naming as the original app: the URL slug.
        self.model_name = safe_name(name)
        self.model_path = self.addon_folder / self.model_name

    # -- download steps -----------------------------------------------------
    def write_model_info(self) -> None:
        path = self.model_path / "model_info.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(self.model_info, fh, indent=2, ensure_ascii=False)

    def download_model_data(self) -> None:
        file_info = self.model_info["files"][0]
        self.file_url_prefix = file_info["osgjsUrl"].rsplit("/", 1)[0]

        for name in MAIN_BINZ_FILES:
            if name == "model_file_wireframe.binz" and str(file_info.get("wireframeSize", "0")) in ("0", "0.0"):
                continue
            url = f"{self.file_url_prefix}/{name}"
            ok = self.download(url, self.model_path / name)
            if not ok:
                print(f"   ({name} not available, skipped)")

        thumbs = (self.model_info.get("thumbnails") or {}).get("images") or []
        if thumbs:
            best = max(thumbs, key=lambda i: i.get("size") or 0)
            try:
                self.download(best["url"], self.model_path / "thumbnail.jpeg")
            except DownloadError as exc:
                print(f"   (thumbnail: {exc})")

    def download_textures(self) -> None:
        try:
            status, body = self.client.get(TEXTURES_URL.format(uid=self.model_id))
        except DownloadError as exc:
            print(f"   (textures unavailable: {exc})")
            return
        if status == 404:
            print("   (no textures endpoint for this model)")
            return
        if status != 200:
            print(f"   (textures unavailable: HTTP {status})")
            return

        try:
            info = json.loads(body.decode("utf-8"))
        except ValueError:
            print("   (textures: invalid JSON)")
            return

        results = info.get("results") or []
        with open(self.model_path / "texture_info.json", "w", encoding="utf-8") as fh:
            json.dump(info, fh, indent=2, ensure_ascii=False)

        print(f"Textures: {len(results)}")
        if not results:
            return

        out_dir = self.model_path / "textures"
        # Regenerate the folder from scratch so re-runs stay clean and the
        # glTF always points at the freshly unscrambled files.
        if out_dir.is_dir():
            for stale in out_dir.iterdir():
                if stale.is_file():
                    try:
                        stale.unlink()
                    except OSError:
                        pass
        out_dir.mkdir(parents=True, exist_ok=True)
        used_names: set[str] = set()

        for texture in results:
            name = safe_name(texture.get("name") or texture.get("uid") or "texture")
            images = texture.get("images") or []
            if not images:
                continue
            best = max(
                images,
                key=lambda i: ((i.get("width") or 0) * (i.get("height") or 0), i.get("size") or 0),
            )

            stem = Path(name).stem or "texture"
            if stem in used_names:
                dest = unique_path(out_dir, f"{stem}.png")
            else:
                dest = out_dir / f"{stem}.png"
            used_names.add(dest.stem)
            try:
                data = self.client.get_bytes(best["url"], timeout=120)
                img = Image.open(BytesIO(data))
                if best.get("pk") is not None:
                    img = tex.unscramble_image(img, int(best["pk"]))
                else:
                    img = img.convert("RGBA")
                img.save(dest, format="PNG", compress_level=6)
                state = "unscrambled" if best.get("pk") is not None else "saved"
                print(f"   {dest.name}: {img.width}x{img.height} {state}")
            except Exception as exc:  # keep going with the other textures
                print(f"   {name}: failed ({exc})")

    def write_viewer_info(self) -> None:
        """Write ``viewer_info.json`` (viewer metadata used by osgConv).

        osgConv's OSGJS plugin needs this file to resolve textures and, without
        it, exports a model without any texture references.  The data is the
        ``/i/models/<uid>`` object embedded in the model's embed page.
        """
        info = None
        page = self.fetch_embed_html()
        if page:
            match = re.search(r'js-dom-data-prefetched-data"><!--(.*?)--></div>', page, re.S)
            if match:
                try:
                    prefetched = json.loads(html_lib.unescape(match.group(1)))
                except ValueError:
                    prefetched = {}
                wanted = f"/models/{self.model_id}"
                for key, value in prefetched.items():
                    if (
                        isinstance(value, dict)
                        and "uid" in value
                        and key.split("?")[0].rstrip("/").endswith(wanted)
                    ):
                        info = value
                        break
        if info is None:
            info = self.model_info
        with open(self.model_path / "viewer_info.json", "w", encoding="utf-8") as fh:
            json.dump(info, fh, indent=2, ensure_ascii=False)

    def fetch_embed_html(self) -> str:
        if self._embed_html is None:
            try:
                status, body = self.client.get(EMBED_URL.format(uid=self.model_id))
                self._embed_html = body.decode("utf-8", errors="replace") if status == 200 else ""
            except DownloadError:
                self._embed_html = ""
        return self._embed_html or ""

    def download_animations(self) -> None:
        html = self.fetch_embed_html()
        if not html:
            return
        urls = re.findall(r"https://media\.sketchfab\.com/models/[^\s\"'<>]+?\.bin\.gz", html)
        urls = list(dict.fromkeys(urls))
        if not urls:
            return

        print(f"Animations: {len(urls)}")
        anim_dir = self.model_path / "animations"
        anim_dir.mkdir(parents=True, exist_ok=True)
        for url in urls:
            filename = safe_name(unquote(url.rsplit("/", 1)[-1]))
            try:
                self.download(url, anim_dir / filename)
            except DownloadError as exc:
                print(f"   animation failed: {exc}")

    # -- decryption ---------------------------------------------------------
    def _static_key_candidates(self) -> list[str]:
        """40-hex viewer keys, best candidate first."""
        candidates: list[str] = []

        tool_dir = self.runner.resolve(self.cfg["binz_decrypt_exe"]).parent
        cached = tool_dir / "key2.txt"
        if cached.is_file():
            text = cached.read_text(errors="ignore").strip()
            if re.fullmatch(r"[0-9a-fA-F]{40}", text):
                candidates.append(text)

        html = self.fetch_embed_html()
        scripts = re.findall(r'(?<=src=").*?\.js(?=")', html) or re.findall(
            r'<script[^>]+src="([^"]+)"', html
        )
        scripts = [s for s in scripts if s]
        scripts = [("https:" + s if s.startswith("//") else s) for s in scripts]

        found: list[tuple[int, str]] = []
        for url in dict.fromkeys(scripts):
            try:
                status, body = self.client.get(url, timeout=60, retries=2)
            except DownloadError:
                continue
            if status != 200:
                continue
            # The viewer key lives in a small bootstrap script; large bundles
            # contain unrelated hashes (and are slow to download).
            if len(body) > 400_000:
                continue
            text = body.decode("utf-8", errors="replace")
            for match in re.findall(r"[0-9a-f]{40}", text):
                found.append((len(body), match))
            if len(found) >= 6:
                break

        seen = set(candidates)
        for _size, key in sorted(found):
            if key not in seen:
                seen.add(key)
                candidates.append(key)
        return candidates[:16]

    @staticmethod
    def _is_json(path: Path) -> bool:
        try:
            with open(path, "rb") as fh:
                return fh.read(64).lstrip().startswith(b"{")
        except OSError:
            return False

    def _binz_output(self, stem: str) -> Path | None:
        for suffix in (".osgjs", ".bin", ".bin.gz"):
            path = self.model_path / f"{stem}{suffix}"
            if path.is_file() and path.stat().st_size > 0:
                return path
        return None

    def run_binz_decrypt(self) -> dict[str, str]:
        tool = self.runner.resolve(self.cfg["binz_decrypt_exe"])
        if not tool.exists():
            raise DownloadError(f"binzDecrypt not found: {tool}")

        sources = [n for n in MAIN_BINZ_FILES if (self.model_path / n).is_file()]
        if not sources:
            raise DownloadError("Nothing to decrypt: no .binz files were downloaded")

        key_file = self.model_path / "key.txt"
        key = self._model_key()
        if not key:
            raise DownloadError("The model metadata does not contain a decryption key")
        key_file.write_text(key, encoding="utf-8")

        candidates = self._static_key_candidates()
        if not candidates:
            raise DownloadError("Could not find the Sketchfab viewer key (key2)")

        # The tool looks for key2.txt next to itself; fall back to a private
        # working copy when the tools folder is read-only (e.g. system install).
        work_dir = tool.parent
        probe = work_dir / ".write-test"
        try:
            probe.write_text("x")
            probe.unlink()
        except OSError:
            work_dir = self.model_path / ".binzwork"
            work_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tool, work_dir / tool.name)
            tool = work_dir / tool.name

        mappings: dict[str, str] = {}

        def attempt_decrypt(binz_name: str, candidate: str) -> Path | None:
            """Run the tool once and return a plausible output file."""
            source = self.model_path / binz_name
            stem = source.stem
            # The tool appends to an existing output, so start clean each time.
            for suffix in (".osgjs", ".bin", ".bin.gz"):
                stale = self.model_path / f"{stem}{suffix}"
                if stale.exists():
                    stale.unlink()
            (work_dir / "key2.txt").write_text(candidate, encoding="utf-8")
            self.runner.run(tool, [key_file, source], cwd=work_dir, check=False)
            output = self._binz_output(stem)
            if output is None:
                return None
            if binz_name == "file.binz" and not self._is_json(output):
                return None
            return output

        # Phase 1: find the working viewer key using file.binz (its output is
        # JSON, which is easy to validate).  Trying to "validate" the binary
        # streams is unreliable: a wrong key still writes a wrong-sized file.
        working_key: str | None = None
        if "file.binz" in sources:
            for attempt, candidate in enumerate(candidates, 1):
                print(f"   decrypting file.binz (key attempt {attempt})")
                output = attempt_decrypt("file.binz", candidate)
                if output is not None:
                    working_key = candidate
                    mappings["file.binz"] = output.name
                    print(f"   file.binz -> {output.name} ({human_size(output.stat().st_size)})")
                    break
            if working_key is None:
                raise DownloadError(
                    "Could not decrypt file.binz: every viewer key candidate failed.\n"
                    "  Try again later (Sketchfab rotates the key) or set key2 manually in "
                    f"{work_dir / 'key2.txt'}."
                )

        # Phase 2: decrypt the remaining streams with the key that just worked.
        for binz_name in sources:
            if binz_name in mappings:
                continue
            source = self.model_path / binz_name
            output = None

            if working_key is not None:
                print(f"   decrypting {binz_name}")
                output = attempt_decrypt(binz_name, working_key)
                if output is not None and output.stat().st_size == source.stat().st_size:
                    output = None  # unchanged copy -> key did not apply

            if output is None:
                for attempt, candidate in enumerate(candidates, 1):
                    print(f"   decrypting {binz_name} (key attempt {attempt})")
                    output = attempt_decrypt(binz_name, candidate)
                    if output is not None and output.stat().st_size != source.stat().st_size:
                        working_key = candidate
                        break
                    output = None

            if output is None:
                raise DownloadError(
                    f"Could not decrypt {binz_name}.\n"
                    "  Try again later (Sketchfab rotates the key) or set key2 manually in "
                    f"{work_dir / 'key2.txt'}."
                )
            mappings[binz_name] = output.name
            print(f"   {binz_name} -> {output.name} ({human_size(output.stat().st_size)})")

        # Point file.osgjs at the decrypted payloads.
        osgjs = self.model_path / "file.osgjs"
        if osgjs.is_file():
            content = osgjs.read_text(encoding="utf-8", errors="replace")
            for old, new in mappings.items():
                content = content.replace(f'"{old}"', f'"{new}"')
            osgjs.write_text(content, encoding="utf-8")

        # Cleanup secrets / archives, like the original tool.
        for pattern in ("key.txt", "key2.txt", "animations.txt", "*.binz", "*.osgjss"):
            for path in self.model_path.glob(pattern):
                try:
                    path.unlink()
                except OSError:
                    pass
        for path in (work_dir / "key2.txt",):
            try:
                path.unlink()
            except OSError:
                pass
        return mappings

    def _model_key(self) -> str | None:
        try:
            files = self.model_info["files"]
            protection = files[0]["p"]
            entry = protection[0] if isinstance(protection, list) else protection
            key = entry.get("b")
            return key or None
        except (KeyError, IndexError, TypeError, AttributeError):
            return None

    # -- conversion ---------------------------------------------------------
    def convert(self, extension: str) -> Path:
        tool = self.runner.resolve(self.cfg["osgconv_exe"])
        source = self.model_path / "file.osgjs"
        if not source.is_file():
            raise DownloadError("file.osgjs is missing; cannot convert the model")

        # Sketchfab shares meshes by reference (wheels, saddles...); osgconv drops those -> expand first
        try:
            from sdtools import osgjs as osgjs_tool
            expanded = self.model_path / "file_expanded.osgjs"
            n_ref = osgjs_tool.expand_references(source, expanded)
            if n_ref and expanded.is_file():
                print(f"   expanded {n_ref} shared part(s) (wheels/instances) so none go missing")
                source = expanded
        except Exception as exc:   # never block the conversion
            print(f"   (could not expand shared parts: {exc})")

        output = self.model_path / f"{self.model_name}{extension}"
        if output.exists():
            output.unlink()

        print(f"Converting to {extension} ...")
        proc = self.runner.run(tool, [source, output], cwd=self.model_path,
                               check=False, wine_paths=True, timeout=7200)
        if not output.exists() or output.stat().st_size == 0:
            tail = "\n".join((proc.stdout or "").splitlines()[-12:])
            raise DownloadError(f"osgconv could not write {output.name}\n{tail}")
        if extension == ".gltf":
            try:
                from sdtools import osgjs as osgjs_tool
                baked = osgjs_tool.bake_default_pose(source, output)       # rigs -> default pose, no skeleton/animation
                if baked:
                    print(f"   baked the default pose of {baked} rigged mesh(es); skeleton and animation removed")
                    (self.model_path / "model_hint.json").write_text('{"rigged": true}', encoding="utf-8")
                fixed, total = osgjs_tool.fix_gltf_transforms(source, output)
                if fixed:
                    print(f"   corrected {fixed} of {total} part transform(s) that osgconv converted wrongly")
                want = osgjs_tool.count_expected_parts(source)
                got = osgjs_tool.count_gltf_parts(output)
                if got < want:
                    print(f"   WARNING: only {got} of {want} parts reached the glTF - the model may be missing pieces")
                else:
                    print(f"   all {got} part(s) present")
            except Exception as exc:
                print(f"   (could not verify part transforms: {exc})")
        print(f"   {output.name} ({human_size(output.stat().st_size)})")
        return output

    def gltf_to_blend(self, gltf: Path) -> Path:
        blender = blender_tool.find_blender(self.cfg, self.opt.blender)
        if not blender:
            raise DownloadError(
                "Blender was not found. Set [Paths] blender_location in config.ini, "
                "pass --blender /path/to/blender, or add Blender to PATH."
            )
        print(f"Converting to .blend with {blender} ...")
        path = blender_tool.gltf_to_blend(gltf, blender)
        print(f"   {Path(path).name} ({human_size(Path(path).stat().st_size)})")
        return Path(path)

    # -- top level ----------------------------------------------------------
    def download_model(self, url: str, download_textures: bool = True) -> None:
        self.parse_url(url)
        print(f"\nDownloading {self.model_name}")
        self.write_model_info()

        self.download_model_data()
        if download_textures:
            self.download_textures()
        self.download_animations()
        self.run_binz_decrypt()
        self.write_viewer_info()

        conversion_errors: list[str] = []
        if self.opt.gltf:
            try:
                self.outputs["gltf"] = str(self.convert(".gltf"))
            except DownloadError as exc:
                conversion_errors.append(f"glTF export failed: {exc}")
                print(f"   glTF export failed: {exc}")

        if self.opt.fbx:
            try:
                self.outputs["fbx"] = str(self.convert(".fbx"))
            except DownloadError as exc:
                conversion_errors.append(f"FBX export failed: {exc}")
                print(f"   FBX export failed: {exc}")

        gltf = self.outputs.get("gltf")
        blender = blender_tool.find_blender(self.cfg, self.opt.blender)
        if gltf and blender and self.cfg.get("auto_clean", "yes").lower() == "yes":
            try:
                print("Cleaning mesh (loose wireframe edges, materials) with Blender ...")
                res = blender_tool.clean_model(gltf, blender, self.outputs.get("fbx"), bool(self.opt.blend))
                if res.get("blend"):
                    self.outputs["blend"] = res["blend"]
                print("   cleaned; raw osgconv files kept in raw/")
            except Exception as exc:
                conversion_errors.append(f"clean-up failed: {exc}")
                print(f"   clean-up skipped: {exc}")
        if self.opt.blend and "blend" not in self.outputs:
            if not gltf:
                print("   (.blend skipped: no glTF was produced)")
            else:
                try:
                    self.outputs["blend"] = str(self.gltf_to_blend(Path(gltf)))
                except Exception as exc:
                    conversion_errors.append(f".blend export failed: {exc}")
                    print(f"   .blend export skipped: {exc}")

        # Tidy up leftovers from the Windows pipeline.
        for pattern in ("*.jsons", "*.osgjss"):
            for path in self.model_path.glob(pattern):
                try:
                    path.unlink()
                except OSError:
                    pass

        if getattr(self.opt, "strict_outputs", False) and conversion_errors:
            raise DownloadError("Requested output files were not created:\n" + "\n".join(conversion_errors))

        if self.outputs:
            print("Done:")
            for kind, path in self.outputs.items():
                print(f"   {kind:5s} -> {path}")
        else:
            print(f"Done: {self.model_path}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="sketchdump.py",
        description="Download Sketchfab models and convert them to glTF / FBX / .blend.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("urls", nargs="*", help="Sketchfab model URL(s) or 32-char model UID")
    p.add_argument("-f", "--file", help="text file with one URL per line")
    p.add_argument("-c", "--config", default="config.ini", help="configuration file (default: config.ini)")
    p.add_argument("-o", "--output", help="override [Paths] addon_folder")
    p.add_argument("--textures", dest="textures", action="store_true", default=None,
                   help="download and unscramble textures")
    p.add_argument("--no-textures", dest="textures", action="store_false",
                   help="skip textures")
    p.add_argument("--gltf", dest="gltf", action="store_true", default=None, help="convert to .gltf")
    p.add_argument("--no-gltf", dest="gltf", action="store_false", help="skip .gltf")
    p.add_argument("--fbx", dest="fbx", action="store_true", default=None, help="convert to .fbx")
    p.add_argument("--no-fbx", dest="fbx", action="store_false", help="skip .fbx")
    p.add_argument("--blend", dest="blend", action="store_true", default=None, help="convert to .blend")
    p.add_argument("--no-blend", dest="blend", action="store_false", help="skip .blend")
    p.add_argument("--blender", help="path to the Blender executable")
    p.add_argument("--wine", help="path to the Wine executable (for the Windows tools)")
    p.add_argument("--verbose", "-v", action="store_true", help="show external tool commands")
    p.add_argument("--version", action="version", version=f"sketchDump {__version__}")
    return p


def apply_defaults(args: argparse.Namespace, config: dict) -> None:
    if args.textures is None:
        args.textures = config["download_textures_question"].lower() == "yes"
    if args.gltf is None:
        args.gltf = config["convert_to_gltf_question"].lower() == "yes"
    if args.fbx is None:
        args.fbx = config["convert_to_fbx_question"].lower() == "yes"
    if args.blend is None:
        args.blend = config["convert_to_blend_question"].lower() == "yes"


def collect_urls(args: argparse.Namespace) -> list[str]:
    urls = list(args.urls)
    if args.file:
        path = Path(args.file).expanduser()
        if not path.is_file():
            raise DownloadError(f"File not found: {path}")
        urls.extend(line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    if not urls:
        try:
            raw = input("Enter Sketchfab URL or path to file: ").strip()
        except EOFError:
            return []
        if raw.lower().endswith(".txt"):
            path = Path(raw).expanduser()
            if path.is_file():
                urls.extend(line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
            else:
                raise DownloadError(f"File not found: {path}")
        elif raw:
            urls.append(raw)
    return urls


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = load_config(args.config)
    except DownloadError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.output:
        config["addon_folder"] = args.output
    apply_defaults(args, config)

    print(BANNER)
    print(f"sketchDump {__version__}  (Python {sys.version.split()[0]})")
    print(f"Output folder: {Path(config['addon_folder']).expanduser().resolve()}")

    try:
        urls = collect_urls(args)
    except DownloadError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if not urls:
        print("Nothing to do.")
        return 0

    downloader = SketchfabDownloader(config, args)
    failures = 0
    try:
        for raw in urls:
            try:
                downloader.outputs = {}
                downloader.download_model(raw, download_textures=args.textures)
            except KeyboardInterrupt:
                print("\nThe process was interrupted.")
                return 130
            except DownloadError as exc:
                failures += 1
                print(f"Error processing the request: {exc}", file=sys.stderr)
            except Exception:
                failures += 1
                print("An unexpected error occurred:", file=sys.stderr)
                traceback.print_exc()
    except KeyboardInterrupt:
        print("\nThe process was interrupted.")
        return 130

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
