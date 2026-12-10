#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CLIENTS_DIR = BASE_DIR / "clients"
SERVERS_DIR = BASE_DIR / "servers"

MOJANG_MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
FABRIC_META = "https://meta.fabricmc.net/v2"
FORGE_MAVEN_META = "https://maven.minecraftforge.net/net/minecraftforge/forge/maven-metadata.xml"
NEOFORGE_MODERN_META = "https://maven.neoforged.net/releases/net/neoforged/neoforge/maven-metadata.xml"
NEOFORGE_LEGACY_META = "https://maven.neoforged.net/releases/net/neoforged/forge/maven-metadata.xml"
PAPER_API = "https://api.papermc.io/v2/projects/paper"
PURPUR_API = "https://api.purpurmc.org/v2/purpur"

USER_AGENT = "MinecraftClientServerManager/4.3"
DOWNLOAD_WORKERS = 16


# =========================
# Console & helpers
# =========================

def clear():
    if os.name == "nt":
        os.system("cls")
    else:
        print("\033[H\033[2J", end="", flush=True)


def pause():
    input("\nНажми Enter...")


def ask(prompt, default=None):
    value = input(prompt).strip()
    if not value and default is not None:
        return default
    return value


def safe_name(name):
    name = name.strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", "_", name)
    return name[:80] or "instance"


def version_key(v):
    parts = re.findall(r"\d+", str(v))
    return tuple(int(x) for x in parts) if parts else (0,)


def offline_uuid(username):
    return str(uuid.uuid3(uuid.NAMESPACE_DNS, f"OfflinePlayer:{username}"))


def make_executable(path):
    if os.name != "nt" and path.exists():
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def resolve_java_path(java_path, java_version=None):
    """Находит Java именно в текущей ОС, не доверяя старому абсолютному пути."""
    required = int(java_version) if java_version not in (None, "") else None
    javas = discover_system_javas()

    # Сначала используем сохранённый путь, только если он существует на этой ОС
    # и его версия подходит. Старые Linux/Windows пути автоматически отбрасываются.
    if java_path:
        candidate = shutil.which(str(java_path)) or str(java_path)
        if Path(candidate).is_file():
            version = parse_java_version(candidate)
            if version and (required is None or version == required):
                return str(Path(candidate).resolve())

    # Затем выбираем обнаруженную в текущей системе Java нужной версии.
    if required is not None:
        for java in javas:
            if java["version"] == required:
                return java["path"]
    if javas:
        return javas[0]["path"]

    raise RuntimeError("Не удалось найти Java в текущей системе. Установи Java и повтори запуск.")


def run_java_with_path_recovery(cmd, cwd, **kwargs):
    cwd = Path(cwd)
    cwd.mkdir(parents=True, exist_ok=True)
    try:
        return subprocess.run(cmd, cwd=cwd, **kwargs)
    except FileNotFoundError:
        cmd = list(cmd)
        cmd[0] = resolve_java_path(None)
        return subprocess.run(cmd, cwd=cwd, **kwargs)


def choose_from_list(title, items, formatter=None):
    if not items:
        return None
    print(f"\n{title}\n")
    for i, item in enumerate(items, 1):
        print(f"[{i}] {formatter(item) if formatter else str(item)}")
    print("[0] Назад\n")

    while True:
        ch = input("> ").strip()
        if ch == "0":
            return None
        try:
            idx = int(ch) - 1
            if 0 <= idx < len(items):
                return items[idx]
        except ValueError:
            pass
        print("Неверный выбор.")


def render_progress_bar(label, done, total, width=30):
    if total <= 0:
        print(f"\r{label}: {done}...", end="", flush=True)
        return
    pct = min(100, int(done * 100 / total))
    filled = int(width * done / total)
    bar = "█" * filled + "░" * (width - filled)
    print(f"\r{label:<24} [{bar}] {pct:3d}% ({done}/{total})", end="", flush=True)
    if done >= total:
        print()


# =========================
# HTTP & Parallel Download
# =========================

def http_get(url, timeout=30):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read()


def http_json(url, timeout=30):
    return json.loads(http_get(url, timeout).decode("utf-8"))


def sha1_file(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def download_single_file(url, destination, expected_sha1=None, retries=3):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)

    if destination.exists():
        if not expected_sha1 or sha1_file(destination).lower() == expected_sha1.lower():
            return

    last_err = None
    for attempt in range(1, retries + 1):
        tmp = destination.with_name(destination.name + f".{threading.get_ident()}.{attempt}.part")
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=60) as response, open(tmp, "wb") as f:
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
            tmp.replace(destination)
            return
        except Exception as e:
            last_err = e
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            if attempt < retries:
                time.sleep(0.3 * attempt)

    raise RuntimeError(f"Не удалось скачать {url}: {last_err}")


def download_batch_parallel(tasks, label="Загрузка файлов"):
    """tasks: список кортежей (url, destination, expected_sha1)"""
    unique = {}
    for url, dest, sha1 in tasks:
        unique[str(dest)] = (url, Path(dest), sha1)
    items = list(unique.values())
    total = len(items)
    if total == 0:
        return

    done = 0
    lock = threading.Lock()
    render_progress_bar(label, 0, total)

    def worker(item):
        url, dest, sha1 = item
        download_single_file(url, dest, sha1)

    with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as pool:
        futures = [pool.submit(worker, it) for it in items]
        for fut in as_completed(futures):
            fut.result()
            with lock:
                done += 1
                render_progress_bar(label, done, total)


