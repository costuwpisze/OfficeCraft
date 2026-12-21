#!/usr/bin/env python3
"""Buduje aplikacje WebAssembly ze źródeł i wstawia je do katalogu witryny.

    python3 scripts/build_web.py --out site-out [--config tools.txt] --revs
    python3 scripts/build_web.py --out site-out [--config tools.txt] --build

Narzędzia z ``build=<przepis>`` w ``tools.txt`` nie mają gotowego ZIP-a w wydaniu
na GitHubie. Ten skrypt klonuje ich repozytorium, kompiluje WASM lokalnie (albo
w GitHub Actions) i kopiuje gotowy build do ``site-out/apps/<id>/``, dopisując
wpis do ``site-out/manifest.json``.

``--revs`` tylko sprawdza, jaki commit jest u źródła, i zapisuje plan w
``.build-plan.json`` (nic nie kompiluje). ``--build`` robi to samo i buduje
wyłącznie narzędzia, których commit albo wersja zmieniły się od ostatniego
wdrożenia.

Przepisy (wersje toolchainów odpowiadają workflow autora):

  sparrow-studio   JeroenGar/sparrow-studio, gałąź main, katalog web/
                   Node 24, stable + nightly-2026-08-30 (rust-src, wasm32),
                   wasm-pack 0.15.0; wynik: web/dist
  fieldcraft-web   bez kompilacji: kopia aplikacji, którą autor wdraża na
                   tangency-labs.github.io/fieldcraft/app/ (build 0.11.0+ nie
                   mieści się w 16 GB runnera GitHuba). Zmiana wykrywana po
                   odcisku index.html, wersja z Cargo.toml gałęzi main.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import hashlib
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import REPO_ROOT, parse_config, read_manifest  # noqa: E402

BUILD_ROOT = REPO_ROOT / ".build"
SRC_ROOT = BUILD_ROOT / "src"
TARGET_ROOT = BUILD_ROOT / "target"
PLAN_FILE = REPO_ROOT / ".build-plan.json"


RECIPES: Dict[str, Dict[str, Any]] = {
    "sparrow-studio": {
        "repo": "JeroenGar/sparrow-studio",
        "ref": "main",
        "kind": "branch",
        "dist": "web/dist",
        "version_file": "web/package.json",
        "page": "https://sparrowstudio.app/",
    },
    "fieldcraft-web": {
        "repo": "tangency-labs/fieldcraft",
        # main trzyma tylko wydany kod (patrz .github/workflows/pages.yml autora),
        # więc nowe wydanie trafia tu automatycznie, bez przypinania tagu.
        "ref": "main",
        "kind": "branch",
        "version_file": "Cargo.toml",
        "page": "https://tangency-labs.github.io/fieldcraft/",
        # Bez kompilacji: kopia aplikacji, którą autor buduje (16 vCPU, wasm-opt -Oz)
        # i wdraża przy każdym wydaniu. Od 0.11.0 build nie mieści się w 16 GB
        # darmowego runnera GitHuba. Pliki są pobierane i hostowane u nas.
        "mirror": "https://tangency-labs.github.io/fieldcraft/app/",
        "licenses": ["LICENSE-APACHE", "LICENSE-MIT", "ATTRIBUTION.md"],
    },
}


# ---------------------------------------------------------------- procesy


# Strażnik pamięci: gdy wolnej pamięci (RAM + swap) zostaje mniej niż tyle MB,
# kompilacja jest zabijana. Bez tego jądro/GitHub zabija całego runnera i przepada
# cały przebieg (także aktualizacje pozostałych narzędzi), a log urywa się bez śladu.
MEMORY_FLOOR_MB = int(os.environ.get("BUILD_MEMORY_FLOOR_MB", "800"))
DISK_FLOOR_MB = int(os.environ.get("BUILD_DISK_FLOOR_MB", "1500"))


def _free_memory_mb() -> Optional[int]:
    values: Dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, _, rest = line.partition(":")
            if key in ("MemAvailable", "SwapFree"):
                values[key] = int(rest.split()[0]) // 1024
    except (OSError, ValueError):
        return None
    if "MemAvailable" not in values:
        return None
    return values["MemAvailable"] + values.get("SwapFree", 0)


def _run(command: List[str], cwd: Path, env: Optional[Dict[str, str]] = None) -> None:
    """Uruchamia polecenie, pokazując je w logu; błąd przerywa budowę."""
    print("  $ " + " ".join(command), flush=True)
    process = subprocess.Popen(command, cwd=cwd, env=env, start_new_session=True)
    lowest_memory: Optional[int] = None
    reason = ""
    while True:
        try:
            returncode = process.wait(timeout=2)
            break
        except subprocess.TimeoutExpired:
            pass
        memory = _free_memory_mb()
        if memory is not None:
            lowest_memory = memory if lowest_memory is None else min(lowest_memory, memory)
        disk = shutil.disk_usage(cwd).free // (1024 * 1024)
        if memory is not None and memory < MEMORY_FLOOR_MB:
            reason = f"brak pamięci (wolne RAM+swap {memory} MB < {MEMORY_FLOOR_MB} MB)"
        elif disk < DISK_FLOOR_MB:
            reason = f"brak miejsca na dysku ({disk} MB < {DISK_FLOOR_MB} MB)"
        if reason:
            print(f"  ! {reason} - przerywam, zanim padnie cały runner", flush=True)
            try:
                os.killpg(process.pid, 9)
            except ProcessLookupError:
                pass
            process.wait()
            raise RuntimeError(f"{reason}: {' '.join(command)}")
    if lowest_memory is not None:
        print(f"  · najmniej wolnej pamięci (RAM+swap): {lowest_memory} MB", flush=True)
    if returncode != 0:
        raise RuntimeError(f"polecenie zakończone kodem {returncode}: {' '.join(command)}")


def _git(args: List[str], cwd: Optional[Path] = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise RuntimeError(detail[-1] if detail else f"git {' '.join(args)}")
    return result.stdout.strip()


def remote_sha(repo: str, ref: str, kind: str) -> str:
    """Commit na końcu gałęzi albo tagu (bez API GitHuba - bez limitu zapytań)."""
    refname = f"refs/heads/{ref}" if kind == "branch" else f"refs/tags/{ref}"
    output = _git(["ls-remote", f"https://github.com/{repo}.git", refname, f"{refname}^{{}}"])
    found: Dict[str, str] = {}
    for line in output.splitlines():
        sha, name = line.split("\t", 1)
        found[name] = sha
    # Tag może być obiektem annotated - interesuje nas commit, na który wskazuje.
    sha = found.get(f"{refname}^{{}}") or found.get(refname)
    if not sha:
        raise RuntimeError(f"nie znaleziono {refname} w {repo}")
    return sha


def clone(repo: str, ref: str, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"  · klonuję {repo} ({ref})", flush=True)
    _git(["clone", "--depth", "1", "--branch", ref, f"https://github.com/{repo}.git", str(dest)])


def read_version(source: Path, recipe: Dict[str, Any], ref: str) -> str:
    version_file = recipe.get("version_file")
    if version_file:
        path = source / version_file
        try:
            if version_file.endswith(".json"):
                data = json.loads(path.read_text(encoding="utf-8"))
                value = str(data.get("version") or "").strip()
                if value:
                    return value
            elif version_file.endswith(".toml"):
                # Cargo.toml: wersja siedzi w [workspace.package] albo [package].
                section = ""
                for line in path.read_text(encoding="utf-8").splitlines():
                    line = line.split("#", 1)[0].strip()
                    if line.startswith("["):
                        section = line.strip("[]").strip()
                        continue
                    found = re.match(r'version\s*=\s*"([^"]+)"', line)
                    if found and section in ("workspace.package", "package"):
                        return found.group(1)
        except (OSError, ValueError):
            pass
    return ref[1:] if ref.startswith("v") else ref


# ---------------------------------------------------------------- przepisy


def _build_sparrow(source: Path, target: Path) -> None:
    web = source / "web"
    environment = {**os.environ, "CARGO_TARGET_DIR": str(target)}
    _run(["npm", "ci"], cwd=web, env=environment)
    _run(["npm", "run", "build"], cwd=web, env=environment)


BUILDERS = {
    "sparrow-studio": _build_sparrow,
}


# ---------------------------------------------------------------- kopie gotowych buildów

USER_AGENT = "OfficeCraft-sync"


def _fetch(url: str, attempts: int = 4) -> bytes:
    last: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=120) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise
            last = error
        except Exception as error:  # noqa: BLE001
            last = error
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"nie udało się pobrać {url}: {last}")


def _download(url: str, dest: Path, attempts: int = 4) -> int:
    """Pobiera duży plik strumieniowo (wasm ~300 MB) i zwraca jego rozmiar."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    last: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=120) as response, dest.open("wb") as handle:
                expected = response.headers.get("Content-Length")
                shutil.copyfileobj(response, handle, length=1 << 20)
            size = dest.stat().st_size
            if expected and int(expected) != size:
                raise RuntimeError(f"niepełny plik ({size} z {expected} B)")
            return size
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise
            last = error
        except Exception as error:  # noqa: BLE001
            last = error
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"nie udało się pobrać {url}: {last}")


