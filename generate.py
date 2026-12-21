#!/usr/bin/env python3
"""Генератор статики витрины «AppMarket» (Python, без фреймворков).

Источники данных:
- registry.yaml   — реестр проектов (слаг -> репозиторий);
- GitHub API      — releases/latest: версия, размер, дата, ссылки;
                    releases (все опубликованные): download_count за всё
                    приложение (токен: переменная GITHUB_TOKEN);
- git clone (deep=1) — store.yaml, иконка, screenshots/ каждого проекта;
- команда сборки web-записи (build) — производная статика в каталог вывода.

Инварианты (capabilities store-data-contract / store-catalog):
- битый проект (нет полей, битый YAML) -> skip + warning, сборка НЕ падает;
- файл иконки не найден -> буквенный плейсхолдер (витрина не падает);
- проект без релиза или без ассетов -> полностью скрыт;
- поле platforms/version в store.yaml -> лишнее, но не валит сборку.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import warnings
from datetime import datetime, timezone

from PIL import Image, UnidentifiedImageError

import yaml

REGISTRY_PATH = "registry.yaml"
DEFAULT_OUT_DIR = "_site"
SITE_URL = "https://dziominpavel.github.io"
# Картинка превью ссылки (og:image): Telegram и прочие берут её из meta-тегов
# страницы — без неё превью остаётся текстовым, иконку страницы не показывают.
OG_IMAGE_URL = f"{SITE_URL}/static/img/og-image.png"
OG_IMAGE_WIDTH = 1200
OG_IMAGE_HEIGHT = 630
STOREFRONT_VERSION_PATH = "version"
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
GOATCOUNTER_SITE_ID = "dziominpavel"  # аккаунт владельца (задача 5.3)
SLUG_RE = re.compile(r"^[a-z0-9-]+$")
# Относительный путь к файлу данных внутри клонированного web-источника.
DATA_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
REQUIRED_FIELDS = ("name", "description", "icon")
FORBIDDEN_FIELDS = ("version", "platforms")
GITHUB_API = "https://api.github.com"
# Обход списка релизов для суммарного счётчика скачиваний (привязка к приложению):
# ходим по /repos/{repo}/releases страницами, обрезая очень большие репозитории.
RELEASES_PER_PAGE = 100
MAX_RELEASE_PAGES = 10
# Таймаут команды сборки статики web-записи (build), секунды — как у clone_project.
BUILD_TIMEOUT = 300

# Производные изображений: ширины в px и качество WebP (design D1–D2).
SCREENSHOT_WIDTHS = (540, 1080)
ICON_WIDTHS = (96, 192)
# Контракт screenshots/: опционально, 0–5 изображений (store-data-contract).
MAX_SCREENSHOTS = 5
SCREENSHOT_QUALITY = 80
ICON_QUALITY = 85
WEBP_METHOD = 6

# Авто-детект платформ по маскам ассетов (D5): поле platforms не используется.
PLATFORM_MASKS = (
    ("android", re.compile(r"\.apk$", re.I)),
    ("windows", re.compile(r"\.exe$", re.I)),
    ("windows", re.compile(r"-win.*\.zip$", re.I)),
)
PLATFORM_TITLES = {"android": "Android", "windows": "Windows"}
LETTER_COLORS = ("#2563eb", "#7c3aed", "#059669", "#d97706", "#dc2626", "#0891b2", "#db2777")


# ==========================================================================
# 4.1: реестр + GitHub API
# ==========================================================================

def load_registry(path: str = REGISTRY_PATH) -> list[dict]:
    """Читает registry.yaml: валидирует слаги [a-z0-9-], битые ключи пропускает."""
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    projects = data.get("projects") or {}
    entries: list[dict] = []
    for slug, record in projects.items():
        if not isinstance(slug, str) or not SLUG_RE.match(slug):
            print(f"[WARN] registry: ключ {slug!r} не соответствует [a-z0-9-] — пропущен",
                  file=sys.stderr)
            continue
        repo = record.get("repo") if isinstance(record, dict) else record
        if not isinstance(repo, str) or repo.count("/") != 1:
            print(f"[WARN] registry[{slug}]: некорректный repo {repo!r} — пропущена запись",
                  file=sys.stderr)
            continue
        entries.append({"slug": slug, "repo": repo})
    return entries


def load_web_registry(path: str = REGISTRY_PATH) -> list[dict]:
    """Читает секцию `web:` (D3/D6): slug [a-z0-9-], repo, title, description.

    Опциональные поля: `data` (файл данных рядом со страницей) и `build`
    (команда сборки статики, web-app-build-hook). Битые ключи/поля ->
    skip/warning.
    """
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    web = data.get("web") or {}
    if not isinstance(web, dict):
        print("[WARN] registry: секция web: не маппинг — проигнорирована", file=sys.stderr)
        return []
    entries: list[dict] = []
    for slug, record in web.items():
        if not isinstance(slug, str) or not SLUG_RE.match(slug):
            print(f"[WARN] registry: ключ web-записи {slug!r} не соответствует "
                  f"[a-z0-9-] — пропущен", file=sys.stderr)
            continue
        if not isinstance(record, dict):
            print(f"[WARN] registry[web:{slug}]: запись не маппинг — пропущена",
                  file=sys.stderr)
            continue
        repo = record.get("repo")
        if not isinstance(repo, str) or repo.count("/") != 1:
            print(f"[WARN] registry[web:{slug}]: некорректный repo {repo!r} — "
                  f"запись пропущена", file=sys.stderr)
            continue
        title = record.get("title")
        description = record.get("description")
        if not isinstance(title, str) or not title.strip() or \
                not isinstance(description, str) or not description.strip():
            print(f"[WARN] registry[web:{slug}]: нет title/description — запись "
                  f"пропущена", file=sys.stderr)
            continue
        # Опциональный файл данных (Benchmark: data/index.json) — рядом со
        # страницей; дата карточки берётся из его поля updated (D1/D3).
        data_file = record.get("data")
        if data_file is not None and (not isinstance(data_file, str)
                                      or not DATA_PATH_RE.match(data_file)
                                      or ".." in data_file):
            print(f"[WARN] registry[web:{slug}]: поле data {data_file!r} — "
                  f"игнорируется (ожидается относительный путь)", file=sys.stderr)
            data_file = None
        # Опциональная команда сборки статики (web-app-build-hook, D1/D2):
        # непустая строка; для записи с build папка web/ не требуется.
        build = record.get("build")
        if build is not None and (not isinstance(build, str) or not build.strip()):
            print(f"[WARN] registry[web:{slug}]: поле build {build!r} — "
                  f"игнорируется (ожидается непустая строка)", file=sys.stderr)
            build = None
        if isinstance(build, str):
            build = build.strip()
        entries.append({"slug": slug, "repo": repo,
                        "title": title.strip(), "description": description.strip(),
                        "data": data_file, "build": build})
    return entries


def github_api(path: str, token: str | None = None) -> dict | list:
    req = urllib.request.Request(
        f"{GITHUB_API}{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "store-generator",
            **({"Authorization": f"Bearer {token}"} if token else {}),
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def fetch_latest_release(repo: str, token: str | None = None) -> dict | None:
    """releases/latest или None (404 = релизов нет; прочие ошибки = skip + warning)."""
    try:
        return github_api(f"/repos/{repo}/releases/latest", token)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        print(f"[WARN] {repo}: GitHub API {exc.code} — проект пропущен", file=sys.stderr)
        return None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        print(f"[WARN] {repo}: ошибка запроса ({exc}) — проект пропущен", file=sys.stderr)
        return None


def fetch_all_releases(repo: str, token: str | None = None) -> list[dict] | None:
    """Все опубликованные релизы репозитория для суммы скачиваний (привязка к приложению).

    Пропускает draft (не опубликован — его скачивания не считаются), берёт всё
    остальное, включая prerelease. Обход постраничный, ограничен MAX_RELEASE_PAGES.
    Возвращает None при ошибке сети/JSON/HTTP — вызывающий решает, что делать
    (fallback на счёт последнего релиза); сборка не падает. Молчит: как и
    fetch_path_commit_date, недоступность агрегата — не повод шуметь в логе.
    """
    releases: list[dict] = []
    for page in range(1, MAX_RELEASE_PAGES + 1):
        path = f"/repos/{repo}/releases?per_page={RELEASES_PER_PAGE}&page={page}"
        try:
            batch = github_api(path, token)
        except urllib.error.HTTPError:
            return None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            return None
        if not isinstance(batch, list):
            return None
        releases.extend(r for r in batch if not r.get("draft"))
        if len(batch) < RELEASES_PER_PAGE:  # короткая страница — релизы кончились
            break
    return releases


def sum_download_count(releases: list[dict]) -> int:
    """Сумма download_count по всем ассетам переданных релизов (чистая функция).

    Фильтр draft живёт в fetch_all_releases; здесь — только сложение счётчиков.
    """
    return sum(
        int(asset.get("download_count") or 0)
        for release in releases
        for asset in (release.get("assets") or [])
    )


def release_card(entry: dict, release: dict, downloads: int) -> dict:
    """Карточка данных из последнего релиза: версия, размер, дата, ссылки.

    downloads — суммарный счётчик скачиваний приложения за все релизы,
    вычисляется вызывающим (привязка к приложению, а не к последней версии).
    notes — тело релиза (краткий пользовательский блок изменений из секции
    changelog); источник секции «Что нового» на странице.
    """
    assets = release.get("assets") or []
    return {
        "slug": entry["slug"],
        "repo": entry["repo"],
        "version": (release.get("tag_name") or "").lstrip("v"),
        "size": sum(int(a.get("size") or 0) for a in assets),
        "date": release.get("published_at") or release.get("created_at"),
        "downloads": downloads,
        "url": release.get("html_url"),
        "assets": assets,
        "notes": release.get("body") or "",
    }


# ==========================================================================
# 4.3: авто-детект платформ
# ==========================================================================

def detect_platforms(assets: list[dict]) -> dict[str, list[dict]]:
    """*.apk -> Android, *.exe / *-win*.zip -> Windows; неизвестное игнорируется."""
    platforms: dict[str, list[dict]] = {}
    for asset in assets:
        name = asset.get("name") or ""
        for platform, mask in PLATFORM_MASKS:
            if mask.search(name):
                platforms.setdefault(platform, []).append(asset)
                break
        else:
            print(f"[INFO] ассет {name!r} не распознан — игнорируется", file=sys.stderr)
    return platforms


# ==========================================================================
# 4.2: контракт store.yaml / скриншотов (skip + warning, ноль падений)
# ==========================================================================

def validate_project(project_dir: str, slug: str) -> tuple[dict | None, list[str]]:
    """Валидирует store.yaml. Возвращает (данные | None, проблемы).

    Проблемы -> проект skip'ится. Отсутствие ФАЙЛА иконки проблемой не считается:
    витрина обязана показать буквенный плейсхолдер и не падать (store-catalog).
    """
    problems: list[str] = []
    store_path = os.path.join(project_dir, "store.yaml")
    if not os.path.isfile(store_path):
        return None, [f"{slug}: нет store.yaml"]
    try:
        with open(store_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except yaml.YAMLError as exc:
        return None, [f"{slug}: store.yaml не парсится ({exc})"]
    if not isinstance(data, dict):
        return None, [f"{slug}: store.yaml — не маппинг полей"]

    for field in REQUIRED_FIELDS:
        if not data.get(field):
            problems.append(f"{slug}: нет обязательного поля {field!r}")
    for field in FORBIDDEN_FIELDS:
        if field in data:
            print(f"[WARN] {slug}: лишнее поле {field!r} — значение не используется "
                  f"(версия/платформы берутся из релиза)", file=sys.stderr)

    icon = str(data.get("icon") or "")
    data["_icon_missing"] = bool(icon) and not os.path.isfile(os.path.join(project_dir, icon))
    if data["_icon_missing"]:
        print(f"[WARN] {slug}: файл иконки {icon!r} не найден — будет буквенный плейсхолдер",
              file=sys.stderr)

    # screenshots/ опционален: 0–5 изображений — валидные состояния.
    # Лишние файлы не скрывают приложение: публикуются первые пять.
    shots_dir = os.path.join(project_dir, "screenshots")
    shots = [f for f in sorted(os.listdir(shots_dir))
             if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))] \
        if os.path.isdir(shots_dir) else []
    if len(shots) > MAX_SCREENSHOTS:
        print(f"[WARN] {slug}: скриншотов {len(shots)}, публикуются первые "
              f"{MAX_SCREENSHOTS}", file=sys.stderr)
        shots = shots[:MAX_SCREENSHOTS]

    if problems:
        return None, problems
    data["_screenshots"] = shots
    return data, []


# ==========================================================================
# 4.2b: производные изображений (WebP до рендера HTML, ноль падений)
# ==========================================================================

def _save_webp_variants(src: str, targets: tuple[int, ...], app_out: str,
                        rel_stem: str, *, quality: int, mode: str,
                        slug: str, label: str) -> list[dict]:
    """Сохраняет WebP-варианты шириной из targets (без апскейла).

    Возвращает [{"name", "width", "height"}] относительно app_out. Битый
    или нечитаемый файл -> [] и WARN: сборка продолжается (design D7).
    """
    saved: list[dict] = []
    image = None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(src) as opened:
                opened.load()
                image = opened.convert(mode)
        for target in targets:
            width = min(int(target), image.width)
            if any(variant["width"] == width for variant in saved):
                continue
            height = max(1, round(image.height * width / image.width))
            rel = f"{rel_stem}-{width}.webp"
            dest = os.path.join(app_out, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            tmp = dest + ".tmp"
            resized = image.resize((width, height), Image.Resampling.LANCZOS)
            try:
                resized.save(tmp, format="WEBP", quality=quality,
                             method=WEBP_METHOD)
                os.replace(tmp, dest)
            finally:
                resized.close()
                if os.path.exists(tmp):
                    os.remove(tmp)
            saved.append({"name": rel, "width": width, "height": height})
        return saved
    except (UnidentifiedImageError, OSError, ValueError,
            Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        for variant in saved:
            try:
                os.remove(os.path.join(app_out, variant["name"]))
            except OSError:
                pass
        print(f"[WARN] {slug}: {label} {os.path.basename(src)!r} не читается — "
              f"пропуск ({exc})", file=sys.stderr)
        return []
    finally:
        if image is not None:
            image.close()


def prepare_card_images(card: dict, out_dir: str) -> None:
    """Готовит производные карточки в out_dir/<slug> до рендера HTML.

    В карточку складываются icon_variants и previews: разметка использует
    только готовые производные, исходные файлы в _site не копируются.
    """
    slug = card["slug"]
    app_out = os.path.join(out_dir, slug)
    os.makedirs(app_out, exist_ok=True)
    card["icon_variants"] = []

    icon = str(card["store"].get("icon") or "")
    if icon and not card.get("icon_missing"):
        src = os.path.join(card["project_dir"], icon)
        if os.path.isfile(src):
            card["icon_variants"] = _save_webp_variants(
                src, ICON_WIDTHS, app_out, "icon", quality=ICON_QUALITY,
                mode="RGBA", slug=slug, label="иконка")

    previews: list[dict] = []
    shots_dir = os.path.join(card["project_dir"], "screenshots")
    for index, shot in enumerate(card.get("screenshots") or [], start=1):
        src = os.path.join(shots_dir, shot)
        if not os.path.isfile(src):
            print(f"[WARN] {slug}: скриншот {shot!r} не найден — пропуск",
                  file=sys.stderr)
            continue
        variants = _save_webp_variants(
            src, SCREENSHOT_WIDTHS, app_out, f"screenshots/shot-{index:02d}",
            quality=SCREENSHOT_QUALITY, mode="RGB", slug=slug,
            label="скриншот")
        if not variants:
            continue
        largest = variants[-1]
        previews.append({
            "variants": variants,
            "width": variants[0]["width"],
            "height": variants[0]["height"],
            "full": largest["name"],
        })
    card["previews"] = previews


def prepare_all_images(cards: list[dict], out_dir: str) -> None:
    """Готовит производные всех карточек до рендера страниц."""
    for card in cards:
        prepare_card_images(card, out_dir)


# ==========================================================================
# Клонирование проектов (файлы контракта — без расхода квоты GitHub API)
# ==========================================================================

def clone_project(repo: str, dest: str, token: str | None = None) -> bool:
    url = f"https://github.com/{repo}.git"
    if token:
        url = f"https://x-access-token:{token}@github.com/{repo}.git"
    try:
        subprocess.run(
            ["git", "clone", "--depth", "1", "--quiet", url, dest],
            check=True, capture_output=True, text=True, timeout=300,
        )
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = getattr(exc, "stderr", None) or exc
        print(f"[WARN] {repo}: clone не удался ({detail}) — проект пропущен", file=sys.stderr)
        return False


def collect_projects(entries: list[dict], token: str | None = None,
                     workdir: str | None = None) -> list[dict]:
    """Собирает данные проектов: контракт (файлы) + релиз (GitHub API).

    workdir — общий каталог клонов; его удаляет вызывающий ПОСЛЕ рендера
    (иконки/скриншоты копируются в витрину из клонов).
    """
    collected: list[dict] = []
    tmp_root = workdir or tempfile.mkdtemp(prefix="store-build-")
    for entry in entries:
        slug, repo = entry["slug"], entry["repo"]
        project_dir = os.path.join(tmp_root, slug)
        if not clone_project(repo, project_dir, token):
            continue
        store, problems = validate_project(project_dir, slug)
        for problem in problems:
            print(f"[WARN] {problem}", file=sys.stderr)
        if store is None:
            continue
        release = fetch_latest_release(repo, token)
        if not release or not release.get("assets"):
            print(f"[INFO] {slug}: релиза нет или он без ассетов — скрыт", file=sys.stderr)
            continue
        # Счётчик скачиваний — за всё приложение (все опубликованные релизы),
        # а не только за последний: привязка к приложению, не к версии.
        all_releases = fetch_all_releases(repo, token)
        if all_releases is None:
            # Список релизов недоступен -> счёт по последнему релизу, без падения.
            print(f"[WARN] {slug}: список релизов недоступен — счётчик по последнему релизу",
                  file=sys.stderr)
            downloads = sum_download_count([release])
        else:
            downloads = sum_download_count(all_releases)
        card = release_card(entry, release, downloads)
        card["store"] = {k: v for k, v in store.items() if not k.startswith("_")}
        card["icon_missing"] = store.get("_icon_missing", False)
        card["screenshots"] = store.get("_screenshots") or []
        card["project_dir"] = project_dir
        card["platforms"] = detect_platforms(card["assets"])
        if not card["platforms"]:
            print(f"[WARN] {slug}: ни один ассет не распознан — скрыт", file=sys.stderr)
            continue
        collected.append(card)
    if workdir is None:
        # Вызывающий не просил каталог — удаляем сами (рендер из него невозможен).
        shutil.rmtree(tmp_root, ignore_errors=True)
    return collected


def fetch_path_commit_date(repo: str, path: str,
                           token: str | None = None) -> str | None:
    """Дата последнего коммита, тронувшего path (GitHub API commits?path=...).

    Сбой/пусто -> None и без вывода: что делать с None, решает вызывающий —
    для web/ предупреждение печатает fetch_web_commit_date, для сверки
    updated недоступность коммит-даты не повод шуметь в логе (design D4).
    """
    try:
        commits = github_api(f"/repos/{repo}/commits?path={path}&per_page=1", token)
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError,
            json.JSONDecodeError):
        return None
    if not isinstance(commits, list) or not commits:
        return None
    commit = (commits[0].get("commit") or {}) if isinstance(commits[0], dict) else {}
    date = (commit.get("committer") or {}).get("date") or (commit.get("author") or {}).get("date")
    return str(date) if date else None


def fetch_web_commit_date(repo: str, token: str | None = None) -> str | None:
    """Дата последнего коммита, тронувшего папку web/ источника.

    GitHub API: commits?path=web. 404/пусто/сбой -> None + WARN (вызывающий
    включает fallback). Сборка при этом НЕ падает.
    """
    date = fetch_path_commit_date(repo, "web", token)
    if date is None:
        print(f"[WARN] {repo}: коммит-дата web/ недоступна "
              f"(сбой GitHub API или пустой ответ) — используется fallback",
              file=sys.stderr)
    return date


def check_data_updated_consistency(slug: str, repo: str, data_file: str,
                                   updated: str,
                                   token: str | None = None) -> None:
    """Сверка updated с последним коммитом файла данных (наблюдательная).

    Расхождение календарных дат UTC -> WARN: дата карточки, статика и код
    возврата сборки не меняются — источником даты остаётся updated.
    Коммит-дата недоступна или значение не-ISO -> сверка пропускается.
    """
    commit_date = fetch_path_commit_date(repo, data_file, token)
    if commit_date is None:
        return
    updated_day, commit_day = str(updated)[:10], str(commit_date)[:10]
    if updated_day == commit_day:
        return
    try:
        # не-ISO значения сравнивать не с чем — сверка пропускается молча
        for value in (updated_day, commit_day):
            datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return
    print(f"[WARN] {slug}: updated={updated} в {data_file}, а последний коммит "
          f"файла — {commit_day} — дата карточки не соответствует данным",
          file=sys.stderr)


def head_commit_date(project_dir: str) -> str | None:
    """Дата HEAD уже склонированного репо (fallback, без сети)."""
    try:
        out = subprocess.run(
            ["git", "log", "-1", "--format=%cI"],
            cwd=project_dir, capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def run_build_command(slug: str, command: str, project_dir: str, out_dir: str,
                      timeout: int = BUILD_TIMEOUT) -> bool:
    """Исполняет команду сборки статики записи web: (D2/D3).

    cwd — корень клона, каталог вывода передаётся аргументом --out.
    Успех — код 0 и index.html в каталоге вывода. Любой провал печатает
    предупреждение со слагом (для ненулевого кода — с хвостом вывода)
    и возвращает False: запись пропускается, сборка витрины не падает.
    """
    try:
        args = shlex.split(command)
    except ValueError as exc:
        print(f"[WARN] {slug}: команда сборки {command!r} не разобрана "
              f"({exc}) — запись пропущена", file=sys.stderr)
        return False
    if not args:
        print(f"[WARN] {slug}: команда сборки пуста — запись пропущена",
              file=sys.stderr)
        return False
    os.makedirs(out_dir, exist_ok=True)
    try:
        proc = subprocess.run(
            args + ["--out", out_dir], cwd=project_dir,
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        detail = (f"таймаут {timeout} с"
                  if isinstance(exc, subprocess.TimeoutExpired) else exc)
        print(f"[WARN] {slug}: сборка {command!r} не завершилась ({detail}) — "
              f"запись пропущена", file=sys.stderr)
        return False
    if proc.returncode != 0:
        tail = "\n".join(((proc.stdout or "") + (proc.stderr or "")).splitlines()[-20:])
        print(f"[WARN] {slug}: сборка {command!r} завершилась с кодом "
              f"{proc.returncode} — запись пропущена"
              + (f"\n{tail}" if tail else ""), file=sys.stderr)
        return False
    if not os.path.isfile(os.path.join(out_dir, "index.html")):
        print(f"[WARN] {slug}: сборка {command!r} не оставила index.html "
              f"в каталоге вывода — запись пропущена", file=sys.stderr)
        return False
    return True


def collect_web_projects(entries: list[dict], token: str | None = None,
                         workdir: str | None = None,
                         build_timeout: int = BUILD_TIMEOUT) -> list[dict]:
    """Собирает web-записи (D1/D6): клон источника + контракт статики.

    Источник статики — папка web/ либо результат команды сборки `build`
    (приоритет у build, D2). Успехом считается наличие index.html в выбранном
    источнике — из него потом растут страница, карточка на главной и URL
    в sitemap (skip + warning при неудаче).
    """
    collected: list[dict] = []
    tmp_root = workdir or tempfile.mkdtemp(prefix="web-build-")
    for entry in entries:
        slug = entry["slug"]
        # web-клон в отдельном пространстве имён: slug может совпадать
        # с записью секции projects (instagram-tracker).
        project_dir = os.path.join(tmp_root, f"web-{slug}")
        if not clone_project(entry["repo"], project_dir, token):
            continue
        build = entry.get("build")
        if build:
            # Каталог вывода — временный, вне клона (D2): команда пишет статику
            # туда, дальше он публикуется вместо папки web/.
            web_dir = os.path.join(tmp_root, f"web-{slug}-out")
            if not run_build_command(slug, build, project_dir, web_dir,
                                     timeout=build_timeout):
                continue
        else:
            web_dir = os.path.join(project_dir, "web")
            if not os.path.isfile(os.path.join(web_dir, "index.html")):
                print(f"[WARN] {entry['repo']}: в web/ нет index.html — "
                      f"веб-приложение {slug!r} пропущено", file=sys.stderr)
                continue

        # Дата обновления. Для записи со сборкой (`build:`) источник
        # обновляется любым коммитом приложения, поэтому дата — HEAD клона;
        # data: остаётся только источником данных страницы. Для записи без
        # build: с data: дата — updated файла данных, иначе — коммит web/.
        # Fallback: дата сборки + WARN.
        date: str | None = None
        data_file = entry.get("data")
        if build:
            date = head_commit_date(project_dir)
            if date is None:
                print(f"[WARN] {slug}: дату HEAD клона получить не удалось — "
                      f"дата берётся как дата сборки", file=sys.stderr)
                date = datetime.now(timezone.utc).date().isoformat()
            if data_file:
                data_path = os.path.join(project_dir, *data_file.split("/"))
                if not os.path.isfile(data_path):
                    print(f"[WARN] {slug}: файл данных {data_file} в источнике "
                          f"нет — не копируется", file=sys.stderr)
                    data_file = None
        elif data_file:
            data_path = os.path.join(project_dir, *data_file.split("/"))
            if os.path.isfile(data_path):
                try:
                    with open(data_path, encoding="utf-8") as fh:
                        updated = json.load(fh).get("updated")
                    if updated:
                        date = str(updated)
                        # Наблюдательная сверка: updated против последнего
                        # коммита файла данных (WARN, без изменения даты).
                        check_data_updated_consistency(
                            slug, entry["repo"], data_file, str(updated), token)
                    else:
                        print(f"[WARN] {slug}: в {data_file} нет поля updated — "
                              f"дата берётся как дата сборки", file=sys.stderr)
                        date = datetime.now(timezone.utc).date().isoformat()
                except (json.JSONDecodeError, OSError, AttributeError) as exc:
                    print(f"[WARN] {slug}: {data_file} не читается ({exc}) — "
                          f"дата берётся как дата сборки", file=sys.stderr)
                    date = datetime.now(timezone.utc).date().isoformat()
            else:
                print(f"[WARN] {slug}: файл данных {data_file} в источнике нет — "
                      f"не копируется, дата — дата сборки", file=sys.stderr)
                data_file = None
                date = datetime.now(timezone.utc).date().isoformat()
        else:
            data_file = None
            date = (fetch_web_commit_date(entry["repo"], token)
                    or head_commit_date(project_dir))
            if date is None:
                print(f"[WARN] {slug}: коммит-дату web/ получить не удалось — "
                      f"дата берётся как дата сборки", file=sys.stderr)
                date = datetime.now(timezone.utc).date().isoformat()

        # Иконка карточки: icon.* в источнике статики — web/ или каталог
        # вывода сборки (опционально; нет — буквенный плейсхолдер).
        icon = next((name for name in sorted(os.listdir(web_dir))
                     if name.startswith("icon.")
                     and name.lower().endswith((".png", ".svg", ".webp", ".jpg", ".jpeg"))),
                    None)

        collected.append({
            "slug": slug,
            "repo": entry["repo"],
            "title": entry["title"],
            "description": entry["description"],
            "date": date,
            "icon": icon,
            "data_file": data_file,
            "project_dir": project_dir,
            "web_dir": web_dir,
        })
        if build:
            print(f"[INFO] web:{slug}: результат сборки готов к публикации",
                  file=sys.stderr)
        else:
            print(f"[INFO] web:{slug}: статика web/ готова к публикации",
                  file=sys.stderr)
    if workdir is None:
        shutil.rmtree(tmp_root, ignore_errors=True)
    return collected


# ==========================================================================
# Оформление: форматирование и разметка
# ==========================================================================

def esc(value) -> str:
    return html.escape(str(value or ""), quote=True)


def fmt_size(size: int) -> str:
    size = float(size)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024 or unit == "ГБ":
            if unit == "Б":
                return f"{size:.0f} {unit}"
            text = f"{size:.1f} {unit}"
            return text.replace(".0 ", " ")
        size /= 1024
    return f"{size:.1f} ГБ"


def fmt_date(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        moment = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            # Календарная дата без таймзоны: astimezone() трактовал бы её как
            # локальное время и при выводе в UTC уводил на день назад.
            return moment.strftime("%d.%m.%Y")
        return moment.astimezone(timezone.utc).strftime("%d.%m.%Y")
    except ValueError:
        return str(iso)


def read_storefront_version(path: str | None = None) -> str | None:
    """Версия витрины из файла version; None + WARN при отсутствии/порче."""
    version_path = path or STOREFRONT_VERSION_PATH
    try:
        with open(version_path, encoding="utf-8") as fh:
            value = fh.read().strip()
    except OSError as exc:
        print(f"[WARN] витрина: не удалось прочитать {version_path} ({exc}) — "
              f"версия не выводится", file=sys.stderr)
        return None
    if not SEMVER_RE.match(value):
        print(f"[WARN] витрина: {version_path} не semver MAJOR.MINOR.PATCH: "
              f"{value!r} — версия не выводится", file=sys.stderr)
        return None
    return value


def storefront_version_html() -> str:
    """Строка версии витрины для низа страницы «О проекте»."""
    version = read_storefront_version()
    if not version:
        return ""
    return (
        '<p class="about-version">Версия витрины: '
        f'{esc(version)} · <a href="https://github.com/dziominpavel/'
        'dziominpavel.github.io/releases" rel="noopener">История версий</a></p>'
    )


def letter_placeholder(name: str, size: str = "48") -> str:
    """Цветная буквенная заглушка по первой букве названия."""
    letter = esc(str(name).strip()[:1].upper() or "?")
    color = LETTER_COLORS[sum(str(name).encode("utf-8")) % len(LETTER_COLORS)]
    return (
        f'<span class="letter letter-{size}" style="background:{color}" '
        f'aria-hidden="true">{letter}</span>'
    )


def _card_icon_shine(html: str) -> str:
    """Обёртка блика вокруг иконки карточки сетки (см. .card-icon-shine в CSS)."""
    return f'<span class="card-icon-shine">{html}</span>'


def app_icon_html(card: dict, css_class: str, size: str = "48", root: str = "") -> str:
    variants = card.get("icon_variants") or []
    if card.get("icon_missing") or not card["store"].get("icon") or not variants:
        return letter_placeholder(card["store"]["name"], size)
    src = f'{root}{card["slug"]}/{variants[0]["name"]}'
    srcset = ", ".join(
        f'{root}{card["slug"]}/{variant["name"]} {variant["width"]}w'
        for variant in variants
    )
    img_sizes = "56px" if css_class == "card-icon" else "96px"
    return (f'<img class="{esc(css_class)}" src="{esc(src)}" '
            f'srcset="{esc(srcset)}" sizes="{img_sizes}" alt="Иконка '
            f'{esc(card["store"]["name"])}" width="{variants[0]["width"]}" '
            f'height="{variants[0]["height"]}">')


SOURCES_SVG = (
    '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M14 5h5v5"/><path d="M19 5l-8 8"/>'
    '<path d="M19 14v4a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h4"/></svg>'
)


def buttons_html(card: dict, *, big: bool = False) -> str:
    """Кнопки скачивания по каждой платформе (варианты ассетов — с именем и размером).

    Первая кнопка — primary CTA, остальные — secondary. Мета (имя файла · размер)
    показывается всегда на странице приложения и на карточке, когда у платформы
    несколько вариантов ассета.
    """
    items = [(platform, asset)
             for platform, assets in card["platforms"].items()
             for asset in assets]
    out = []
    for index, (platform, asset) in enumerate(items):
        name = esc(asset.get("name"))
        url = esc(asset.get("browser_download_url"))
        label = esc(PLATFORM_TITLES[platform])
        size = fmt_size(int(asset.get("size") or 0))
        show_meta = big or len(card["platforms"][platform]) > 1
        kind = "btn-primary" if index == 0 else "btn-secondary"
        cls = f"btn {kind}" + (" btn-lg" if big else "")
        meta = f'<span class="btn-meta">{name} · {size}</span>' if show_meta else ""
        out.append(
            f'<a class="{cls}" href="{url}" download data-platform="{platform}">'
            f'<span class="btn-label">Скачать {label}</span>{meta}</a>'
        )
    return "\n".join(out)


def _card_article(*, platforms: str, head: str, chips: str, desc: str,
                  stats: str, actions: str, detail: str = "") -> str:
    """Единый скелет карточки каталога: head → chips → desc → [stats] → actions.

    Один билдер и для скачиваемых (card_html), и для web (web_card_html):
    обе карточки — один класс .card, различие только в data-platforms и
    контенте слотов. Структура строк задана здесь, в одном месте —
    расхождения компонента исключены. Пустой stats (у web-карточки
    счётчика скачиваний нет) — строка статистики не выводится вовсе,
    а не рисуется пустой параграф."""
    stats_html = f'\n      <p class="card-stats">{stats}</p>' if stats else ""
    # data-detail — только у скачиваемых карточек: маркер для card-modal.js,
    # что в увеличенной карточке нужна ссылка «Подробнее» на /<slug>/.
    detail_attr = f' data-detail="{esc(detail)}"' if detail else ""
    return f"""    <article class="card" data-platforms="{esc(platforms)}"{detail_attr}>
      {head}
      <div class="chips">{chips}</div>
      <p class="card-desc">{esc(desc)}</p>{stats_html}
      <div class="card-actions">
        {actions}
      </div>
    </article>"""


def card_html(card: dict) -> str:
    store = card["store"]
    chips = "".join(
        f'<span class="chip chip-{p}">{esc(PLATFORM_TITLES[p])}</span>'
        for p in card["platforms"]
    )
    repo_url = esc(f"https://github.com/{card['repo']}")
    # Один URL страницы приложения: шапка в сетке и data-detail модалки («Подробнее»).
    detail_url = f"{card['slug']}/"
    head = f"""<a class="card-head" href="{esc(detail_url)}">
        {_card_icon_shine(app_icon_html(card, 'card-icon', '64'))}
        <span class="card-title">
          <span class="card-name">{esc(store['name'])}</span>
          <span class="card-meta">v{esc(card['version'])} · {fmt_size(card['size'])} · обновлено {fmt_date(card['date'])}</span>
        </span>
      </a>"""
    # Дата уже стоит рядом с версией (с подписью), поэтому в строке счётчиков
    # остаётся только счётчик — без второй, не подписанной даты.
    stats = f'<span>Скачиваний: {card["downloads"]:,}</span>'
    actions = f"""{buttons_html(card)}
        <a class="icon-btn" href="{repo_url}" rel="noopener"
           aria-label="Исходники {esc(store['name'])} на GitHub"
           title="Исходники на GitHub">{SOURCES_SVG}</a>"""
    return _card_article(platforms=" ".join(card["platforms"]), head=head,
                         chips=chips, desc=store["description"], stats=stats,
                         actions=actions, detail=detail_url)


def web_icon_html(web_card: dict) -> str:
    """Иконка web-карточки: web/icon.* (уже скопирован в apps/<slug>/) или заглушка."""
    if not web_card.get("icon"):
        return letter_placeholder(web_card["title"], "64")
    src = f'apps/{web_card["slug"]}/{web_card["icon"]}'
    return (f'<img class="card-icon" src="{esc(src)}" alt="Иконка '
            f'{esc(web_card["title"])}" width="96" height="96">')


def web_card_html(web_card: dict) -> str:
    """Карточка веб-приложения (store-web-apps: без версии, размера и счётчика).

    Тот же компонент .card (скелет — _card_article): head → chips → описание →
    действия; отличия — только контент и data-platforms="web" (маркер сегмента
    для фильтра главной). Дата, как и у скачиваемых приложений, живёт
    в card-meta под именем — читается в одном и том же месте обеих карточек;
    строки card-stats нет: счётчика скачиваний у веба не бывает.
    Рендерится в единой ленте по дате вперемешку со скачиваемыми."""
    url = esc(f'apps/{web_card["slug"]}/')
    repo_url = esc(f"https://github.com/{web_card['repo']}")
    head = f"""<a class="card-head" href="{url}">
        {_card_icon_shine(web_icon_html(web_card))}
        <span class="card-title">
          <span class="card-name">{esc(web_card['title'])}</span>
          <span class="card-meta">Обновлено {fmt_date(web_card['date'])}</span>
        </span>
      </a>"""
    stats = ""
    actions = f"""<a class="btn btn-primary" href="{url}">Открыть в браузере</a>
        <a class="icon-btn" href="{repo_url}" rel="noopener"
           aria-label="Исходники {esc(web_card['title'])} на GitHub"
           title="Исходники на GitHub">{SOURCES_SVG}</a>"""
    return _card_article(platforms="web", head=head,
                         chips='<span class="chip chip-web">Web</span>',
                         desc=web_card["description"], stats=stats,
                         actions=actions)


def preview_html() -> str:
    """Секция «Превью» вместо галереи, когда нет ни одного превью.

    HTML/CSS без изображений: честное состояние, theme-aware, ноль байт.
    """
    return (
        '<section class="gallery"><h2>Превью</h2>\n      '
        '<div class="preview-empty">\n        '
        '<svg viewBox="0 0 24 24" width="48" height="48" fill="none" '
        'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<rect x="3" y="5" width="18" height="14" rx="2"/>'
        '<circle cx="8.5" cy="10.5" r="1.5"/>'
        '<path d="m21 15-4.5-4.5L7 20"/></svg>\n        '
        '<p class="preview-empty-title">Скриншоты появятся позже</p>\n        '
        '<p class="preview-empty-text">Приложение уже доступно — описание '
        'и релизы выше.</p>\n      </div>\n    </section>'
    )


def gallery_html(card: dict) -> str:
    previews = card.get("previews") or []
    if not previews:
        return preview_html()
    name = card["store"]["name"]

    def shot_img(preview: dict, index: int, sizes: str, alt: str,
                 cls: str = "") -> str:
        variants = preview["variants"]
        src = variants[0]["name"]
        srcset = ", ".join(
            f'{variant["name"]} {variant["width"]}w' for variant in variants)
        class_attr = f' class="{cls}"' if cls else ""
        return (
            f'<img{class_attr} src="{esc(src)}" srcset="{esc(srcset)}" '
            f'sizes="{esc(sizes)}" '
            f'width="{preview["width"]}" height="{preview["height"]}" '
            f'alt="{esc(alt)}" '
            f'loading="lazy" decoding="async">')

    if len(previews) == 1:
        preview = previews[0]
        item = (
            f'<a class="shot" href="{esc(preview["full"])}" '
            f'target="_blank" rel="noopener">'
            + shot_img(preview, 1,
                       "(max-width: 520px) 90vw, (max-width: 900px) 45vw, 240px",
                       f"Скриншот 1 приложения {name}")
            + "</a>")
        return ('<section class="gallery"><h2>Скриншоты</h2>\n      '
                f'<div class="shots">\n      {item}\n      </div>\n    </section>')

    # Встроенный просмотр (как D1 в Wild Belarus): увеличенная копия сверху,
    # ряд миниатюр снизу; переключение — gallery.js на месте, без JS миниатюры
    # остаются ссылками на полный вариант.
    total = len(previews)
    first = previews[0]
    thumbs = []
    for index, preview in enumerate(previews, start=1):
        alt = f"Скриншот {index} приложения {name}"
        variants = preview["variants"]
        src = variants[0]["name"]
        srcset = ", ".join(
            f'{variant["name"]} {variant["width"]}w' for variant in variants)
        active = " is-active" if index == 1 else ""
        pressed = "true" if index == 1 else "false"
        thumbs.append(
            f'<a class="gallery-thumb{active}" '
            f'href="{esc(preview["full"])}" target="_blank" rel="noopener" '
            f'data-index="{index - 1}" data-src="{esc(src)}" '
            f'data-srcset="{esc(srcset)}" data-width="{preview["width"]}" '
            f'data-height="{preview["height"]}" data-alt="{esc(alt)}" '
            f'aria-label="{esc(alt)}" aria-pressed="{pressed}">'
            + shot_img(preview, index,
                       "(max-width: 600px) 96px, 180px", "")
            + "</a>")
    nav = (
        '<button class="icon-btn gallery-nav gallery-prev" type="button" '
        'aria-label="Предыдущий скриншот"><svg viewBox="0 0 24 24" width="20" '
        'height="20" fill="none" stroke="currentColor" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="m14.5 5.5-6 6.5 6 6.5"/></svg></button>\n      '
        '<button class="icon-btn gallery-nav gallery-next" type="button" '
        'aria-label="Следующий скриншот"><svg viewBox="0 0 24 24" width="20" '
        'height="20" fill="none" stroke="currentColor" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="m9.5 5.5 6 6.5-6 6.5"/></svg></button>')
    main = shot_img(first, 1, "(max-width: 600px) 92vw, 720px",
                    f"Скриншот 1 приложения {name}", cls="gallery-main")
    return (
        '<section class="gallery" data-gallery><h2>Скриншоты</h2>\n'
        '      <div class="gallery-stage">\n'
        f'        <a class="gallery-full" href="{esc(first["full"])}" '
        'target="_blank" rel="noopener" '
        f'aria-label="Открыть скриншот 1 полностью в новой вкладке" '
        'title="Открыть полностью">\n'
        f'          {main}\n'
        '        </a>\n'
        f'        {nav}\n'
        f'        <span class="gallery-count" aria-live="polite">1 / {total}</span>\n'
        '      </div>\n'
        '      <div class="gallery-thumbs">\n'
        + "\n".join(f"        {thumb}" for thumb in thumbs)
        + '\n      </div>\n'
        '    </section>')


# Тело релиза: жирная метка категории целиком -> заголовок блока, буллет ->
# элемент списка, прочие строки -> абзацы (исторические релизы со свободной
# прозой). Всё экранируется: тело — данные внешнего источника.
_LABEL_RE = re.compile(r"^\*\*([^*]+)\*\*$")
_BULLET_RE = re.compile(r"^-\s+(\S.*)$")


def notes_body_html(notes: str) -> str:
    """Тело релиза в HTML: h3 для меток, ul для буллетов, p для прозы."""
    blocks: list[str] = []
    bullets: list[str] = []

    def flush() -> None:
        nonlocal bullets
        if bullets:
            items = "\n        ".join(f"<li>{esc(b)}</li>" for b in bullets)
            blocks.append(f"<ul>\n        {items}\n      </ul>")
            bullets = []

    for line in str(notes or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        label = _LABEL_RE.match(stripped)
        if label:
            flush()
            blocks.append(f"<h3>{esc(label.group(1))}</h3>")
            continue
        bullet = _BULLET_RE.match(stripped)
        if bullet:
            bullets.append(bullet.group(1).strip())
            continue
        flush()
        blocks.append(f"<p>{esc(stripped)}</p>")
    flush()
    return "\n      ".join(blocks)


def whats_new_html(card: dict) -> str:
    """Секция «Что нового»: тело последнего релиза + ссылка на все релизы."""
    notes = card.get("notes") or ""
    if not notes.strip():
        return ""
    body = notes_body_html(notes)
    if not body:
        return ""
    return (f'<section class="whats-new">\n      <h2>Что нового в '
            f'{esc(card["version"])}</h2>\n      {body}\n      '
            f'<p class="sources"><a href="https://github.com/{esc(card["repo"])}/releases" '
            f'rel="noopener">Все изменения</a></p>\n    </section>')


def windows_notice_html(card: dict) -> str:
    if "windows" not in card["platforms"]:
        return ""
    return """<div class="notice">
      <strong>Windows может показать предупреждение.</strong> Файл не подписан
      сертификатом, поэтому SmartScreen или антивирус предупредят при первом запуске —
      это нормально. Код открыт: можно посмотреть и собрать самостоятельно.
    </div>"""


# ==========================================================================
# Шаблоны страниц
# ==========================================================================

BASE_TEMPLATE = """<!DOCTYPE html>
<html lang="ru" data-theme="dark">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title}</title>
  <meta name="description" content="{description}">
  <link rel="canonical" href="{canonical}">
  <meta property="og:title" content="{title}">
  <meta property="og:description" content="{description}">
  <meta property="og:type" content="{og_type}">
  <meta property="og:url" content="{canonical}">
  <meta property="og:site_name" content="AppMarket">
  <meta property="og:image" content="{og_image}">
  <meta property="og:image:width" content="{og_image_width}">
  <meta property="og:image:height" content="{og_image_height}">
  <meta property="og:image:type" content="image/png">
  <meta property="og:image:alt" content="AppMarket">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:image" content="{og_image}">
  <meta name="color-scheme" content="dark light">
  <meta name="theme-color" content="#0a0b10">
  <link rel="icon" type="image/svg+xml" href="{root}favicon.svg">
  <script>try{{var t=localStorage.getItem('theme');var d=document.documentElement;d.dataset.theme=(t==='light'?'light':'dark');d.style.colorScheme=d.dataset.theme;var m=document.querySelector('meta[name=theme-color]');if(m){{m.setAttribute('content',d.dataset.theme==='dark'?'#0a0b10':'#f4f6fa')}}}}catch(e){{}}</script>
  <link rel="stylesheet" href="{root}static/css/style.css">
  {analytics}