def download_file_with_bar(url, destination, label="Скачивание"):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})

    with urllib.request.urlopen(req, timeout=120) as response:
        total_hdr = response.headers.get("Content-Length")
        total = int(total_hdr) if total_hdr and total_hdr.isdigit() else 0
        downloaded = 0

        with open(destination, "wb") as f:
            while True:
                chunk = response.read(512 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                if total:
                    render_progress_bar(label, downloaded, total)
                else:
                    print(f"\r{label}: {downloaded / 1024 / 1024:.1f} MB", end="", flush=True)
    if not total:
        print()


# =========================
# Versions & loaders
# =========================

def get_minecraft_versions():
    return http_json(MOJANG_MANIFEST).get("versions", [])


def get_minecraft_version(version):
    for item in get_minecraft_versions():
        if item.get("id") == version:
            return item
    return None


def get_java_version(version):
    item = get_minecraft_version(version)
    if not item:
        return None
    try:
        data = http_json(item["url"])
        return data.get("javaVersion", {}).get("majorVersion")
    except Exception:
        return None


def get_maven_versions(metadata_url):
    data = http_get(metadata_url).decode("utf-8", errors="ignore")
    versions = re.findall(r"<version>\s*([^<]+?)\s*</version>", data)
    seen = set()
    result = []
    for v in versions:
        v = v.strip()
        if v and v not in seen:
            seen.add(v)
            result.append(v)
    return result


def get_fabric_loaders(mc_version):
    try:
        url = f"{FABRIC_META}/versions/loader/{urllib.parse.quote(mc_version)}"
        data = http_json(url)
        return [item["loader"]["version"] for item in data if item.get("loader", {}).get("version")]
    except Exception:
        return []


def get_fabric_installers():
    try:
        data = http_json(f"{FABRIC_META}/versions/installer")
        return [item["version"] for item in data if item.get("version")]
    except Exception:
        return []


def get_forge_versions(mc_version):
    try:
        all_v = get_maven_versions(FORGE_MAVEN_META)
        prefix = mc_version + "-"
        return sorted([v for v in all_v if v.startswith(prefix)], key=version_key, reverse=True)
    except Exception:
        return []


def forge_installer_url(mc_version, forge_version):
    full_v = forge_version if forge_version.startswith(mc_version + "-") else f"{mc_version}-{forge_version}"
    return f"https://maven.minecraftforge.net/net/minecraftforge/forge/{full_v}/forge-{full_v}-installer.jar"


def get_neoforge_versions(mc_version):
    result = []
    try:
        modern = get_maven_versions(NEOFORGE_MODERN_META)
        m = re.match(r"^1\.(\d+)(?:\.(\d+))?", mc_version)
        if m:
            minor = int(m.group(1))
            patch = int(m.group(2) or 0)
            if minor >= 21:
                expected = f"{minor}.{patch}"
                for v in modern:
                    if v.startswith(expected + ".") or v == expected:
                        result.append(v)
        else:
            parts = mc_version.split(".")
            if len(parts) >= 2:
                expected = ".".join(parts[:2])
                for v in modern:
                    if v.startswith(expected + "."):
                        result.append(v)
        if result:
            return sorted(set(result), key=version_key, reverse=True)
    except Exception:
        pass

    try:
        legacy = get_maven_versions(NEOFORGE_LEGACY_META)
        for v in legacy:
            if v.startswith(mc_version + "-") or (mc_version == "1.20.1" and v.startswith("47.")):
                result.append(v)
    except Exception:
        pass

    return sorted(set(result), key=version_key, reverse=True)


def neoforge_download_url(mc_version, version):
    if version.startswith("47.") or version.startswith(mc_version + "-"):
        full_v = version if version.startswith(mc_version) else f"{mc_version}-{version}"
        return f"https://maven.neoforged.net/releases/net/neoforged/forge/{full_v}/forge-{full_v}-installer.jar"
    return f"https://maven.neoforged.net/releases/net/neoforged/neoforge/{version}/neoforge-{version}-installer.jar"


def get_paper_builds(mc_version):
    try:
        data = http_json(f"{PAPER_API}/versions/{mc_version}")
        return [int(x) for x in data.get("builds", [])]
    except Exception:
        return []


def paper_jar_url(mc_version, build):
    data = http_json(f"{PAPER_API}/versions/{mc_version}/builds/{build}")
    app = data.get("downloads", {}).get("application")
    if not app or "name" not in app:
        raise RuntimeError(f"Не удалось получить jar для Paper {mc_version} build {build}")
    return f"{PAPER_API}/versions/{mc_version}/builds/{build}/downloads/{app['name']}"


def get_purpur_builds(mc_version):
    try:
        data = http_json(f"{PURPUR_API}/{urllib.parse.quote(mc_version)}")
    except Exception:
        return []
    builds = data.get("builds", {})
    if isinstance(builds, dict):
        return list(builds.get("all", [])) or list(builds.keys())
    if isinstance(builds, list):
        return [str(x) for x in builds]
    return []


def purpur_jar_url(mc_version, build):
    return f"{PURPUR_API}/{urllib.parse.quote(mc_version)}/{urllib.parse.quote(str(build))}/download"


def discover_cores(mc_version, include_server_only=False):
    cores = []
    if get_minecraft_version(mc_version):
        cores.append({"id": "vanilla", "name": "Vanilla", "versions": [mc_version]})

    fabric = get_fabric_loaders(mc_version)
    if fabric:
        cores.append({"id": "fabric", "name": "Fabric", "versions": fabric})

    forge = get_forge_versions(mc_version)
    if forge:
        cores.append({"id": "forge", "name": "Forge", "versions": forge})

    neo = get_neoforge_versions(mc_version)
    if neo:
        cores.append({"id": "neoforge", "name": "NeoForge", "versions": neo})

    if include_server_only:
        paper = get_paper_builds(mc_version)
        if paper:
            cores.append({"id": "paper", "name": "Paper", "versions": [str(x) for x in sorted(paper, reverse=True)]})

        purpur = get_purpur_builds(mc_version)
        if purpur:
            cores.append({
                "id": "purpur",
                "name": "Purpur",
                "versions": [str(x) for x in sorted([int(b) for b in purpur if str(b).isdigit()], reverse=True)],
            })

    return cores


def pick_core_version(core):
    versions = core["versions"]
    print(f"\nДоступные версии {core['name']} (свежие сверху):")
    for idx, v in enumerate(versions[:25], 1):
        print(f"  [{idx}] {v}")
    chosen = ask("\nВведи номер из списка или точную версию вручную (Enter = свежая): ", "1")
    if chosen.isdigit() and 1 <= int(chosen) <= min(25, len(versions)):
        return versions[int(chosen) - 1]
    if chosen:
        return chosen
    return versions[0]


# =========================
# Java discovery
# =========================

def parse_java_version(binary_path):
    try:
        res = subprocess.run(
            [binary_path, "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
        text = (res.stdout + "\n" + res.stderr).strip()
        m = re.search(r'version "(\d+)', text)
        if m:
            v = int(m.group(1))
            return v if v != 1 else 8
        return None
    except Exception:
        return None


def discover_system_javas():
    found = []
    seen = set()

    def add_java(p_str):
        p = Path(p_str)
        if not p.exists():
            return
        real = str(p.resolve())
        if real in seen:
            return
        ver = parse_java_version(real)
        if ver:
            seen.add(real)
            found.append({"path": real, "version": ver})

    # JAVA_HOME может отличаться на Debian, Arch и Windows.
    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        java_home_bin = Path(java_home) / "bin" / ("java.exe" if os.name == "nt" else "java")
        add_java(str(java_home_bin))

    sys_java = shutil.which("java")
    if sys_java:
        add_java(sys_java)

    if os.name == "nt":
        for base in [
            os.environ.get("PROGRAMFILES", "C:\\Program Files") + "\\Java",
            os.environ.get("PROGRAMFILES(X86)", "C:\\Program Files (x86)") + "\\Java",
            os.environ.get("LOCALAPPDATA", "") + "\\Programs\\Eclipse Adoptium",
        ]:
            d = Path(base)
            if d.exists():
                for jexe in d.glob("**/bin/java.exe"):
                    add_java(str(jexe))
    else:
        for base in ["/usr/lib/jvm", "/usr/java", "/Library/Java/JavaVirtualMachines"]:
            d = Path(base)
            if d.exists():
                for jbin in d.glob("**/bin/java"):
                    add_java(str(jbin))

    return found


# =========================
# Client logic
# =========================

def current_os_name():
    s = platform.system().lower()
    if "linux" in s:
        return "linux"
    if "darwin" in s:
        return "osx"
    return "windows"


def rule_allows(rules):
    if not rules:
        return True
    os_name = current_os_name()
    allowed = False
    for rule in rules:
        action = rule.get("action") == "allow"
        os_info = rule.get("os")
        if os_info and "name" in os_info:
            if os_info["name"] == os_name:
                allowed = action
        else:
            allowed = action
    return allowed


def maven_to_path(coord):
    parts = coord.split(":")
    group = parts[0].replace(".", "/")
    artifact = parts[1]
    version = parts[2]
    classifier = parts[3] if len(parts) > 3 else None
    ext = "jar"
    if classifier and "@" in classifier:
        classifier, ext = classifier.split("@", 1)
    elif "@" in version:
        version, ext = version.split("@", 1)
    fname = f"{artifact}-{version}-{classifier}.{ext}" if classifier else f"{artifact}-{version}.{ext}"
    return f"{group}/{artifact}/{version}/{fname}"


def download_vanilla_client(client_dir, mc_version):
    meta_item = get_minecraft_version(mc_version)
    if not meta_item:
        raise RuntimeError(f"Версия Minecraft {mc_version} не найдена.")

    v_json_path = client_dir / "versions" / mc_version / f"{mc_version}.json"
    v_json_path.parent.mkdir(parents=True, exist_ok=True)
    v_data = http_json(meta_item["url"])
    v_json_path.write_text(json.dumps(v_data, indent=2), encoding="utf-8")

    tasks = []
    c_dl = v_data["downloads"]["client"]
    client_jar = client_dir / "versions" / mc_version / f"{mc_version}.jar"
    tasks.append((c_dl["url"], client_jar, c_dl.get("sha1")))

    libs_dir = client_dir / "libraries"
    natives_dir = client_dir / "natives"
    natives_dir.mkdir(parents=True, exist_ok=True)
    os_name = current_os_name()
    native_jars = []

    for lib in v_data.get("libraries", []):
        if not rule_allows(lib.get("rules")):
            continue
        downloads = lib.get("downloads", {})
        artifact = downloads.get("artifact")
        if artifact and artifact.get("url"):
            tasks.append((artifact["url"], libs_dir / artifact["path"], artifact.get("sha1")))

        classifiers = downloads.get("classifiers", {})
        nat_key = lib.get("natives", {}).get(os_name)
        if nat_key and nat_key in classifiers:
            nat_info = classifiers[nat_key]
            nat_jar = libs_dir / nat_info["path"]
            tasks.append((nat_info["url"], nat_jar, nat_info.get("sha1")))
            native_jars.append(nat_jar)

    download_batch_parallel(tasks, label="Клиент и библиотеки")

    for nj in native_jars:
        if nj.exists():
            with zipfile.ZipFile(nj, "r") as zf:
                for member in zf.namelist():
                    if not member.startswith("META-INF/"):
                        zf.extract(member, natives_dir)

    asset_index = v_data.get("assetIndex")
    assets_dir = client_dir / "assets"
    if asset_index:
        idx_id = asset_index["id"]
        idx_file = assets_dir / "indexes" / f"{idx_id}.json"
        download_single_file(asset_index["url"], idx_file, asset_index.get("sha1"))
        idx_data = json.loads(idx_file.read_text(encoding="utf-8"))

        asset_tasks = []
        for obj in idx_data.get("objects", {}).values():
            h = obj["hash"]
            sub = h[:2]
            obj_path = assets_dir / "objects" / sub / h
            obj_url = f"https://resources.download.minecraft.net/{sub}/{h}"
            asset_tasks.append((obj_url, obj_path, h))

        download_batch_parallel(asset_tasks, label="Ресурсы (Assets)")


def install_fabric_client(client_dir, mc_version, loader_version):
    url = (
        f"{FABRIC_META}/versions/loader/"
        f"{urllib.parse.quote(mc_version)}/"
        f"{urllib.parse.quote(loader_version)}/profile/json"
    )
    profile = http_json(url)
    profile_id = profile.get("id") or f"fabric-loader-{loader_version}-{mc_version}"
    v_dir = client_dir / "versions" / profile_id
    v_dir.mkdir(parents=True, exist_ok=True)
    (v_dir / f"{profile_id}.json").write_text(json.dumps(profile, indent=2), encoding="utf-8")

    tasks = []
    for lib in profile.get("libraries", []):
        name = lib.get("name")
        if not name:
            continue
        rel_path = maven_to_path(name)
        base_repo = lib.get("url") or "https://maven.fabricmc.net/"
        if not base_repo.endswith("/"):
            base_repo += "/"
        tasks.append((base_repo + rel_path, client_dir / "libraries" / rel_path, lib.get("sha1")))
    download_batch_parallel(tasks, label="Библиотеки загрузчика")

    # Версия-профиль наследует 26.2, но лаунчер не добавляет jar родителя в classpath,
    # поэтому кладём jar игры в папку профиля.
    vanilla_jar = client_dir / "versions" / mc_version / f"{mc_version}.jar"
    profile_jar = v_dir / f"{profile_id}.jar"
    if vanilla_jar.exists() and not profile_jar.exists():
        shutil.copyfile(vanilla_jar, profile_jar)
    return profile_id


def run_modloader_client_installer(client_dir, installer_url, java_path):
    client_dir.mkdir(parents=True, exist_ok=True)
    java_path = resolve_java_path(java_path)
    installer_jar = client_dir / "modloader-installer.jar"
    download_file_with_bar(installer_url, installer_jar, label="Скачивание загрузчика")

    lp = client_dir / "launcher_profiles.json"
    if not lp.exists():
        lp.write_text('{"profiles": {}, "clientToken": ""}\n', encoding="utf-8")

    print("Установка загрузчика (патчинг клиента)...")
    res = run_java_with_path_recovery(
        [java_path, "-jar", installer_jar.name, "--installClient", str(client_dir)],
        cwd=client_dir,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        installer_jar.unlink()
    except OSError:
        pass

    if res.returncode != 0:
        raise RuntimeError(f"Установщик клиента завершился с кодом {res.returncode}:\n{res.stderr}")


def find_installed_version_json(client_dir, preferred_prefix=None):
    versions_root = client_dir / "versions"
    if not versions_root.exists():
        return None
    jsons = list(versions_root.glob("*/*.json"))
    if preferred_prefix:
        for p in jsons:
            if preferred_prefix.lower() in p.name.lower():
                return p
    return jsons[0] if jsons else None


def resolve_version_chain(client_dir, version_json_path, is_root=True):
    data = json.loads(version_json_path.read_text(encoding="utf-8"))
    parent_id = data.get("inheritsFrom")
    parent_data = None
    if parent_id:
        parent_json = client_dir / "versions" / parent_id / f"{parent_id}.json"
        if parent_json.exists():
            parent_data = resolve_version_chain(client_dir, parent_json, is_root=False)

    libs_dir = client_dir / "libraries"
    classpath = list(parent_data["classpath"]) if parent_data else []
    missing_tasks = []
    pending_targets = []

    for lib in data.get("libraries", []):
        if not rule_allows(lib.get("rules")):
            continue
        name = lib.get("name")
        dl = lib.get("downloads", {}).get("artifact", {})
        rel_path = dl.get("path") or (maven_to_path(name) if name else None)
        if not rel_path:
            continue
        target = libs_dir / rel_path
        pending_targets.append(target)

        if not target.exists():
            url = dl.get("url")
            if not url and name:
                base_repo = lib.get("url") or "https://maven.neoforged.net/releases/"
                if not base_repo.endswith("/"):
                    base_repo += "/"
                url = base_repo + rel_path
            if url:
                missing_tasks.append((url, target, dl.get("sha1")))

    if missing_tasks:
        download_batch_parallel(missing_tasks, label="Библиотеки загрузчика")

    for target in pending_targets:
        if target.exists() and str(target) not in classpath:
            classpath.append(str(target))

    ver_id = data.get("id")
    include_ver_jar = is_root or not data.get("mainClass")
    if ver_id and include_ver_jar:
        ver_jar = client_dir / "versions" / ver_id / f"{ver_id}.jar"
        if ver_jar.exists() and str(ver_jar) not in classpath:
            classpath.append(str(ver_jar))

    jvm_args = list(parent_data["jvm_args"]) if parent_data else []
    game_args = list(parent_data["game_args"]) if parent_data else []

    args_block = data.get("arguments", {})
    for item in args_block.get("jvm", []):
        if isinstance(item, str):
            jvm_args.append(item)
        elif isinstance(item, dict) and rule_allows(item.get("rules")):
            val = item.get("value")
            if isinstance(val, list):
                jvm_args.extend(val)
            elif isinstance(val, str):
                jvm_args.append(val)

    for item in args_block.get("game", []):
        if isinstance(item, str):
            game_args.append(item)
        elif isinstance(item, dict) and rule_allows(item.get("rules")):
            val = item.get("value")
            if isinstance(val, list):
                game_args.extend(val)
            elif isinstance(val, str):
                game_args.append(val)

    return {
        "main_class": data.get("mainClass") or (parent_data["main_class"] if parent_data else "net.minecraft.client.main.Main"),
        "asset_index": data.get("assetIndex", {}).get("id") or (parent_data["asset_index"] if parent_data else ""),
        "classpath": classpath,
        "natives_dir": parent_data["natives_dir"] if parent_data else str(client_dir / "natives"),
        "assets_dir": parent_data["assets_dir"] if parent_data else str(client_dir / "assets"),
        "jvm_args": jvm_args,
        "game_args": game_args,
    }


def install_client(name, mc_version, core_id, core_version, java_ver, java_path, ram_gb):
    java_path = resolve_java_path(java_path, java_ver)
    client_dir = CLIENTS_DIR / safe_name(name)
    if (client_dir / "client-info.json").exists():
        raise RuntimeError(f"Клиент уже установлен:\n{client_dir}")
    if client_dir.exists() and any(client_dir.iterdir()):
        print(f"Продолжаю установку в существующую папку: {client_dir}")

    client_dir.mkdir(parents=True, exist_ok=True)
    (client_dir / "mods").mkdir(exist_ok=True)
    (client_dir / "config").mkdir(exist_ok=True)

    print()
    download_vanilla_client(client_dir, mc_version)

    if core_id == "fabric":
        try:
            install_fabric_client(client_dir, mc_version, core_version)
        except Exception as e:
            print(f"Установка через profile JSON не удалась ({e}), пробую инсталлятор...")
            installers = get_fabric_installers()
            if not installers:
                raise RuntimeError("Не удалось получить Fabric Installer.")
            url = (
                f"{FABRIC_META}/versions/loader/"
                f"{urllib.parse.quote(mc_version)}/"
                f"{urllib.parse.quote(core_version)}/"
                f"{urllib.parse.quote(installers[0])}/client/jar"
            )
            run_modloader_client_installer(client_dir, url, java_path)
    elif core_id == "forge":
        run_modloader_client_installer(client_dir, forge_installer_url(mc_version, core_version), java_path)
    elif core_id == "neoforge":
        run_modloader_client_installer(client_dir, neoforge_download_url(mc_version, core_version), java_path)

    info = {
        "name": name,
        "minecraft_version": mc_version,
        "core": core_id,
        "core_version": core_version,
        "java_version": java_ver,
        "java_path": java_path,
        "ram_gb": ram_gb,
        "client_dir": str(client_dir.resolve()),
    }
    (client_dir / "client-info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    return client_dir


def launch_client(info, username="marginal229"):
    client_dir = Path(info["_dir"]).resolve()
    client_dir.mkdir(parents=True, exist_ok=True)
    mc_version = info["minecraft_version"]
    core_id = info["core"]
    ram_gb = info.get("ram_gb", 4)
    java_path = resolve_java_path(info.get("java_path", "java"), info.get("java_version"))
    if info.get("java_path") != java_path:
        info["java_path"] = java_path
        info["client_dir"] = str(client_dir)
        save_client_info(info)

    prefix_map = {
        "neoforge": "neoforge",
        "forge": "forge",
        "fabric": "fabric",
        "vanilla": mc_version,
    }
    ver_json = find_installed_version_json(client_dir, prefix_map.get(core_id))
    if not ver_json:
        ver_json = client_dir / "versions" / mc_version / f"{mc_version}.json"

    chain = resolve_version_chain(client_dir, ver_json, is_root=True)
    sep = ";" if os.name == "nt" else ":"
    cp_str = sep.join(chain["classpath"])
    player_uuid = offline_uuid(username)

    replacements = {
        "${auth_player_name}": username,
        "${version_name}": ver_json.stem,
        "${game_directory}": str(client_dir),
        "${assets_root}": chain["assets_dir"],
        "${assets_index_name}": chain["asset_index"],
        "${auth_uuid}": player_uuid,
        "${auth_access_token}": "0",
        "${clientid}": "0",
        "${auth_xuid}": "0",
        "${user_type}": "msa",
        "${version_type}": core_id,
        "${natives_directory}": chain["natives_dir"],
        "${launcher_name}": "MinecraftClientManager",
        "${launcher_version}": "4.3",
        "${classpath}": cp_str,
        "${library_directory}": str(client_dir / "libraries"),
        "${classpath_separator}": sep,
        "${resolution_width}": "1280",
        "${resolution_height}": "720",
        "${quickPlayPath}": "",
        "${quickPlaySingleplayer}": "",
        "${quickPlayMultiplayer}": "",
        "${quickPlayRealms}": "",
    }

    def subst(arg):
        for k, v in replacements.items():
            arg = arg.replace(k, v)
        return arg

    resolved_jvm = [subst(a) for a in chain["jvm_args"] if not a.startswith("-Dminecraft.launcher.")]
    if "-cp" not in resolved_jvm and "-classpath" not in resolved_jvm:
        resolved_jvm.extend(["-cp", cp_str])

    ram_gb = float(info.get("ram_gb", 4))
    ram_mb = int(round(ram_gb * 1024))

    if chain["game_args"]:
        raw_game = [subst(a) for a in chain["game_args"]]
    else:
        raw_game = [
            "--username", username,
            "--version", ver_json.stem,
            "--gameDir", str(client_dir),
            "--assetsDir", chain["assets_dir"],
            "--assetIndex", chain["asset_index"],
            "--uuid", player_uuid,
            "--accessToken", "0",
            "--userType", "msa",
            "--versionType", core_id,
        ]

    resolved_game = []
    i = 0
    while i < len(raw_game):
        arg = raw_game[i]
        if arg == "--demo":
            i += 1
            continue
        if i + 1 < len(raw_game) and (
            raw_game[i + 1] == "" or ("${" in raw_game[i + 1] and "}" in raw_game[i + 1])
        ):
            i += 2
            continue
        if "${" in arg and "}" in arg:
            i += 1
            continue
        resolved_game.append(arg)
        i += 1

    cmd = [
        java_path,
        f"-Xms{ram_mb}M",
        f"-Xmx{ram_mb}M",
        "-XX:+UseG1GC",
        *resolved_jvm,
        chain["main_class"],
        *resolved_game,
    ]

    clear()
    print("=" * 70)
    print("ЗАПУСК КЛИЕНТА MINECRAFT")
    print("=" * 70)
    print(f"Клиент : {info.get('name', client_dir.name)}")
    print(f"Ник    : {username} ({player_uuid})")
    print(f"Версия : {mc_version} [{core_id} {info.get('core_version', '')}]")
    print(f"ОЗУ    : {ram_gb} GB")
    print(f"Папка  : {client_dir}")
    print("=" * 70 + "\n")

    try:
        res = run_java_with_path_recovery(cmd, cwd=client_dir)
        print(f"\nКлиент завершил работу с кодом: {res.returncode}")
    except KeyboardInterrupt:
        print("\nПрервано.")
    except Exception as e:
        print(f"\nОшибка запуска: {e}")

    pause()


def load_client_info(client_dir):
    p = client_dir / "client-info.json"
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
        data["_dir"] = client_dir
        current_dir = str(client_dir.resolve())
        if data.get("client_dir") != current_dir:
            data["client_dir"] = current_dir
            p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return data
    except Exception:
        return None


def get_clients():
    CLIENTS_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for p in CLIENTS_DIR.iterdir():
        if p.is_dir():
            info = load_client_info(p)
            if info:
                items.append(info)
    items.sort(key=lambda x: str(x.get("name", "")).lower())
    return items


def create_client_wizard():
    clear()
    print("=" * 70)
    print("СОЗДАНИЕ КЛИЕНТА MINECRAFT")
    print("=" * 70)

    mc_version = ask("\nВерсия Minecraft [1.21.1]: ", "1.21.1")
    if not mc_version:
        return

    print(f"\nПоиск ядер для {mc_version}...")
    cores = discover_cores(mc_version, include_server_only=False)
    if not cores:
        print(f"Ядра для {mc_version} не найдены.")
        pause()
        return

    core = choose_from_list(f"Ядро для {mc_version}:", cores, lambda x: x["name"])
    if not core:
        return

    core_version = pick_core_version(core)

    java_req = get_java_version(mc_version)
    javas = discover_system_javas()
    if not javas:
        print("\nJava в системе не найдена!")
        pause()
        return

    j_item = choose_from_list(
        f"Выбери Java (рекомендуется Java {java_req or 'любая'}):",
        javas,
        lambda j: f"Java {j['version']} ({j['path']})",
    )
    if not j_item:
        return

    try:
        ram_gb = float((ask("\nОЗУ в ГБ [4]: ", "4") or "4").replace(",", "."))
    except ValueError:
        print("Нужно число (например 4 или 3.5).")
        pause()
        return
    if ram_gb <= 0:
        print("ОЗУ должно быть больше 0.")
        pause()
        return
    default_name = f"{mc_version}_{core['name']}_{core_version}"
    name = safe_name(ask(f"\nНазвание клиента [{default_name}]: ", default_name))

    try:
        c_dir = install_client(
            name=name,
            mc_version=mc_version,
            core_id=core["id"],
            core_version=core_version,
            java_ver=j_item["version"],
            java_path=j_item["path"],
            ram_gb=ram_gb,
        )
        print(f"\nКлиент установлен в: {c_dir.resolve()}")
        info = load_client_info(c_dir)
        if info:
            nick = ask("Ник для запуска [marginal229]: ", "marginal229")
            launch_client(info, username=nick)
    except Exception as e:
        print(f"\nОшибка установки клиента: {e}")
        pause()


def save_client_info(info):
    client_dir = Path(info["_dir"])
    data = {k: v for k, v in info.items() if not k.startswith("_")}
    (client_dir / "client-info.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def edit_client_info(info):
    client_dir = Path(info["_dir"])
    while True:
        clear()
        print("=" * 70)
        print("РЕДАКТИРОВАНИЕ КЛИЕНТА")
        print("=" * 70)
        print(f"[1] Название : {info.get('name', client_dir.name)}")
        print(f"[2] ОЗУ (GB) : {info.get('ram_gb', 4)}")
        print(f"[3] Java     : {info.get('java_path', 'java')}")
        print("[0] Назад\n")

        ch = input("> ").strip().lower()
        if ch == "1":
            info["name"] = safe_name(ask("Название клиента: ", info.get("name", client_dir.name)))
            save_client_info(info)
        elif ch == "2":
            try:
                val = float((ask("ОЗУ в ГБ [4]: ", str(info.get("ram_gb", 4))) or "4").replace(",", "."))
            except ValueError:
                print("Нужно число (например 4 или 3.5).")
                pause()
                continue
            if val <= 0:
                print("ОЗУ должно быть больше 0.")
                pause()
                continue
            info["ram_gb"] = val
            save_client_info(info)
        elif ch == "3":
            info["java_path"] = ask("Путь к Java: ", info.get("java_path", "java"))
            save_client_info(info)
        elif ch == "0":
            return


def client_menu(info):
    client_dir = Path(info["_dir"])
    while True:
        clear()
        print("=" * 70)
        print("УПРАВЛЕНИЕ КЛИЕНТОМ")
        print("=" * 70)
        print(f"Название : {info.get('name', client_dir.name)}")
        print(f"Версия   : {info.get('minecraft_version')} | {info.get('core')} {info.get('core_version')}")
        print(f"ОЗУ      : {info.get('ram_gb')} GB")
        print(f"Папка    : {client_dir}\n")
        print("[1] Запустить клиент")
        print("[2] Путь к папке клиента")
        print("[3] Путь к папке mods")
        print("[E] Редактировать")
        print("[4] Удалить клиент")
        print("[0] Назад\n")

        ch = input("> ").strip()
        if ch == "1":
            nick = ask("Ник для запуска [marginal229]: ", "marginal229")
            launch_client(info, username=nick)
        elif ch == "2":
            print(f"\n{client_dir.resolve()}")
            pause()
        elif ch == "3":
            mods_dir = client_dir / "mods"
            mods_dir.mkdir(exist_ok=True)
            print(f"\n{mods_dir.resolve()}")
            pause()
        elif ch.lower() in ("e", "edit"):
            edit_client_info(info)
        elif ch == "4":
            shutil.rmtree(client_dir, ignore_errors=True)
            return
        elif ch == "0":
            return


def clients_manager():
    CLIENTS_DIR.mkdir(parents=True, exist_ok=True)
    while True:
        clear()
        clients = get_clients()
        print("=" * 70)
        print("КЛИЕНТЫ MINECRAFT")
        print("=" * 70 + "\n")

        if clients:
            for i, c in enumerate(clients, 1):
                print(f"[{i}] {c['name']} | {c['minecraft_version']} | {c['core']} {c['core_version']} | {c['ram_gb']}GB")
            print("\n[N] + Создать клиент")
            print("[R] ↻ Обновить")
            print("[0] Назад\n")
        else:
            print("Клиентов пока нет.\n")
            print("[1] + Создать клиент")
            print("[0] Назад\n")

        ch = input("> ").strip().lower()
        if ch == "0":
            return
        if ch in ("r", "refresh"):
            continue
        if ch in ("n", "new") or (not clients and ch == "1"):
            create_client_wizard()
            continue
        try:
            idx = int(ch) - 1
            if 0 <= idx < len(clients):
                client_menu(clients[idx])
        except ValueError:
            pass


# =========================
# Server logic
# =========================

def write_eula(server_dir):
    (server_dir / "eula.txt").write_text("eula=true\n", encoding="utf-8")


def write_server_properties(server_dir, port=25565, online_mode=False):
    path = server_dir / "server.properties"
    defaults = {
        "motd": "Minecraft Server",
        "server-port": str(port),
        "online-mode": "true" if online_mode else "false",
        "difficulty": "easy",
        "gamemode": "survival",
        "max-players": "20",
        "view-distance": "10",
        "simulation-distance": "10",
        "enable-command-block": "false",
        "pvp": "true",
    }
    path.write_text("\n".join(f"{k}={v}" for k, v in defaults.items()) + "\n", encoding="utf-8")


def write_jvm_args(server_dir, ram_gb=4):
    ram_mb = int(round(float(ram_gb) * 1024))
    (server_dir / "user_jvm_args.txt").write_text(
        f"-Xms{ram_mb}M\n"
        f"-Xmx{ram_mb}M\n"
        "-XX:+UseG1GC\n"
        "-XX:+ParallelRefProcEnabled\n"
        "-XX:MaxGCPauseMillis=200\n",
        encoding="utf-8",
    )


def write_server_start_scripts(server_dir, core_id, java_path="java"):
    java_bin = f'"{java_path}"' if " " in java_path else java_path
    java_dir = str(Path(java_path).resolve().parent)
    if core_id in ("forge", "neoforge"):
        # Forge/NeoForge создают собственные run.sh/run.bat. Подставляем каталог
        # актуальной Java в PATH, чтобы их внутренние скрипты не искали Java
        # по старому пути с другой машины.
        sh = (
            "#!/bin/sh\n"
            "cd \"$(dirname \"$0\")\"\n"
            f"PATH=\"{java_dir}:$PATH\"; export PATH\n"
            "exec ./run.sh nogui\n"
        )
        bat = (
            "@echo off\n"
            "cd /d \"%~dp0\"\n"
            f"set \"PATH={java_dir};%PATH%\"\n"
            "call run.bat nogui\n"
        )
    else:
        sh = f"#!/bin/sh\ncd \"$(dirname \"$0\")\"\nexec {java_bin} @user_jvm_args.txt -jar server.jar nogui\n"
        bat = f"@echo off\ncd /d \"%~dp0\"\n{java_bin} @user_jvm_args.txt -jar server.jar nogui\n"

    sh_path = server_dir / "start.sh"
    bat_path = server_dir / "start.bat"
    sh_path.write_text(sh, encoding="utf-8", newline="\n")
    bat_path.write_text(bat, encoding="utf-8", newline="\r\n")
    make_executable(sh_path)


def install_server(name, mc_version, core_id, core_version, java_ver, java_path, ram_gb=4, online_mode=False):
    java_path = resolve_java_path(java_path, java_ver)
    server_dir = SERVERS_DIR / safe_name(name)
    if server_dir.exists() and any(server_dir.iterdir()):
        raise RuntimeError(f"Папка сервера уже существует:\n{server_dir}")

    server_dir.mkdir(parents=True, exist_ok=True)
    (server_dir / "mods").mkdir(exist_ok=True)
    (server_dir / "plugins").mkdir(exist_ok=True)

    print()
    if core_id == "vanilla":
        meta_item = get_minecraft_version(mc_version)
        if not meta_item:
            raise RuntimeError("Minecraft версия не найдена.")
        v_data = http_json(meta_item["url"])
        srv = v_data.get("downloads", {}).get("server")
        if not srv:
            raise RuntimeError("Для этой версии нет server.jar.")
        download_file_with_bar(srv["url"], server_dir / "server.jar", label="Скачивание Vanilla")

    elif core_id == "fabric":
        installers = get_fabric_installers()
        if not installers:
            raise RuntimeError("Не удалось получить Fabric Installer.")
        url = (
            f"{FABRIC_META}/versions/loader/"
            f"{urllib.parse.quote(mc_version)}/"
            f"{urllib.parse.quote(core_version)}/"
            f"{urllib.parse.quote(installers[0])}/server/jar"
        )
        download_file_with_bar(url, server_dir / "server.jar", label="Скачивание Fabric")

    elif core_id == "forge":
        installer = server_dir / "forge-installer.jar"
        download_file_with_bar(forge_installer_url(mc_version, core_version), installer, label="Скачивание Forge")
        print("Установка Forge сервера...")
        res = run_java_with_path_recovery([java_path, "-jar", installer.name, "--installServer"], cwd=server_dir, stdout=subprocess.DEVNULL)
        installer.unlink(missing_ok=True)
        if res.returncode != 0:
            raise RuntimeError(f"Forge installer завершился с кодом {res.returncode}")

    elif core_id == "neoforge":
        installer = server_dir / "neoforge-installer.jar"
        download_file_with_bar(neoforge_download_url(mc_version, core_version), installer, label="Скачивание NeoForge")
        print("Установка NeoForge сервера...")
        res = run_java_with_path_recovery([java_path, "-jar", installer.name, "--installServer"], cwd=server_dir, stdout=subprocess.DEVNULL)
        installer.unlink(missing_ok=True)
        if res.returncode != 0:
            raise RuntimeError(f"NeoForge installer завершился с кодом {res.returncode}")

    elif core_id == "paper":
        download_file_with_bar(paper_jar_url(mc_version, int(core_version)), server_dir / "server.jar", label="Скачивание Paper")

    elif core_id == "purpur":
        download_file_with_bar(purpur_jar_url(mc_version, core_version), server_dir / "server.jar", label="Скачивание Purpur")

    else:
        raise RuntimeError(f"Неизвестное ядро: {core_id}")

    write_eula(server_dir)
    write_server_properties(server_dir, online_mode=online_mode)
    write_jvm_args(server_dir, ram_gb)
    write_server_start_scripts(server_dir, core_id, java_path)

    info = {
        "name": name,
        "minecraft_version": mc_version,
        "core": core_id,
        "core_version": core_version,
        "java_version": java_ver,
        "java_path": java_path,
        "ram_gb": ram_gb,
        "online_mode": online_mode,
        "server_dir": str(server_dir.resolve()),
    }
    (server_dir / "server-info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    return server_dir


def launch_server(info):
    server_dir = Path(info["_dir"]).resolve()
    server_dir.mkdir(parents=True, exist_ok=True)
    java_path = resolve_java_path(info.get("java_path", "java"), info.get("java_version"))
    if info.get("java_path") != java_path:
        info["java_path"] = java_path
        info["server_dir"] = str(server_dir)
        save_server_info(info)
    write_server_start_scripts(server_dir, info.get("core", "vanilla"), java_path)
    cmd = ["cmd.exe", "/c", "start.bat"] if os.name == "nt" else ["/bin/sh", "start.sh"]

    clear()
    print("=" * 70)
    print("ЗАПУСК СЕРВЕРА MINECRAFT")
    print("=" * 70)
    print(f"Сервер : {info.get('name', server_dir.name)}")
    print(f"Версия : {info.get('minecraft_version')} [{info.get('core')} {info.get('core_version', '')}]")
    print(f"ОЗУ    : {info.get('ram_gb')} GB")
    print(f"Папка  : {server_dir}")
    print("=" * 70 + "\n")

    try:
        res = subprocess.run(cmd, cwd=server_dir, stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr)
        print(f"\nСервер остановлен (код: {res.returncode})")
    except FileNotFoundError:
        try:
            server_dir.mkdir(parents=True, exist_ok=True)
            java_path = resolve_java_path(None)
            info["java_path"] = java_path
            info["server_dir"] = str(server_dir)
            save_server_info(info)
            write_server_start_scripts(server_dir, info.get("core", "vanilla"), java_path)
            res = subprocess.run(cmd, cwd=server_dir, stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr)
            print(f"\nСервер остановлен (код: {res.returncode})")
        except Exception as e:
            print(f"\nОшибка запуска: {e}")
    except KeyboardInterrupt:
        print("\nПрервано.")
    except Exception as e:
        print(f"\nОшибка запуска: {e}")

    pause()


def load_server_info(server_dir):
    p = server_dir / "server-info.json"
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
        data["_dir"] = server_dir
        current_dir = str(server_dir.resolve())
        if data.get("server_dir") != current_dir:
            data["server_dir"] = current_dir
            p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return data
    except Exception:
        return None


def get_servers():
    SERVERS_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for p in SERVERS_DIR.iterdir():
        if p.is_dir():
            info = load_server_info(p)
            if info:
                items.append(info)
    items.sort(key=lambda x: str(x.get("name", "")).lower())
    return items


def create_server_wizard():
    clear()
    print("=" * 70)
    print("СОЗДАНИЕ СЕРВЕРА MINECRAFT")
    print("=" * 70)

    mc_version = ask("\nВерсия Minecraft [1.21.1]: ", "1.21.1")
    if not mc_version:
        return

    print(f"\nПоиск ядер для {mc_version}...")
    cores = discover_cores(mc_version, include_server_only=True)
    if not cores:
        print(f"Ядра для {mc_version} не найдены.")
        pause()
        return

    core = choose_from_list(f"Ядро для {mc_version}:", cores, lambda x: x["name"])
    if not core:
        return

    core_version = pick_core_version(core)

    java_req = get_java_version(mc_version)
    javas = discover_system_javas()
    if not javas:
        print("\nJava в системе не найдена!")
        pause()
        return

    j_item = choose_from_list(
        f"Выбери Java (рекомендуется Java {java_req or 'любая'}):",
        javas,
        lambda j: f"Java {j['version']} ({j['path']})",
    )
    if not j_item:
        return

    try:
        ram_gb = float((ask("\nОЗУ в ГБ [4]: ", "4") or "4").replace(",", "."))
    except ValueError:
        print("Нужно число (например 4 или 3.5).")
        pause()
        return
    if ram_gb <= 0:
        print("ОЗУ должно быть больше 0.")
        pause()
        return
    online_ans = ask("Online-mode (y/n) [n]: ", "n").lower()
    online_mode = online_ans in ("y", "yes", "true", "1")
    default_name = f"{mc_version}_{core['name']}_{core_version}"
    name = safe_name(ask(f"\nНазвание сервера [{default_name}]: ", default_name))

    try:
        s_dir = install_server(
            name=name,
            mc_version=mc_version,
            core_id=core["id"],
            core_version=core_version,
            java_ver=j_item["version"],
            java_path=j_item["path"],
            ram_gb=ram_gb,
            online_mode=online_mode,
        )
        print(f"\nСервер установлен в: {s_dir.resolve()}")
        info = load_server_info(s_dir)
        if info:
            launch_server(info)
    except Exception as e:
        print(f"\nОшибка установки сервера: {e}")
        pause()


def save_server_info(info):
    server_dir = Path(info["_dir"])
    data = {k: v for k, v in info.items() if not k.startswith("_")}
    (server_dir / "server-info.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def update_server_property(server_dir, key, value):
    path = server_dir / "server.properties"
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    for i, line in enumerate(lines):
        if line.split("=", 1)[0] == key:
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def apply_server_info(info):
    server_dir = Path(info["_dir"])
    save_server_info(info)
    write_jvm_args(server_dir, info.get("ram_gb", 4))
    update_server_property(server_dir, "online-mode", "true" if info.get("online_mode") else "false")
    write_server_start_scripts(server_dir, info.get("core", "vanilla"), info.get("java_path", "java"))


def edit_server_info(info):
    server_dir = Path(info["_dir"])
    while True:
        clear()
        print("=" * 70)
        print("РЕДАКТИРОВАНИЕ СЕРВЕРА")
        print("=" * 70)
        print(f"[1] Название    : {info.get('name', server_dir.name)}")
        print(f"[2] ОЗУ (GB)    : {info.get('ram_gb', 4)}")
        print(f"[3] Online-mode : {info.get('online_mode', False)}")
        print(f"[4] Java        : {info.get('java_path', 'java')}")
        print("[0] Назад\n")

        ch = input("> ").strip().lower()
        if ch == "1":
            info["name"] = safe_name(ask("Название сервера: ", info.get("name", server_dir.name)))
            apply_server_info(info)
        elif ch == "2":
            try:
                val = float((ask("ОЗУ в ГБ [4]: ", str(info.get("ram_gb", 4))) or "4").replace(",", "."))
            except ValueError:
                print("Нужно число (например 4 или 3.5).")
                pause()
                continue
            if val <= 0:
                print("ОЗУ должно быть больше 0.")
                pause()
                continue
            info["ram_gb"] = val
            apply_server_info(info)
        elif ch == "3":
            ans = ask("Online-mode (y/n) [n]: ", "y" if info.get("online_mode") else "n").lower()
            info["online_mode"] = ans in ("y", "yes", "true", "1")
            apply_server_info(info)
        elif ch == "4":
            info["java_path"] = ask("Путь к Java: ", info.get("java_path", "java"))
            apply_server_info(info)
        elif ch == "0":
            return


def server_menu(info):
    server_dir = Path(info["_dir"])
    while True:
        clear()
        print("=" * 70)
        print("УПРАВЛЕНИЕ СЕРВЕРОМ")
        print("=" * 70)
        print(f"Название : {info.get('name', server_dir.name)}")
        print(f"Версия   : {info.get('minecraft_version')} | {info.get('core')} {info.get('core_version')}")
        print(f"ОЗУ      : {info.get('ram_gb')} GB")
        print(f"Папка    : {server_dir}\n")
        print("[1] Запустить сервер")
        print("[2] Путь к папке сервера")
        print("[3] Путь к папке mods")
        print("[E] Редактировать")
        print("[4] Удалить сервер")
        print("[0] Назад\n")

        ch = input("> ").strip()
        if ch == "1":
            launch_server(info)
        elif ch == "2":
            print(f"\n{server_dir.resolve()}")
            pause()
        elif ch == "3":
            mods_dir = server_dir / "mods"
            mods_dir.mkdir(exist_ok=True)
            print(f"\n{mods_dir.resolve()}")
            pause()
        elif ch.lower() in ("e", "edit"):
            edit_server_info(info)
        elif ch == "4":
            shutil.rmtree(server_dir, ignore_errors=True)
            return
        elif ch == "0":
            return


def servers_manager():
    SERVERS_DIR.mkdir(parents=True, exist_ok=True)
    while True:
        clear()
        servers = get_servers()
        print("=" * 70)
        print("СЕРВЕРЫ MINECRAFT")
        print("=" * 70 + "\n")

        if servers:
            for i, s in enumerate(servers, 1):
                print(f"[{i}] {s['name']} | {s['minecraft_version']} | {s['core']} {s['core_version']} | {s['ram_gb']}GB")
            print("\n[N] + Создать сервер")
            print("[R] ↻ Обновить")
            print("[0] Назад\n")
        else:
            print("Серверов пока нет.\n")
            print("[1] + Создать сервер")
            print("[0] Назад\n")

        ch = input("> ").strip().lower()
        if ch == "0":
            return
        if ch in ("r", "refresh"):
            continue
        if ch in ("n", "new") or (not servers and ch == "1"):
            create_server_wizard()
            continue
        try:
            idx = int(ch) - 1
            if 0 <= idx < len(servers):
                server_menu(servers[idx])
        except ValueError:
            pass


# =========================
# Startup path synchronization
# =========================

def _write_info_json(info_path, data):
    """Сохраняет JSON без внутренних служебных полей менеджера."""
    clean = {k: v for k, v in data.items() if not str(k).startswith("_")}
    info_path.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def refresh_all_paths():
    """Актуализирует пути до показа меню при каждом запуске программы.

    Корень проекта определяется расположением самого .py-файла, поэтому после
    git pull/переноса репозитория на другую ОС папки clients/servers вычисляются
    заново. Абсолютные пути из JSON другой машины не используются.
    """
    global BASE_DIR, CLIENTS_DIR, SERVERS_DIR
    BASE_DIR = Path(__file__).resolve().parent
    CLIENTS_DIR = BASE_DIR / "clients"
    SERVERS_DIR = BASE_DIR / "servers"
    CLIENTS_DIR.mkdir(parents=True, exist_ok=True)
    SERVERS_DIR.mkdir(parents=True, exist_ok=True)

    print("Актуализация путей для текущей системы...")
    print(f"  ОС       : {platform.system()} ({platform.machine()})")
    print(f"  Проект   : {BASE_DIR}")
    print(f"  Клиенты  : {CLIENTS_DIR}")
    print(f"  Серверы  : {SERVERS_DIR}")

    javas = discover_system_javas()
    if javas:
        print("  Java     : " + ", ".join(f"{j['version']} -> {j['path']}" for j in javas))
    else:
        print("  Java     : НЕ НАЙДЕНА")

    updated_clients = 0
    updated_servers = 0
    java_errors = []

    # Обновляем каждый client-info.json, включая java_path и client_dir.
    for client_dir in sorted(CLIENTS_DIR.iterdir()):
        if not client_dir.is_dir():
            continue
        info_path = client_dir / "client-info.json"
        if not info_path.is_file():
            continue
        try:
            info = json.loads(info_path.read_text(encoding="utf-8"))
            info["client_dir"] = str(client_dir.resolve())
            try:
                info["java_path"] = resolve_java_path(info.get("java_path"), info.get("java_version"))
            except Exception as exc:
                java_errors.append(f"Клиент {client_dir.name}: {exc}")
            _write_info_json(info_path, info)
            updated_clients += 1
        except Exception as exc:
            print(f"  [!] Не удалось обновить {info_path}: {exc}")

    # Обновляем каждый server-info.json и пересоздаём оба стартовых файла.
    # На Linux будет использоваться start.sh, на Windows — start.bat;
    # оба файла хранятся рядом и создаются с актуальным Java path текущей ОС.
    for server_dir in sorted(SERVERS_DIR.iterdir()):
        if not server_dir.is_dir():
            continue
        info_path = server_dir / "server-info.json"
        if not info_path.is_file():
            continue
        try:
            info = json.loads(info_path.read_text(encoding="utf-8"))
            info["server_dir"] = str(server_dir.resolve())
            try:
                info["java_path"] = resolve_java_path(info.get("java_path"), info.get("java_version"))
            except Exception as exc:
                java_errors.append(f"Сервер {server_dir.name}: {exc}")
            _write_info_json(info_path, info)
            if info.get("java_path"):
                write_server_start_scripts(server_dir, info.get("core", "vanilla"), info["java_path"])
            updated_servers += 1
        except Exception as exc:
            print(f"  [!] Не удалось обновить {info_path}: {exc}")

    print(f"  Обновлено клиентов: {updated_clients}")
    print(f"  Обновлено серверов: {updated_servers}")
    for error in java_errors:
        print(f"  [!] {error}")
    print("Пути актуализированы.\n")


# =========================
# Main menu
# =========================

def main_menu():
    CLIENTS_DIR.mkdir(parents=True, exist_ok=True)
    SERVERS_DIR.mkdir(parents=True, exist_ok=True)

    while True:
        clear()
        clients_count = len(get_clients())
        servers_count = len(get_servers())

        print("=" * 70)
        print("MINECRAFT CLIENT & SERVER MANAGER")
        print("=" * 70 + "\n")
        print(f"[1] Клиенты ({clients_count})")
        print(f"[2] Серверы ({servers_count})")
        print("[0] Выход\n")

        ch = input("> ").strip()
        if ch == "1":
            clients_manager()
        elif ch == "2":
            servers_manager()
        elif ch == "0":
            clear()
            print("Выход.")
            return


def main():
    try:
        refresh_all_paths()
        main_menu()
    except KeyboardInterrupt:
        print("\n\nВыход.")
        sys.exit(0)


if __name__ == "__main__":
    main()