def mirror_key(recipe: Dict[str, Any]) -> str:
    """Odcisk wdrożonej strony autora: index.html zawiera nazwy plików z hashami
    treści, więc zmienia się dokładnie wtedy, gdy autor wdroży nowy build."""
    html = _fetch(recipe["mirror"])
    return "web-" + hashlib.sha256(html).hexdigest()[:16]


def _local_refs(text: str, base_path: str) -> List[str]:
    """Ścieżki plików aplikacji wskazane w HTML/JS (względne albo pod base_path)."""
    found: List[str] = []
    for match in re.finditer(r"""(?:href|src)\s*=\s*["']([^"'#?]+)["']|["']((?:\./|/)[^"'\s#?]+\.(?:js|wasm|css|png|svg|ico|json|webmanifest))["']""", text):
        ref = match.group(1) or match.group(2)
        if ref.startswith(("http://", "https://", "//", "data:", "mailto:")):
            continue
        if ref.startswith("/"):
            if not ref.startswith(base_path):
                continue
            ref = ref[len(base_path):]
        ref = ref[2:] if ref.startswith("./") else ref
        if ref and "." in ref.rsplit("/", 1)[-1] and ".." not in ref.split("/"):
            found.append(ref)
    return found


def mirror_tool(recipe: Dict[str, Any], sha: str, work: Path) -> Path:
    """Pobiera wdrożoną aplikację autora do ``work`` i zwraca ten katalog."""
    base = recipe["mirror"]
    base_path = urllib.parse.urlparse(base).path  # np. /fieldcraft/app/
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)

    html = _fetch(base).decode("utf-8")
    queue = _local_refs(html, base_path)
    seen = set()
    while queue:
        ref = queue.pop(0)
        if ref in seen:
            continue
        seen.add(ref)
        dest = work / ref
        try:
            size = _download(base + ref, dest)
        except urllib.error.HTTPError as error:
            print(f"  ! {ref}: HTTP {error.code} - pomijam", flush=True)
            continue
        print(f"  · {ref} ({round(size / 1e6, 1)} MB)", flush=True)
        if dest.suffix == ".js":
            # Kod glue wasm-bindgen może dociągać snippets/ albo workery.
            prefix = ref.rsplit("/", 1)[0] + "/" if "/" in ref else ""
            for child in _local_refs(dest.read_text(encoding="utf-8", errors="replace"), base_path):
                queue.append(child if child.startswith(prefix) or not prefix else prefix + child)

    # Ścieżki bezwzględne autora (/fieldcraft/app/...) -> względne, żeby działało pod /apps/<id>/.
    html = html.replace(f'"{base_path}', '"./').replace(f"'{base_path}", "'./")
    (work / "index.html").write_text(html, encoding="utf-8")

    wasm = list(work.rglob("*.wasm"))
    if not wasm or wasm[0].read_bytes()[:4] != b"\0asm":
        raise RuntimeError("w pobranej aplikacji nie ma poprawnego pliku .wasm")

    for name in recipe.get("licenses") or []:
        url = f"https://raw.githubusercontent.com/{recipe['repo']}/{sha}/{name}"
        try:
            (work / name).write_bytes(_fetch(url))
        except Exception as error:  # noqa: BLE001
            print(f"  ! licencja {name}: {error}", flush=True)
    return work