</head>
<body>
  <header class="site-header">
    <div class="site-header-inner">
      <a class="brand" href="{root}"><img class="brand-mark" src="{root}static/img/logo.png" alt="" width="30" height="30"><span class="brand-text">AppMarket</span></a>
      <nav class="site-nav" aria-label="Навигация">
        <a href="{root}">Главная</a>
        <a href="{root}about/">О проекте</a>
        <button id="theme-toggle" class="theme-toggle" type="button" aria-label="Переключить тему" title="Переключить тему">
          <svg class="tt-icon tt-sun" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
          <svg class="tt-icon tt-moon" viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>
        </button>
      </nav>
    </div>
  </header>
  <main class="site-main">
{content}
  </main>
  <footer class="site-footer">
    <p>Бесплатный каталог · <a href="{root}about/">О проекте</a> ·
       <a href="https://github.com/dziominpavel" rel="noopener">GitHub</a></p>
  </footer>
  <script src="{root}static/js/theme.js" defer></script>
  {scripts}
</body>
</html>
"""

INDEX_TEMPLATE = """    <section class="hero">
      <div class="hero-text">
        <div class="hero-title">
          <span class="hero-logo-glow"><span class="hero-logo-shine"><img class="hero-logo" src="static/img/logo.png" alt="" width="96" height="96"></span></span>
          <h1 aria-label="AppMarket"><span class="hero-shine" data-text="AppMarket" aria-hidden="true">AppMarket</span></h1>
        </div>
        <p class="lead">Бесплатные приложения для повседневной жизни: Android, Windows и веб. Скачивайте и пользуйтесь сразу.</p>
      </div>
      <div class="filters" role="group" aria-label="Фильтр каталога">
        <button class="filter is-active" type="button" data-filter="all">Все <span class="filter-count">{all_count}</span></button>
        <button class="filter" type="button" data-filter="android">Android <span class="filter-count">{android}</span></button>
        <button class="filter" type="button" data-filter="windows">Windows <span class="filter-count">{windows}</span></button>{web_filter}
      </div>
    </section>
    <div class="grid">
{cards}
    </div>
    <p class="empty" id="empty-state" hidden>Под эту платформу пока нет приложений.</p>
    <dialog id="card-dialog" class="card-dialog" aria-label="Приложение подробно">
      <button class="icon-btn card-dialog-close" id="card-dialog-close" type="button" aria-label="Закрыть" title="Закрыть"><svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button>
      <div class="card-dialog-content"></div>
    </dialog>"""

APP_TEMPLATE = """    <nav class="crumbs"><a href="{root}">Главная</a> / {name}</nav>
    <div class="app">
      <header class="app-head">
        {icon}
        <div>
          <h1>{name}</h1>
          <p class="app-meta">Версия {version} · {size} · обновлено {date}</p>
          <p class="card-stats">Скачиваний: {downloads}</p>
        </div>
      </header>
      <aside class="download" aria-label="Скачивание">
        <h2>Скачать</h2>
        <div class="app-buttons">
{buttons}
        </div>
        {notice}
        <p class="sources"><a href="{repo_url}" rel="noopener">Исходники на GitHub</a></p>
      </aside>
      <div class="app-body">
        <p class="app-desc">{description}</p>
        {requirements}
        {whats_new}
        {gallery}
      </div>
    </div>"""

ABOUT_TEMPLATE = """    <div class="about-body">
      <nav class="crumbs"><a href="{root}">Главная</a> / О проекте</nav>
      <h1>О проекте</h1>
      <p class="lead">«AppMarket» — бесплатный каталог приложений:
      описания, системные требования, скриншоты и кнопки скачивания.</p>
      <h2>Обо мне</h2>
      <div class="author">
        <img class="author-avatar" src="{root}static/img/avatar.jpg"
             alt="Фото автора" width="128" height="128">
        <div class="author-text">
          <p>Разрабатываю приложения и превращаю личные задачи в готовые продукты.
          Всё, что вы видите в каталоге, начиналось с собственной необходимости:
          удобный инструмент рождался для себя, а потом становился приложением,
          которым пользуются другие.</p>
          <p>Все проекты открыты: исходный код, релизы и сборки доступны каждому.
          Открыт к сотрудничеству: идеи, предложения и вопросы приветствуются.</p>
        </div>
      </div>
      <h2>Связаться</h2>
      <ul class="contacts">
        <li><a href="https://t.me/Dziomin" rel="noopener"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 2 11 13"/><path d="M22 2 15 22l-4-9-9-4z"/></svg><span>Telegram <span class="contact-handle">@Dziomin</span></span></a></li>
        <li><a href="https://www.instagram.com/dziominpavel/" rel="noopener"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="2" width="20" height="20" rx="5"/><circle cx="12" cy="12" r="4"/><line x1="17.5" y1="6.5" x2="17.51" y2="6.5"/></svg><span>Instagram <span class="contact-handle">@dziominpavel</span></span></a></li>
        <li><a href="https://www.linkedin.com/in/dziominpavel/" rel="noopener"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M16 8a6 6 0 0 1 6 6v7h-4v-7a2 2 0 0 0-2-2 2 2 0 0 0-2 2v7h-4v-7a6 6 0 0 1 6-6z"/><rect x="2" y="9" width="4" height="12"/><circle cx="4" cy="4" r="2"/></svg><span>LinkedIn <span class="contact-handle">dziominpavel</span></span></a></li>
      </ul>
      <p class="about-cta"><a class="btn btn-primary" href="{root}">Смотреть приложения</a></p>
      {version}
    </div>"""

FAVICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <rect width="64" height="64" rx="14" fill="#2563eb"/>
  <text x="32" y="44" font-family="system-ui, sans-serif" font-size="36" font-weight="700"
        text-anchor="middle" fill="#ffffff">A</text>
</svg>
"""


