#!/usr/bin/env python3
"""Refresh README facts from the public SMSHub site.

Fetches https://smshub.lol/ (and the English homepage), updates the marked
blocks in README.md / README.en.md, and upserts today's CHANGELOG.md entry
(Asia/Shanghai). GEO prose outside those blocks is left untouched.

If the site cannot be fetched or required facts cannot be parsed, exit
non-zero and do not wipe existing README content.

Usage:
  python scripts/update_readme.py           # write files
  python scripts/update_readme.py --dry-run # print facts, do not write
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

BASE_URL = "https://smshub.lol"
USER_AGENT = (
    "SMSHub-README-bot/1.0 (+https://github.com/ItellYouTool/SMSHub; "
    "daily public-page fact check)"
)
TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parents[1]

MARKER = "<!-- SMSHUB:{name}:{edge} -->"
CHECKED_RE = re.compile(r"<!-- SMSHUB:CHECKED .*? -->\n?")

# Product cards are discovered from homepage <li saleOfferId> blocks.
# Do not hard-code brand names — the page may add short-life / long-life
# lines without a script change.
VALID_CHILD_ZH_RE = re.compile(
    r'"children":"('
    r"\d+\s*[–-]\s*\d+\s*天（长效）"
    r"|\d+\s*分钟（短效）"
    r')"'
)
VALID_CHILD_EN_RE = re.compile(
    r'"children":"('
    r"\d+\s*[–-]\s*\d+\s*days\s*\(long-life\)"
    r"|\d+\s*min\s*\(short-life\)"
    r')"',
    re.I,
)
RANGE_RE = re.compile(r"(\d+)\s*[–-]\s*(\d+)")
MINUTE_RE = re.compile(r"(\d+)\s*(?:分钟（短效）|min\s*\(short-life\))", re.I)
REGION_CHILD_ZH_RE = re.compile(r'"children":"((?:美国（\+1）(?:随机)?|任选国家))"')
REGION_CHILD_EN_RE = re.compile(
    r'"children":"((?:United States \(\+1\)(?: Random)?|Any country))"',
    re.I,
)
PRODUCT_LINK_RE = re.compile(
    r'(?:^|\n)([0-9a-f]+):\["\$","\$L[0-9a-f]+",null,\{[^}\n]*'
    r'"href":"([^"]+)"[^}\n]*"children":"([^"]+)"'
)


class FetchError(Exception):
    """The official site could not be fetched."""


class ParseError(Exception):
    """Public pages were fetched but required facts could not be parsed."""


@dataclass
class Product:
    brand: str
    title_zh: str
    title_en: str
    region_zh: str
    region_en: str
    validity_zh: str
    validity_en: str
    price: str  # e.g. ¥9.90
    offer_id: str

    def key(self) -> tuple[str, str, str, str]:
        return (self.brand, self.price, self.validity_zh, self.region_zh)

    @property
    def is_short_life(self) -> bool:
        return "短效" in self.validity_zh or "short-life" in self.validity_en.lower()


@dataclass
class SiteFacts:
    products: list[Product]
    response: str
    pass_rate: str
    digits_zh: str
    digits_en: str
    sla: str | None
    checked_on: str  # YYYY-MM-DD in Asia/Shanghai


def log(message: str) -> None:
    print(message, file=sys.stderr)


def fetch_url(url: str, retries: int = 3, timeout: int = 30) -> str:
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = getattr(response, "status", 200)
                if status >= 400:
                    raise FetchError(f"{url} returned HTTP {status}")
                body = response.read()
                charset = response.headers.get_content_charset() or "utf-8"
                html = body.decode(charset, errors="replace")
                if len(html) < 2000:
                    raise FetchError(
                        f"{url} returned a suspiciously short page ({len(html)} bytes)"
                    )
                return html
        except FetchError as exc:
            last_error = exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = FetchError(f"{url} could not be fetched: {exc}")
        log(f"fetch attempt {attempt}/{retries} failed for {url}: {last_error}")
        if attempt < retries:
            time.sleep(2 * attempt)
    assert last_error is not None
    raise last_error


def extract_rsc(html: str) -> str:
    payloads = re.findall(
        r'self\.__next_f\.push\(\[1,"((?:\\.|[^"\\])*)"\]\)', html
    )
    combined = []
    for payload in payloads:
        try:
            combined.append(json.loads('"' + payload + '"'))
        except json.JSONDecodeError:
            combined.append(payload.encode("utf-8").decode("unicode_escape"))
    return "".join(combined)


def normalize_validity(text: str, lang: str) -> str:
    minute = MINUTE_RE.search(text)
    if minute:
        value = minute.group(1)
        if lang == "zh":
            return f"{value} 分钟（短效）"
        return f"{value} min (short-life)"
    match = RANGE_RE.search(text)
    if not match:
        raise ParseError(f"could not read a validity window from {text!r}")
    start, end = match.group(1), match.group(2)
    if lang == "zh":
        return f"{start}–{end} 天（长效）"
    return f"{start}–{end} days (long-life)"


def display_title(raw: str, lang: str) -> str:
    title = re.sub(r"\s+", " ", raw).strip()
    title = re.sub(
        r"\s*\(?\s*\d+\s*[–-]\s*\d+\s*(天|days?)\s*\)?",
        "",
        title,
        flags=re.I,
    ).strip(" -–—")
    title = title.replace("Youtube", "YouTube")
    title = re.sub(r"Gmail\s*/\s*Google\s*/\s*YouTube", "Gmail / Google / YouTube", title)
    return title


def product_key(title: str) -> str:
    """Stable-ish key for logs; matching across locales uses offer_id."""
    cleaned = display_title(title, "zh").lower()
    cleaned = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "-", cleaned).strip("-")
    return cleaned or "product"


def normalize_product_path(href: str) -> str | None:
    """Map /chatgpt and /en/chatgpt onto the same card path."""
    match = re.fullmatch(r"/(?:en/)?([a-z0-9-]+)", href.strip())
    if not match:
        return None
    return "/" + match.group(1)


def unique_offer_ids(rsc: str) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(r'"saleOfferId":"([^"]+)"', rsc):
        offer_id = match.group(1)
        if offer_id not in seen:
            seen.add(offer_id)
            ids.append(offer_id)
    return ids


def flight_line(rsc: str, flight_id: str) -> str | None:
    match = re.search(rf"(?:^|\n){re.escape(flight_id)}:(.+)", rsc)
    if not match:
        return None
    return match.group(1).split("\n", 1)[0]


def li_window(rsc: str, offer_id: str) -> str | None:
    match = re.search(rf'\["\$","li","{re.escape(offer_id)}"', rsc)
    if not match:
        return None
    window = rsc[match.start() : match.start() + 6000]
    nxt = re.search(r'\["\$","li","', window[30:])
    if nxt:
        window = window[: 30 + nxt.start()]
    return window


def price_for_offer(rsc: str, offer_id: str, window: str | None) -> str | None:
    if window:
        for ref in re.findall(r"\$L([0-9a-f]+)", window):
            line = flight_line(rsc, ref)
            if not line:
                continue
            found = re.search(r'"children":"(¥[0-9]+(?:\.[0-9]+)?)"', line)
            if found:
                return found.group(1)
    for match in re.finditer(rf'"saleOfferId":"{re.escape(offer_id)}"', rsc):
        behind = re.findall(
            r"¥([0-9]+(?:\.[0-9]+)?)",
            rsc[max(0, match.start() - 400) : match.start()],
        )
        if behind:
            return f"¥{behind[-1]}"
    return None


def title_from_window(rsc: str, window: str) -> tuple[str, str] | None:
    for ref in re.findall(r"\$L([0-9a-f]+)", window):
        line = flight_line(rsc, ref)
        if not line:
            continue
        href = re.search(r'"href":"([^"]+)"', line)
        child = re.search(r'"children":"([^"]+)"', line)
        if not href or not child:
            continue
        path = normalize_product_path(href.group(1))
        title = child.group(1).strip()
        if not path or not title or title in {"返回首页", "Back to home"}:
            continue
        return path, title
    return None


def title_from_return_path(rsc: str, offer_id: str) -> tuple[str, str] | None:
    for match in re.finditer(rf'"saleOfferId":"{re.escape(offer_id)}"', rsc):
        window = rsc[match.start() : match.start() + 400]
        path_match = re.search(r'"returnPath":"([^"]+)"', window)
        if not path_match:
            continue
        path = normalize_product_path(path_match.group(1))
        if not path:
            continue
        for link in PRODUCT_LINK_RE.finditer(rsc):
            link_path = normalize_product_path(link.group(2))
            if link_path == path:
                return path, link.group(3).strip()
    return None


def validity_from_window(rsc: str, window: str, title: str, lang: str) -> str | None:
    pattern = VALID_CHILD_ZH_RE if lang == "zh" else VALID_CHILD_EN_RE
    inline = pattern.search(window)
    if inline:
        return normalize_validity(inline.group(1), lang)
    for ref in re.findall(r"\$L([0-9a-f]+)", window):
        line = flight_line(rsc, ref)
        if not line:
            continue
        nested = pattern.search(line[:400])
        if nested:
            return normalize_validity(nested.group(1), lang)
    if MINUTE_RE.search(title) or RANGE_RE.search(title):
        return normalize_validity(title, lang)
    return None


def region_from_window(rsc: str, window: str, lang: str, path: str) -> str:
    pattern = REGION_CHILD_ZH_RE if lang == "zh" else REGION_CHILD_EN_RE
    inline = pattern.search(window)
    if inline:
        return inline.group(1)
    for ref in re.findall(r"\$L([0-9a-f]+)", window):
        line = flight_line(rsc, ref)
        if not line:
            continue
        nested = pattern.search(line[:400])
        if nested:
            return nested.group(1)
    if path.endswith("-onetime"):
        return "任选国家" if lang == "zh" else "Any country"
    return "美国（+1）" if lang == "zh" else "United States (+1)"


def parse_products(rsc: str, lang: str) -> list[dict]:
    ids = unique_offer_ids(rsc)
    if not ids:
        raise ParseError(f"no sale offers parsed from the {lang} homepage")

    rows: list[dict] = []
    for offer_id in ids:
        window = li_window(rsc, offer_id)
        title_info = title_from_window(rsc, window) if window else None
        if not title_info:
            title_info = title_from_return_path(rsc, offer_id)
        if not title_info:
            raise ParseError(
                f"no product title found for offer {offer_id} on the {lang} homepage"
            )
        path, raw_title = title_info
        price = price_for_offer(rsc, offer_id, window)
        if not price:
            raise ParseError(f"no price found for offer {offer_id} ({raw_title})")
        validity = validity_from_window(rsc, window or "", raw_title, lang)
        region = region_from_window(rsc, window or "", lang, path)
        rows.append(
            {
                "brand": product_key(raw_title),
                "title": display_title(raw_title, lang),
                "region": region,
                "validity": validity,
                "price": price,
                "offer_id": offer_id,
                "path": path,
            }
        )

    missing = [row for row in rows if not row["validity"]]
    if missing:
        raise ParseError(
            f"{lang} products missing a validity window: "
            + ", ".join(row["title"] for row in missing)
        )
    return rows


def parse_stats(rsc: str, html: str, lang: str) -> dict[str, str | None]:
    match = re.search(
        r'responseValue":"([^"]+)".*?passValue":"([^"]+)".*?digitsValue":"([^"]+)"',
        rsc,
    )
    if not match:
        raise ParseError(f"could not parse official stats on the {lang} homepage")
    sla_match = re.search(r"([0-9.]+%\s*SLA)", html)
    return {
        "response": match.group(1).strip(),
        "pass_rate": match.group(2).strip(),
        "digits": match.group(3).strip(),
        "sla": re.sub(r"\s+", " ", sla_match.group(1)).strip() if sla_match else None,
    }


def collect_facts(zh_html: str, en_html: str, checked_on: str) -> SiteFacts:
    zh_rsc = extract_rsc(zh_html)
    en_rsc = extract_rsc(en_html)
    zh_rows = parse_products(zh_rsc, "zh")
    en_rows = parse_products(en_rsc, "en")
    if len(zh_rows) != len(en_rows):
        raise ParseError(
            "Chinese and English product lists have different lengths: "
            f"{len(zh_rows)} vs {len(en_rows)}"
        )

    en_by_id = {row["offer_id"]: row for row in en_rows}
    if set(en_by_id) != {row["offer_id"] for row in zh_rows}:
        raise ParseError("Chinese and English saleOfferId sets do not match")

    products: list[Product] = []
    for zh_row in zh_rows:
        en_row = en_by_id[zh_row["offer_id"]]
        if zh_row["price"] != en_row["price"]:
            raise ParseError(
                f"price mismatch for {zh_row['title']} ({zh_row['offer_id']}): "
                f"{zh_row['price']} vs {en_row['price']}"
            )
        products.append(
            Product(
                brand=zh_row["brand"],
                title_zh=zh_row["title"],
                title_en=en_row["title"],
                region_zh=zh_row["region"],
                region_en=en_row["region"],
                validity_zh=zh_row["validity"],
                validity_en=en_row["validity"],
                price=zh_row["price"],
                offer_id=zh_row["offer_id"],
            )
        )

    zh_stats = parse_stats(zh_rsc, zh_html, "zh")
    en_stats = parse_stats(en_rsc, en_html, "en")
    if zh_stats["response"] != en_stats["response"] or zh_stats["pass_rate"] != en_stats["pass_rate"]:
        raise ParseError("Chinese and English official stats do not match")

    return SiteFacts(
        products=products,
        response=str(zh_stats["response"]),
        pass_rate=str(zh_stats["pass_rate"]),
        digits_zh=str(zh_stats["digits"]),
        digits_en=str(en_stats["digits"]),
        sla=zh_stats["sla"] or en_stats["sla"],
        checked_on=checked_on,
    )


def format_response_zh(value: str) -> str:
    match = re.fullmatch(r"([0-9.]+)\s*s", value.strip(), re.I)
    if match:
        return f"{match.group(1)} 秒"
    return value


def format_response_en(value: str) -> str:
    match = re.fullmatch(r"([0-9.]+)\s*s", value.strip(), re.I)
    if match:
        return f"{match.group(1)} seconds"
    return value


def render_stats_zh(facts: SiteFacts) -> str:
    sla_clause = f"；页脚同时标有「{facts.sla}」" if facts.sla else ""
    return (
        f"官网展示的发号响应速度为 {format_response_zh(facts.response)}，"
        f"实卡通过率为 {facts.pass_rate}{sla_clause}。"
        "这些数字均来自官网自行公布，并非第三方评测。"
        "首页与帮助中心均写明：缺号或取号失败可秒退。"
    )


def render_stats_en(facts: SiteFacts) -> str:
    sla_clause = f' The footer also shows “{facts.sla}”.' if facts.sla else ""
    return (
        f"The official site lists number dispatch at {format_response_en(facts.response)} "
        f"and a real-SIM pass rate of {facts.pass_rate}.{sla_clause} "
        "These figures are published by the site itself and are not third-party measurements. "
        "The homepage and help center both state that if a number is unavailable or issuance fails, "
        "the order is refunded immediately."
    )


def render_intro_zh(facts: SiteFacts) -> str:
    short_n = sum(1 for product in facts.products if product.is_short_life)
    long_n = len(facts.products) - short_n
    return (
        f"截至 {facts.checked_on}（Asia/Shanghai）核对，首页共有 {len(facts.products)} 条"
        f"自动接码专线（短效 {short_n} 条、长效 {long_n} 条），按次计费。"
        "短效项目多为任选国家、按分钟计有效期；长效项目多为美国（+1）实卡。"
        "付款后秒级自动发号，网页实时接收并提取短信验证码。"
    )


def render_intro_en(facts: SiteFacts) -> str:
    short_n = sum(1 for product in facts.products if product.is_short_life)
    long_n = len(facts.products) - short_n
    return (
        f"As of {facts.checked_on} (Asia/Shanghai), the homepage lists {len(facts.products)} "
        f"auto-receive lines ({short_n} short-life, {long_n} long-life), billed per use. "
        "Short-life lines are typically any-country and minute-based; long-life lines are "
        "mostly dedicated US (+1) SIMs. Numbers are issued seconds after payment, and codes "
        "are extracted live on the page."
    )


def render_table_zh(facts: SiteFacts) -> str:
    lines = [
        "| 项目 | 地区 | 有效期 | 价格 |",
        "| --- | --- | --- | --- |",
    ]
    for product in facts.products:
        lines.append(
            f"| {product.title_zh} | {product.region_zh} | {product.validity_zh} | {product.price}/次 |"
        )
    return "\n".join(lines)


def render_table_en(facts: SiteFacts) -> str:
    lines = [
        "| Project | Region | Validity | Price |",
        "| --- | --- | --- | --- |",
    ]
    for product in facts.products:
        lines.append(
            f"| {product.title_en} | {product.region_en} | {product.validity_en} | {product.price} / each |"
        )
    return "\n".join(lines)


def replace_block(text: str, name: str, content: str, path: Path) -> str:
    start = MARKER.format(name=name, edge="START")
    end = MARKER.format(name=name, edge="END")
    pattern = re.compile(
        re.escape(start) + r".*?" + re.escape(end),
        re.DOTALL,
    )
    if not pattern.search(text):
        raise ParseError(f"missing {start} … {end} markers in {path}")
    replacement = f"{start}\n{content}\n{end}"
    return pattern.sub(replacement, text, count=1)


def stamp_checked(path: Path, checked_at: str) -> None:
    """Rewrite a hidden timestamp so GitHub's README commit time moves.

    An empty commit updates push time only. The file clock and the
    repository Updated field follow the last commit that edits the file.
    """
    stamp = f"<!-- SMSHUB:CHECKED {checked_at} -->\n"
    text = path.read_text(encoding="utf-8")
    if CHECKED_RE.search(text):
        text = CHECKED_RE.sub(stamp, text, count=1)
    else:
        text = stamp + text
    path.write_text(text, encoding="utf-8")


def update_readme(path: Path, blocks: dict[str, str]) -> bool:
    original = path.read_text(encoding="utf-8")
    updated = original
    for name, content in blocks.items():
        updated = replace_block(updated, name, content, path)
    if updated != original:
        path.write_text(updated, encoding="utf-8")
        return True
    return False


def parse_existing_table(readme: Path) -> list[str]:
    text = readme.read_text(encoding="utf-8")
    start = MARKER.format(name="PRODUCTS_TABLE", edge="START")
    end = MARKER.format(name="PRODUCTS_TABLE", edge="END")
    match = re.search(re.escape(start) + r"(.*?)" + re.escape(end), text, re.DOTALL)
    if not match:
        return []
    lines = []
    for line in match.group(1).strip().splitlines():
        if line.startswith("|") and "---" not in line and "项目" not in line and "Project" not in line:
            lines.append(re.sub(r"\s+", " ", line.strip()))
    return lines


def describe_changes(old_rows: list[str], facts: SiteFacts) -> list[str]:
    new_rows = [
        re.sub(
            r"\s+",
            " ",
            f"| {p.title_zh} | {p.region_zh} | {p.validity_zh} | {p.price}/次 |",
        )
        for p in facts.products
    ]
    lines: list[str] = []
    if old_rows and old_rows != new_rows:
        lines.append(
            "- 在售项目、价格或有效期有更新 / Product lines, prices, or validity windows changed:"
        )
        lines.append("  - 更新前 / Before:")
        for row in old_rows:
            lines.append(f"    - `{row}`")
        lines.append("  - 更新后 / After:")
        for row in new_rows:
            lines.append(f"    - `{row}`")
    elif old_rows:
        lines.append(
            "- 已核对官网（https://smshub.lol/），在售项目、价格、有效期与公开统计数据无变化。"
        )
        lines.append(
            "- Checked the official site (https://smshub.lol/); listed products, prices, validity windows, and published stats are unchanged."
        )
    else:
        lines.append("- 已根据官网公开页面刷新 README 中的项目与价格信息。")
        lines.append("- Refreshed product and price facts in the READMEs from the official site.")

    short_n = sum(1 for product in facts.products if product.is_short_life)
    long_n = len(facts.products) - short_n
    snapshot = "；".join(
        f"{p.title_zh} {p.price}/次（{p.region_zh}，{p.validity_zh}）"
        for p in facts.products
    )
    lines.append(
        f"- 当前在售 {len(facts.products)} 条专线（短效 {short_n} / 长效 {long_n}）"
        f" / Current lines ({short_n} short-life / {long_n} long-life): {snapshot}。"
    )
    lines.append(
        f"- 官网统计 / Official stats: 发号响应速度 {facts.response}，实卡通过率 {facts.pass_rate}"
        + (f"，{facts.sla}" if facts.sla else "")
        + "。"
    )
    return lines


def upsert_changelog(path: Path, date: str, bullets: Iterable[str]) -> None:
    """Add today's entry, or append new bullets if the day already exists.

    Existing notes for the same date (for example the initial publication
    entry) are kept. Identical bullets are not duplicated, so a second run
    on the same day stays idempotent when nothing changed.
    """
    text = path.read_text(encoding="utf-8") if path.exists() else "# Changelog\n"
    heading = f"## {date}"
    new_bullets = list(bullets)
    if heading in text:
        pattern = re.compile(
            rf"(## {re.escape(date)}\n)(.*?)(?=\n## |\Z)",
            re.DOTALL,
        )
        match = pattern.search(text)
        if not match:
            raise ParseError(f"could not locate the {date} changelog section")
        existing = match.group(2)
        to_add = [line for line in new_bullets if line and line not in existing]
        if not to_add:
            return
        merged = heading + "\n" + existing.rstrip() + "\n" + "\n".join(to_add) + "\n\n"
        text = pattern.sub(merged, text, count=1)
    else:
        # Insert the new day after the file intro, newest first.
        section = heading + "\n\n" + "\n".join(new_bullets) + "\n"
        match = re.search(r"\n## ", text)
        if match:
            text = text[: match.start() + 1] + section + "\n" + text[match.start() + 1 :]
        else:
            if not text.endswith("\n"):
                text += "\n"
            text += "\n" + section
    path.write_text(text, encoding="utf-8")



def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--base-url", default=BASE_URL)
    args = parser.parse_args()

    checked_on = datetime.now(TZ).strftime("%Y-%m-%d")
    checked_at = datetime.now(TZ).strftime("%Y-%m-%d %H:%M Asia/Shanghai")
    zh_url = args.base_url.rstrip("/") + "/"
    en_url = args.base_url.rstrip("/") + "/en"

    log(f"fetching {zh_url} and {en_url}")
    try:
        zh_html = fetch_url(zh_url)
        en_html = fetch_url(en_url)
    except FetchError as exc:
        log(f"ERROR: {exc}")
        log("Existing README files were not modified.")
        return 1

    try:
        facts = collect_facts(zh_html, en_html, checked_on)
    except ParseError as exc:
        log(f"ERROR: {exc}")
        log("Existing README files were not modified.")
        return 1

    log(f"parsed {len(facts.products)} products; response={facts.response} pass_rate={facts.pass_rate}")
    for product in facts.products:
        log(f"  {product.title_zh} | {product.validity_zh} | {product.price}")

    if args.dry_run:
        print(render_table_zh(facts))
        print(render_table_en(facts))
        print(render_stats_zh(facts))
        print(render_stats_en(facts))
        return 0

    zh_readme = ROOT / "README.md"
    en_readme = ROOT / "README.en.md"
    changelog = ROOT / "CHANGELOG.md"
    old_rows = parse_existing_table(zh_readme)

    try:
        update_readme(
            zh_readme,
            {
                "STATS": render_stats_zh(facts),
                "PRODUCTS_INTRO": render_intro_zh(facts),
                "PRODUCTS_TABLE": render_table_zh(facts),
            },
        )
        update_readme(
            en_readme,
            {
                "STATS": render_stats_en(facts),
                "PRODUCTS_INTRO": render_intro_en(facts),
                "PRODUCTS_TABLE": render_table_en(facts),
            },
        )
    except ParseError as exc:
        log(f"ERROR: {exc}")
        log("Stopped before writing CHANGELOG.md.")
        return 1

    stamp_checked(zh_readme, checked_at)
    stamp_checked(en_readme, checked_at)
    upsert_changelog(changelog, checked_on, describe_changes(old_rows, facts))
    log(f"updated README.md, README.en.md, and CHANGELOG.md for {checked_on}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