def remote_version(recipe: Dict[str, Any], sha: str, work: Path) -> str:
    version_file = recipe.get("version_file")
    if version_file:
        try:
            data = _fetch(f"https://raw.githubusercontent.com/{recipe['repo']}/{sha}/{version_file}")
            (work / version_file).parent.mkdir(parents=True, exist_ok=True)
            (work / version_file).write_bytes(data)
        except Exception as error:  # noqa: BLE001
            print(f"  ! wersja z {version_file}: {error}", flush=True)
    return read_version(work, recipe, recipe["ref"])


# ---------------------------------------------------------------- ikony


def local_icon(tool: Dict[str, Any], out_dir: Path) -> tuple[Optional[str], Optional[str]]:
    """Ikona karty i ikona PWA 512 px, obie trzymane lokalnie w witrynie.

    ``icon=`` może wskazywać plik w ``site/assets/icons/`` (np.
    ``/assets/icons/sparrow-512.png``); wtedy kopiujemy go do katalogu
    wyjściowego pod nazwę ``<id>-512.png``, której szuka manifest PWA.
    """
    tool_id = tool["id"]
    override = (tool["overrides"].get("icon") or "").strip()
    pwa_rel = f"/assets/icons/{tool_id}-512.png"
    target = out_dir / "assets" / "icons" / f"{tool_id}-512.png"

    source: Optional[Path] = None
    if override.startswith("/assets/"):
        candidate = REPO_ROOT / "site" / override.lstrip("/")
        if candidate.is_file():
            source = candidate
    if source is None:
        candidate = REPO_ROOT / "site" / "assets" / "icons" / f"{tool_id}-512.png"
        if candidate.is_file():
            source = candidate

    if source is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.resolve() != target.resolve():
            shutil.copyfile(source, target)
        return (override or pwa_rel), pwa_rel

    if override:
        return override, None
    if target.is_file():
        return pwa_rel, pwa_rel
    return None, None


