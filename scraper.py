import asyncio
import csv
import re
from pathlib import Path
from urllib.parse import urljoin, urlparse

import aiofiles
import httpx
from playwright.async_api import async_playwright, TimeoutError as PWTimeout

BASE_URL = "https://mixpanel.com"
DIRECTORY_URL = f"{BASE_URL}/partners/experts"
LOGOS_DIR = Path("logos")
CSV_PATH = Path("partners_data.csv")
CSV_HEADERS = ["partner_name", "logo_filename", "logo_url", "partner_url"]

# CSS selector that matches individual partner card links
PARTNER_LINK_SEL = "a[href*='/partners/experts/']"


def ensure_dirs():
    LOGOS_DIR.mkdir(exist_ok=True)


def open_csv():
    """Open CSV in append mode; write headers only if the file is brand new."""
    is_new = not CSV_PATH.exists() or CSV_PATH.stat().st_size == 0
    fh = open(CSV_PATH, "a", newline="", encoding="utf-8")
    writer = csv.DictWriter(fh, fieldnames=CSV_HEADERS)
    if is_new:
        writer.writeheader()
        fh.flush()
    return fh, writer


def extract_partner_urls(raw_hrefs: list) -> list:
    """Filter raw hrefs down to just partner detail paths, fully qualified."""
    seen = []
    for href in raw_hrefs:
        if href and re.match(r"^/partners/experts/[^/]+/?$", href):
            seen.append(urljoin(BASE_URL, href.rstrip("/")))
    return seen


async def get_hrefs_on_page(page) -> list:
    """Return all href values matching the partner link selector."""
    anchors = await page.query_selector_all(PARTNER_LINK_SEL)
    hrefs = []
    for a in anchors:
        href = await a.get_attribute("href")
        if href:
            hrefs.append(href)
    return hrefs


async def click_load_more(dir_page, current_count: int) -> bool:
    """
    Scroll the 'Load more results' button into view, click it, then wait
    until the number of partner links on the page actually grows beyond
    current_count.  Returns True if new cards appeared, False if we should stop.
    """
    btn = await dir_page.query_selector("text=Load more results")
    if not btn or not await btn.is_visible():
        return False

    # Scroll the button into view so it's clickable
    await btn.scroll_into_view_if_needed()
    await dir_page.wait_for_timeout(500)
    await btn.click()

    # Wait up to 20 s for the card count to grow
    try:
        await dir_page.wait_for_function(
            f"""() => {{
                const links = document.querySelectorAll("{PARTNER_LINK_SEL}");
                let count = 0;
                for (const a of links) {{
                    const h = a.getAttribute('href') || '';
                    if (/^\\/partners\\/experts\\/[^\\/]+\\/?$/.test(h)) count++;
                }}
                return count > {current_count};
            }}""",
            timeout=20000,
        )
        return True
    except PWTimeout:
        print("  [warn] Load More clicked but card count didn't grow — assuming end of list.")
        return False


async def download_logo(client: httpx.AsyncClient, url: str, dest: Path) -> bool:
    try:
        r = await client.get(url, timeout=20, follow_redirects=True)
        r.raise_for_status()
        async with aiofiles.open(dest, "wb") as f:
            await f.write(r.content)
        return True
    except Exception as e:
        print(f"    [warn] Download failed {url}: {e}")
        return False