def analytics_html() -> str:
    if not GOATCOUNTER_SITE_ID:
        return "<!-- GoatCounter: site ID не задан (задача 5.3) -->"
    return (f'<script data-goatcounter="https://{GOATCOUNTER_SITE_ID}.goatcounter.com/count" '
            f'src="//gc.zgo.at/count.js" async></script>')


def render_page(*, title: str, description: str, canonical: str, content: str,
                root: str, og_type: str = "website", scripts: str = "",
                og_image: str = OG_IMAGE_URL) -> str:
    return BASE_TEMPLATE.format(
        title=esc(title),
        description=esc(description),
        canonical=esc(canonical),
        og_type=og_type,
        og_image=esc(og_image),
        og_image_width=OG_IMAGE_WIDTH,
        og_image_height=OG_IMAGE_HEIGHT,
        root=root,
        content=content,
        analytics=analytics_html(),
        scripts=scripts,
    )


def write_page(path: str, markup: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(markup)


def sort_by_date(cards: list[dict]) -> list[dict]:
    """Порядок витрины: от самой свежей даты к старой, независимо от реестра.

    Единая лента: скачиваемые — по дате публикации релиза (published_at),
    web-карточки — по дате обновления данных (updated / коммит web/).
    Обе даты ISO-8601, поэтому достаточно лексикографики; карточки без
    даты уходят в конец. Возвращает новый список.
    """
    return sorted(cards, key=lambda c: c.get("date") or "", reverse=True)


def render_site(cards: list[dict], web_cards: list[dict], out_dir: str) -> list[str]:
    """Генерирует главную, страницы приложений, «О проекте», favicon, sitemap.

    Возвращает список относительных путей всех страниц (для sitemap).
    """
    # Сетка главной — единая лента по дате (новое сверху, старое внизу);
    # порядок registry.yaml задаёт только состав каталога, а не порядок.
    # При равных датах стабильность sorted сохраняет входной порядок
    # (скачиваемые перед web) — детерминировано без компаратора.
    merged = [("app", card) for card in cards] + [("web", web_card) for web_card in web_cards]
    merged = sorted(merged, key=lambda item: item[1].get("date") or "", reverse=True)
    cards = sorted(cards, key=lambda c: c.get("date") or "", reverse=True)
    web_cards = sorted(web_cards, key=lambda c: c.get("date") or "", reverse=True)
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    # Производные нужны разметке карточек/страниц — готовим до рендера HTML.
    prepare_all_images(cards, out_dir)
    pages: list[str] = [""]

    # --- главная -----------------------------------------------------------
    # Единая лента: скачиваемые и web-карточки вперемешку по дате —
    # одним потоком, без отдельной секции.
    parts = [card_html(card) if kind == "app" else web_card_html(card)
             for kind, card in merged]
    cards_html = "\n".join(parts) or \
        "    <p class=\"empty\">Пока нет опубликованных приложений.</p>"
    # Итог в сегменте «Все» — все карточки каталога (скачиваемые + web),
    # чтобы цифра совпадала с числом записей реестра.
    total = len(cards) + len(web_cards)
    n_android = sum(1 for c in cards if "android" in c["platforms"])
    n_windows = sum(1 for c in cards if "windows" in c["platforms"])
    # Сегмент Web: отдельный пункт фильтра для web-карточек (они видны
    # под «Все»/«Web» и скрыты под Android/Windows).
    web_filter = (
        '\n        <button class="filter" type="button" data-filter="web">'
        f'Web <span class="filter-count">{len(web_cards)}</span></button>'
        if web_cards else "")
    # Счётчики — единственное место с разбивкой по платформам (полосы
    # статистики в hero больше нет, чтобы числа не дублировались).
    index = INDEX_TEMPLATE.format(cards=cards_html, all_count=total,
                                  android=n_android, windows=n_windows,
                                  web_filter=web_filter)
    write_page(os.path.join(out_dir, "index.html"),
               render_page(title="AppMarket — бесплатные приложения для Android, для Windows и веб-приложения",
                           description="Бесплатные приложения для Android, для Windows и веб-приложения: "
                                       "карты, музыка, финансы, тренировки и полезные инструменты. "
                                       "Скачайте нужное в один клик.",
                           canonical=f"{SITE_URL}/", content=index, root="",
                           scripts='<script src="static/js/filter.js" defer></script>\n'
                                   '<script src="static/js/card-modal.js" defer></script>'))

    # --- страницы приложений ----------------------------------------------
    for card in cards:
        store = card["store"]
        requirements = ""
        if store.get("requirements"):
            requirements = (f'<p class="requirements"><strong>Системные требования:</strong> '
                            f'{esc(store["requirements"])}</p>')
        gallery = gallery_html(card)
        gallery_script = (
            '<script src="../static/js/gallery.js" defer></script>'
            if len(card.get("previews") or []) > 1 else "")
        app = APP_TEMPLATE.format(
            root="../",
            name=esc(store["name"]),
            icon=app_icon_html(card, "app-icon", "96", root="../"),
            version=esc(card["version"]),
            size=fmt_size(card["size"]),
            date=fmt_date(card["date"]),
            downloads=f"{card['downloads']:,}",
            description=esc(store["description"]),
            requirements=requirements,
            whats_new=whats_new_html(card),
            notice=windows_notice_html(card),
            buttons=buttons_html(card, big=True),
            repo_url=esc(f"https://github.com/{card['repo']}"),
            gallery=gallery,
        )
        write_page(os.path.join(out_dir, card["slug"], "index.html"),
                   render_page(title=f"{store['name']} — скачать для "
                                     f"{', '.join(PLATFORM_TITLES[p] for p in card['platforms'])}",
                               description=store["description"],
                               canonical=f"{SITE_URL}/{card['slug']}/",
                               content=app, root="../", og_type="website",
                               scripts=gallery_script))
        pages.append(card["slug"])

    # --- веб-приложения: /apps/<slug>/ (D1: успех копирования = всё) --------
    for web_card in web_cards:
        dest = os.path.join(out_dir, "apps", web_card["slug"])
        shutil.copytree(web_card["web_dir"], dest)
        # Объявленный файл данных — рядом со страницей (Benchmark: index.json,
        # страница читает его локальным fetch).
        if web_card.get("data_file"):
            src = os.path.join(web_card["project_dir"], *web_card["data_file"].split("/"))
            shutil.copy2(src, os.path.join(dest, os.path.basename(web_card["data_file"])))
        pages.append(f"apps/{web_card['slug']}")

    # --- «О проекте» --------------------------------------------------------
    write_page(os.path.join(out_dir, "about", "index.html"),
               render_page(title="О проекте — AppMarket",
                           description="О каталоге «AppMarket»: бесплатные "
                                       "приложения для Android, для Windows и веб-приложения, "
                                       "принципы разработки и контакты автора.",
                           canonical=f"{SITE_URL}/about/", content=ABOUT_TEMPLATE.format(
                               root="../", version=storefront_version_html()),
                           root="../"))
    pages.append("about")

    # --- статика, favicon ---------------------------------------------------
    shutil.copytree("static", os.path.join(out_dir, "static"))
    with open(os.path.join(out_dir, "favicon.svg"), "w", encoding="utf-8") as fh:
        fh.write(FAVICON_SVG)

    # --- sitemap.xml --------------------------------------------------------
    urls = [f"{SITE_URL}/{p}/" if p else f"{SITE_URL}/" for p in pages]
    entries = "\n".join(
        f"  <url><loc>{esc(url)}</loc><changefreq>daily</changefreq></url>"
        for url in urls
    )
    with open(os.path.join(out_dir, "sitemap.xml"), "w", encoding="utf-8") as fh:
        fh.write('<?xml version="1.0" encoding="UTF-8"?>\n'
                 '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                 f"{entries}\n</urlset>\n")
    return urls


# ==========================================================================
# CLI
# ==========================================================================

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Генератор витрины «AppMarket»")
    parser.add_argument("--json", action="store_true",
                        help="вывести собранные карточки в JSON и выйти")
    parser.add_argument("--out", default=DEFAULT_OUT_DIR, help="каталог вывода (по умолчанию _site)")
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN") or None
    entries = load_registry()
    web_entries = load_web_registry()
    workdir = tempfile.mkdtemp(prefix="store-build-")
    try:
        # Порядок вывода и --json = порядок витрины (см. sort_by_date).
        cards = sort_by_date(collect_projects(entries, token, workdir=workdir))

        if args.json:
            slim = [{k: v for k, v in card.items()
                     if k not in ("store", "project_dir", "assets", "screenshots",
                                  "notes")}
                    | {"platforms": {p: [a["name"] for a in variants]
                                     for p, variants in card["platforms"].items()}}
                    for card in cards]
            json.dump(slim, sys.stdout, ensure_ascii=False, indent=2, default=str)
            print()
            return 0

        web_cards = sort_by_date(collect_web_projects(web_entries, token, workdir=workdir))
        pages = render_site(cards, web_cards, args.out)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    print(f"projects: {len(cards)}, web: {len(web_cards)}, pages: {len(pages)}, "
          f"out: {args.out}")
    for card in cards:
        print(f"  {card['slug']}: v{card['version']} "
              f"({', '.join(PLATFORM_TITLES[p] for p in card['platforms'])})")
    for web_card in web_cards:
        print(f"  web:{web_card['slug']}: /apps/{web_card['slug']}/ "
              f"(обновлено {fmt_date(web_card['date'])})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