# ---------------------------------------------------------------- plan


def recipe_for(tool: Dict[str, Any]) -> tuple[str, Dict[str, Any]]:
    name = (tool["overrides"].get("build") or "").strip()
    if not name:
        raise RuntimeError("brak build= w tools.txt")
    if name not in RECIPES:
        raise RuntimeError(f"nieznany przepis build={name} (dostępne: {', '.join(sorted(RECIPES))})")
    return name, RECIPES[name]


def plan_tool(tool: Dict[str, Any], previous: Dict[str, Any], force: bool) -> Dict[str, Any]:
    name, recipe = recipe_for(tool)
    sha = remote_sha(recipe["repo"], recipe["ref"], recipe["kind"])
    entry = previous.get(tool["id"]) or {}
    # Kopia gotowego buildu idzie za wdrożoną stroną autora, nie za commitem:
    # strona autora aktualizuje się kilkadziesiąt minut po pushu na main.
    key = mirror_key(recipe) if recipe.get("mirror") else sha
    return {
        "id": tool["id"],
        "recipe": name,
        "repo": recipe["repo"],
        "ref": recipe["ref"],
        "kind": recipe["kind"],
        "sha": sha,
        "key": key,
        "previous_key": entry.get("build_key"),
        "force": force,
    }


def make_entry(
    tool: Dict[str, Any],
    recipe_name: str,
    recipe: Dict[str, Any],
    sha: str,
    version: str,
    icon: Optional[str],
    pwa_icon: Optional[str],
    files: int,
    size: int,
    built_at: str,
    key: Optional[str] = None,
) -> Dict[str, Any]:
    overrides = tool["overrides"]
    label = overrides.get("label") or recipe["repo"].split("/", 1)[1]
    page = (overrides.get("page") or recipe.get("page") or f"https://github.com/{recipe['repo']}").strip()
    if page and not page.startswith(("http://", "https://")):
        page = "https://" + page.lstrip("/")
    ref = recipe["ref"]
    return {
        "id": tool["id"],
        "label": label,
        "repo": recipe["repo"],
        "version": version,
        "tag": ref,
        "published_at": built_at,
        "asset": None,
        "asset_size": None,
        "page": page,
        "icon": icon,
        "blurb": overrides.get("blurb") or tool.get("blurb") or "",
        "app_path": f"/apps/{tool['id']}/",
        "files": files,
        "bytes": size,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "build": recipe_name,
        "build_ref": ref,
        "build_sha": sha,
        "build_key": key or sha,
        "source": f"https://github.com/{recipe['repo']}/tree/{sha}",
        "pwa_icon": pwa_icon,
        **({"mirror_of": recipe["mirror"]} if recipe.get("mirror") else {}),
    }


def resources() -> str:
    """Wolna pamięć i dysk (do logu kompilacji)."""
    total = available = 0
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, _, rest = line.partition(":")
            if key == "MemTotal":
                total = int(rest.split()[0])
            elif key == "MemAvailable":
                available = int(rest.split()[0])
    except (OSError, ValueError):
        pass
    memory = (
        f"{available / 1048576:.1f}/{total / 1048576:.1f} GB wolne" if total else "?"
    )
    disk = shutil.disk_usage(BUILD_ROOT).free / 1e9
    return f"pamięć {memory}, dysk {disk:.1f} GB wolne"