async def scrape_partner(scrape_page, partner_url: str,
                         http_client: httpx.AsyncClient,
                         writer, csv_fh) -> int:
    """
    Visit one partner page, extract client logos, download them, write CSV.
    Returns number of logos processed.
    """
    slug = partner_url.rstrip("/").split("/")[-1]

    try:
        await scrape_page.goto(partner_url, wait_until="networkidle", timeout=30000)
    except PWTimeout:
        print(f"    [warn] Timeout loading {partner_url}, skipping.")
        return 0

    # Partner name — first <h2> on the page
    partner_name = slug
    try:
        h2 = await scrape_page.query_selector("h2")
        if h2:
            text = (await h2.inner_text()).strip()
            if text:
                partner_name = text
    except Exception:
        pass

    # ── Find client logo images ──────────────────────────────────────────────
    logo_imgs = []

    # Strategy 1: walk up from the "Clients" heading to find its container
    try:
        clients_heading = await scrape_page.query_selector("text=Clients")
        if clients_heading:
            section = await clients_heading.evaluate_handle(
                """el => {
                    let node = el;
                    for (let i = 0; i < 8; i++) {
                        node = node.parentElement;
                        if (!node) break;
                        if (node.querySelectorAll('img').length > 0) return node;
                    }
                    return null;
                }"""
            )
            if section:
                logo_imgs = await section.query_selector_all("img")
    except Exception as e:
        print(f"    [warn] Clients-section strategy failed: {e}")

    # Strategy 2: page-wide fallback — skip obvious non-logo images
    if not logo_imgs:
        try:
            all_imgs = await scrape_page.query_selector_all("img")
            filtered = []
            for img in all_imgs:
                src = (await img.get_attribute("src")) or ""
                if not src:
                    continue
                lower = src.lower()
                if "mixpanel" in lower and "partner" not in lower:
                    continue
                if any(k in lower for k in ["avatar", "profile", "icon", "badge", "logo.svg"]):
                    continue
                if src.startswith("http") or src.startswith("//"):
                    filtered.append(img)
            logo_imgs = filtered
        except Exception as e:
            print(f"    [warn] Fallback image strategy failed: {e}")

    if not logo_imgs:
        print(f"    No client logos found for '{partner_name}'.")
        return 0

    logos_saved = 0
    for idx, img in enumerate(logo_imgs, start=1):
        try:
            src = (await img.get_attribute("src")) or ""
            if not src:
                continue
            if src.startswith("//"):
                src = "https:" + src
            if not src.startswith("http"):
                src = urljoin(partner_url, src)

            ext = Path(urlparse(src).path).suffix.split("?")[0] or ".png"
            if ext.lower() not in {".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp"}:
                ext = ".png"

            filename = f"{slug}_{idx:02d}{ext}"
            dest = LOGOS_DIR / filename

            downloaded = await download_logo(http_client, src, dest)
            writer.writerow({
                "partner_name": partner_name,
                "logo_filename": str(dest) if downloaded else "",
                "logo_url": src,
                "partner_url": partner_url,
            })
            csv_fh.flush()
            logos_saved += 1
            status = "saved" if downloaded else "url_only"
            print(f"    [{status}] {filename}")
        except Exception as e:
            print(f"    [warn] Error on logo {idx}: {e}")

    return logos_saved


async def main():
    ensure_dirs()
    csv_fh, writer = open_csv()

    print("=" * 60)
    print("Mixpanel Partners Logo Scraper")
    print("=" * 60)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=False, slow_mo=100)
        context = await browser.new_context(viewport={"width": 1280, "height": 900})

        # Two tabs: one stays on the directory, one visits partner pages
        dir_page = await context.new_page()
        scrape_page = await context.new_page()

        print("Loading directory…")
        await dir_page.goto(DIRECTORY_URL, wait_until="networkidle")

        seen_urls: set = set()
        total_logos = 0
        batch_num = 0

        async with httpx.AsyncClient() as http_client:
            while True:
                # Collect new partner URLs visible right now on the directory tab
                raw_hrefs = await get_hrefs_on_page(dir_page)
                all_urls = extract_partner_urls(raw_hrefs)
                new_urls = [u for u in all_urls if u not in seen_urls]

                if new_urls:
                    batch_num += 1
                    print(f"\n── Batch {batch_num}: {len(new_urls)} new partner(s) ──")
                    for i, url in enumerate(new_urls, start=1):
                        seen_urls.add(url)
                        label = url.split("/")[-1]
                        print(f"  [{i}/{len(new_urls)}] {label}")
                        count = await scrape_partner(
                            scrape_page, url, http_client, writer, csv_fh
                        )
                        total_logos += count
                        print(f"    → {count} logo(s)  |  running total: {total_logos}")

                # Try to load more
                current_count = len(all_urls)
                print(f"\nAttempting 'Load more' (currently {current_count} cards on page)…")
                grew = await click_load_more(dir_page, current_count)
                if not grew:
                    print("No more pages to load.")
                    break

        await browser.close()

    csv_fh.close()
    print("\n" + "=" * 60)
    print(f"Done. {total_logos} logo(s) saved to '{LOGOS_DIR}/'")
    print(f"CSV written to '{CSV_PATH}'")
    print("=" * 60)


if __name__ == "__main__":
    asyncio.run(main())