def build_tool(
    tool: Dict[str, Any],
    recipe_name: str,
    recipe: Dict[str, Any],
    sha: str,
    out_dir: Path,
    key: Optional[str] = None,
) -> Dict[str, Any]:
    tool_id = tool["id"]
    if recipe.get("mirror"):
        return copy_tool(tool, recipe_name, recipe, sha, out_dir, key)
    source = SRC_ROOT / tool_id
    target = TARGET_ROOT / tool_id
    clone(recipe["repo"], recipe["ref"], source)
    head = _git(["rev-parse", "HEAD"], cwd=source)
    if head != sha:
        print(f"  ! HEAD {head[:12]} != {sha[:12]} (źródło zmieniło się w trakcie)", flush=True)
    target.mkdir(parents=True, exist_ok=True)
    print(f"  · kompiluję ({resources()})", flush=True)
    started = time.monotonic()
    BUILDERS[recipe_name](source, target)
    elapsed = (time.monotonic() - started) / 60
    print(f"  · kompilacja: {elapsed:.1f} min ({resources()})", flush=True)

    dist = source / recipe["dist"]
    if not (dist / "index.html").is_file():
        raise RuntimeError(f"brak {recipe['dist']}/index.html po kompilacji")

    destination = out_dir / "apps" / tool_id
    if destination.exists():
        shutil.rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(dist, destination)
    # Licencje i notices autorów, jeśli build ich nie zawiera.
    for pattern in ("LICENSE*", "COPYING*", "NOTICE*", "THIRD_PARTY*", "ATTRIBUTION*"):
        for license_file in source.glob(pattern):
            target_file = destination / license_file.name
            if license_file.is_file() and not target_file.exists():
                shutil.copyfile(license_file, target_file)

    files = sum(1 for path in destination.rglob("*") if path.is_file())
    size = sum(path.stat().st_size for path in destination.rglob("*") if path.is_file())
    if not any(destination.rglob("*.wasm")):
        print("  ! w buildzie nie ma pliku .wasm", flush=True)

    version = read_version(source, recipe, recipe["ref"])
    icon, pwa_icon = local_icon(tool, out_dir)
    try:
        built_at = _git(["log", "-1", "--format=%cI"], cwd=source)
    except RuntimeError:
        built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    print(f"  ✓ {tool_id}: {files} plików, {round(size / 1e6, 1)} MB, wersja {version}", flush=True)
    return make_entry(
        tool, recipe_name, recipe, sha, version, icon, pwa_icon, files, size, built_at
    )


def copy_tool(
    tool: Dict[str, Any],
    recipe_name: str,
    recipe: Dict[str, Any],
    sha: str,
    out_dir: Path,
    key: Optional[str],
) -> Dict[str, Any]:
    """Kopia gotowej aplikacji autora zamiast kompilacji."""
    tool_id = tool["id"]
    print(f"  · kopiuję oficjalny build z {recipe['mirror']}", flush=True)
    work = mirror_tool(recipe, sha, BUILD_ROOT / "mirror" / tool_id)
    meta = BUILD_ROOT / "mirror" / f"{tool_id}-meta"
    shutil.rmtree(meta, ignore_errors=True)
    meta.mkdir(parents=True)
    version = remote_version(recipe, sha, meta)
    shutil.rmtree(meta, ignore_errors=True)

    destination = out_dir / "apps" / tool_id
    if destination.exists():
        shutil.rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(work), str(destination))

    files = sum(1 for path in destination.rglob("*") if path.is_file())
    size = sum(path.stat().st_size for path in destination.rglob("*") if path.is_file())
    icon, pwa_icon = local_icon(tool, out_dir)
    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"  ✓ {tool_id}: {files} plików, {round(size / 1e6, 1)} MB, wersja {version}", flush=True)
    return make_entry(
        tool, recipe_name, recipe, sha, version, icon, pwa_icon, files, size, built_at, key
    )


# ---------------------------------------------------------------- main


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default="site-out", help="katalog wyjściowy witryny")
    parser.add_argument("--config", default=str(REPO_ROOT / "tools.txt"), help="plik z listą narzędzi")
    parser.add_argument("--only", default="", help="tylko te identyfikatory (po przecinku)")
    parser.add_argument("--force", action="store_true", help="zbuduj ponownie nawet bez zmian u źródła")
    parser.add_argument("--keep-src", action="store_true", help="zostaw sklonowane repozytoria w .build/src")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--revs", action="store_true", help="tylko sprawdź commity i zapisz plan")
    mode.add_argument("--build", action="store_true", help="zbuduj zmienione aplikacje (domyślnie)")
    args = parser.parse_args()

    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"
    manifest = read_manifest(manifest_path)
    previous_tools: Dict[str, Any] = dict(manifest.get("tools") or {})

    tools = parse_config(Path(args.config))
    build_tools = [tool for tool in tools if (tool["overrides"].get("build") or "").strip()]
    only = {part.strip() for part in args.only.split(",") if part.strip()}
    if only:
        build_tools = [tool for tool in build_tools if tool["id"] in only]

    if not build_tools:
        print("brak narzędzi z build= w tools.txt - nic do zrobienia")
        return 0

    print(f"OfficeCraft · aplikacje ze źródeł: {len(build_tools)}")
    plans: List[Dict[str, Any]] = []
    for tool in build_tools:
        try:
            plan = plan_tool(tool, previous_tools, args.force)
        except Exception as error:  # noqa: BLE001
            print(f"\n[{tool['id']}] ! {error}")
            return 1
        app_dir = out_dir / "apps" / tool["id"]
        ready = (app_dir / "index.html").is_file()
        plan["app_dir"] = str(app_dir)
        plan["changed"] = bool(args.force or plan["previous_key"] != plan["key"] or not ready)
        plans.append(plan)
        state = "do zbudowania" if plan["changed"] else "bez zmian"
        print(
            f"  · {tool['id']:12s} {plan['repo']}@{plan['ref']} "
            f"{plan['sha'][:12]} - {state}"
        )

    PLAN_FILE.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "tools": plans,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    if args.revs:
        print(f"\nplan zapisany w {PLAN_FILE.name} (bez kompilacji)")
        return 0

    changed = False
    built = 0
    failures: List[str] = []
    for tool, plan in zip(build_tools, plans):
        tool_id = tool["id"]
        print(f"\n[{tool_id}] {plan['repo']}@{plan['ref']}")
        if not plan["changed"]:
            previous = previous_tools.get(tool_id) or {}
            icon, pwa_icon = local_icon(tool, out_dir)
            entry = {
                **previous,
                "label": tool["overrides"].get("label") or previous.get("label"),
                "page": tool["overrides"].get("page") or previous.get("page"),
                "blurb": tool["overrides"].get("blurb") or tool.get("blurb") or previous.get("blurb", ""),
                "icon": icon or previous.get("icon"),
                "pwa_icon": pwa_icon or previous.get("pwa_icon"),
                "build": plan["recipe"],
                "build_ref": plan["ref"],
                "build_sha": plan["sha"],
                "build_key": plan["key"],
                "source": f"https://github.com/{plan['repo']}/tree/{plan['sha']}",
                "app_path": f"/apps/{tool_id}/",
            }
            # Wpisy z dawnego wariantu z linkiem zewnętrznym nie mogą przetrwać.
            entry.pop("url", None)
            entry.pop("external", None)
            previous_tools[tool_id] = entry
            print("  · już wdrożone - bez zmian")
            continue

        try:
            _, recipe = recipe_for(tool)
            entry = build_tool(tool, plan["recipe"], recipe, plan["sha"], out_dir, plan["key"])
        except Exception as error:  # noqa: BLE001
            # Jedna nieudana aplikacja nie może blokować wdrożenia pozostałych:
            # wpis zostaje z poprzednim buildem, a błąd trafia do podsumowania.
            print(f"  ! budowa nieudana: {error}", flush=True)
            failures.append(tool_id)
            shutil.rmtree(SRC_ROOT / tool_id, ignore_errors=True)
            shutil.rmtree(BUILD_ROOT / "mirror" / tool_id, ignore_errors=True)
            continue
        previous_tools[tool_id] = entry
        changed = True
        built += 1
        if not args.keep_src:
            shutil.rmtree(SRC_ROOT / tool_id, ignore_errors=True)

    if changed:
        manifest["generated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest["tools"] = previous_tools
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    marker = REPO_ROOT / ".deploy-needed"
    if changed:
        marker.write_text("1\n", encoding="utf-8")
    print("\n" + "-" * 60)
    print(f"aplikacje ze źródeł: {len(build_tools)}   zbudowane: {built}   nieudane: {len(failures)}")
    if failures:
        message = ", ".join(failures) + " - poprzedni build zostaje, reszta idzie dalej"
        print(f"nie zbudowano: {message}")
        print(f"::warning::nie zbudowano: {message}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as handle:
                handle.write(f"- ⚠️ nie zbudowano: {message}\n")
    print("DEPLOY: " + ("potrzebny" if changed else "niepotrzebny - bez zmian"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
