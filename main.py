import csv
import os
import re
import time
import urllib.request
from datetime import date, datetime
from urllib.parse import urljoin

import pytesseract
from PIL import Image
from selenium import webdriver
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    ElementNotInteractableException,
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

URL = "https://rpachallengeocr.azurewebsites.net/"
INVOICE_DIR = "invoices"
OUTPUT_CSV = "result.csv"
CLOSE_DELAY_SEC = 10

# True  = klik Start, scrape 3 halaman, download, OCR, simpan CSV, lalu upload di halaman 3
# False = mode aman tanpa klik Start & tanpa upload
LIVE_MODE = True

START_XPATH = '//*[@id="start"]'
ROW_XPATH = "/html/body/div/div/div[2]/div/div[1]/div[1]/table/tbody/tr"
NEXT_XPATH = '//*[@id="tableSandbox_next"]'
UPLOAD_XPATH = "/html/body/div/div/div[2]/div/div[1]/div[2]/div/div/div/form/input[1]"

MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def inspect_hidden_element(driver: webdriver.Firefox, el) -> None:
    info = driver.execute_script(
        """
        const el = arguments[0];
        const chain = [];
        let cur = el;
        while (cur && cur.nodeType === 1) {
            const cs = getComputedStyle(cur);
            chain.push({
                tag: cur.tagName.toLowerCase(),
                id: cur.id || "",
                cls: (typeof cur.className === "string" ? cur.className : "").slice(0, 80),
                display: cs.display,
                visibility: cs.visibility,
                style: cur.getAttribute("style") || "",
            });
            cur = cur.parentElement;
        }
        return {
            viewport: `${window.innerWidth}x${window.innerHeight}`,
            outerHTML: el.outerHTML.slice(0, 200),
            textContent: (el.textContent || "").trim(),
            chain,
        };
        """,
        el,
    )
    print(f"[DEBUG] viewport={info['viewport']} outerHTML={info['outerHTML']!r}")
    print(f"[DEBUG] textContent={info['textContent']!r}")
    for node in info["chain"]:
        if node["display"] == "none" or node["visibility"] == "hidden":
            print(
                f"[DEBUG] hidden node -> <{node['tag']} id={node['id']!r} "
                f"class={node['cls']!r} style={node['style']!r}> "
                f"display={node['display']} visibility={node['visibility']}"
            )


def click_start(driver: webdriver.Firefox, wait: WebDriverWait) -> None:
    # Tunggu sebentar siapa tahu JS baru menampilkan #start setelah tabel siap
    try:
        target = WebDriverWait(driver, 3).until(
            EC.element_to_be_clickable((By.XPATH, START_XPATH))
        )
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", target)
        try:
            target.click()
        except (ElementClickInterceptedException, ElementNotInteractableException):
            driver.execute_script("arguments[0].click();", target)
        print("[START] Tombol Start diklik.")
        return
    except TimeoutException:
        pass

    matches = driver.find_elements(By.XPATH, START_XPATH)
    if matches:
        inspect_hidden_element(driver, matches[0])

    # Cek apakah ada tombol Start lain yang visible (mis. duplikat responsif desktop/mobile)
    visible_alt = [
        el
        for el in driver.find_elements(
            By.XPATH,
            "//*[self::button or self::a or self::input]"
            "[contains(@class, 'btn-start') "
            "or contains(translate(normalize-space(.), 'START', 'start'), 'start') "
            "or contains(translate(@value, 'START', 'start'), 'start')]",
        )
        if el.is_displayed() and el.is_enabled()
    ]
    if visible_alt:
        alt = visible_alt[0]
        print(
            f"[START] Pakai tombol alternatif visible: "
            f"<{alt.tag_name} id={alt.get_attribute('id')!r} class={alt.get_attribute('class')!r}> "
            f"text={alt.text!r}"
        )
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", alt)
        try:
            alt.click()
        except (ElementClickInterceptedException, ElementNotInteractableException):
            driver.execute_script("arguments[0].click();", alt)
        return

    # Fallback terakhir: trigger klik JS langsung ke #start meski CSS-nya display:none
    if matches:
        print("[START] Tidak ada tombol visible; mencoba JS click langsung ke #start.")
        driver.execute_script("arguments[0].click();", matches[0])
        return

    # Kalau #start tidak ada sama sekali di root DOM, tampilkan info iframe & semua button
    iframes = driver.find_elements(By.TAG_NAME, "iframe")
    print(f"[DEBUG] {START_XPATH} tidak ada. Jumlah iframe: {len(iframes)}")
    for btn in driver.find_elements(By.TAG_NAME, "button"):
        print(
            f"  button: id={btn.get_attribute('id')!r} class={btn.get_attribute('class')!r} "
            f"text={btn.text!r} displayed={btn.is_displayed()}"
        )
    raise RuntimeError("Tombol Start tidak ketemu di root DOM.")


def extract_fields(text: str) -> tuple[str, str, str, str]:
    is_template2 = bool(
        re.search(
            r"invoicely|Unit\s*price|Item\s*Description|Sales\s*Tax|PO\s*\d+|\b20\d{2}-\d{2}-\d{2}\b",
            text,
            re.I,
        )
    )

    if is_template2:
        inv_no_m = re.search(r"Invoice\s*#\s*(\d+)", text, re.I)
        date_m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text)
        inv_date = (
            datetime.strptime(date_m.group(1), "%Y-%m-%d").strftime("%d-%m-%Y")
            if date_m
            else ""
        )
        totals = re.findall(
            r"(?:^|\n)[\s|]*Total\b(?!\s*\()[^\d\n]*([\d,]+\.\d{2})", text, re.I
        )
        total_val = totals[-1] if totals else ""
    else:
        inv_no_m = re.search(r"#\s*(\d+)", text)
        date_m = re.search(
            r"Date\s*:?\s*([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})", text, re.I
        )
        if date_m:
            mon = MONTHS.get(date_m.group(1)[:3].lower(), 0)
            inv_date = (
                f"{int(date_m.group(2)):02d}-{mon:02d}-{date_m.group(3)}" if mon else ""
            )
        else:
            inv_date = ""

        total_m = re.search(r"Balance\s*Due\s*:?\s*[^\d\n]*([\d,]+\.\d{2})", text, re.I)
        if total_m:
            total_val = total_m.group(1)
        else:
            totals = re.findall(
                r"(?:^|\n)[\s|]*Total\b(?!\s*\()[^\d\n]*([\d,]+\.\d{2})", text, re.I
            )
            total_val = totals[-1] if totals else ""

    inv_no = inv_no_m.group(1) if inv_no_m else ""
    total_due = f"{float(total_val.replace(',', '')):.2f}" if total_val else ""

    head = re.split(r"Bill\s*To\s*:?|Att\s*:", text, maxsplit=1, flags=re.I)[0]
    comp_m = re.search(r"(?:^|\n)([^\n]+)\n+\d+\s+[A-Za-z]", head)
    company = comp_m.group(1).strip() if comp_m else ""
    company = re.sub(
        r"\s*(?:\||\s+(?:INVOICE|Date\s*:?|Balance\s*Due\s*:?|20\d{2}-\d{2}-\d{2})).*$",
        "",
        company,
        flags=re.I,
    ).strip()

    return inv_no, inv_date, company, total_due


def parse_invoice(img_path: str) -> tuple[str, str, str, str]:
    img = Image.open(img_path).convert("L")
    img = img.resize((img.width * 2, img.height * 2), Image.LANCZOS)

    raw_text = pytesseract.image_to_string(img, config="--psm 3")
    fields = list(extract_fields(raw_text))

    if not all(fields):
        alt_text = pytesseract.image_to_string(img, config="--psm 6")
        alt_fields = extract_fields(alt_text)
        fields = [cur or alt for cur, alt in zip(fields, alt_fields)]

    if not all(fields):
        print(f"  [WARN] Ada field kosong di {img_path}: {fields}")
        print("  --- Raw OCR (--psm 3) ---")
        print(raw_text[:600])

    return tuple(fields)  # type: ignore[return-value]


def print_results(data: list[list[str]], skipped: int, elapsed: float) -> None:
    headers = ["ID", "DueDate", "InvoiceNo", "InvoiceDate", "CompanyName", "TotalDue"]
    print("\n=== HASIL EKSTRAKSI ===")
    if not data:
        print(
            f"Tidak ada invoice yang jatuh tempo (skip: {skipped}, waktu: {elapsed:.2f}s)."
        )
        return

    widths = [
        max(len(h), *(len(row[i]) for row in data)) for i, h in enumerate(headers)
    ]
    fmt = " | ".join(
        f"{{:<{w}}}" if i < 5 else f"{{:>{w}}}" for i, w in enumerate(widths)
    )
    sep = "-" * (sum(widths) + 3 * (len(widths) - 1))

    print(fmt.format(*headers))
    print(sep)
    for row in data:
        print(fmt.format(*row))
    print(sep)
    print(
        f"Scan: {len(data) + skipped} | Masuk CSV: {len(data)} | "
        f"Skip: {skipped} | Waktu: {elapsed:.2f}s"
    )
    print(f"CSV: {os.path.abspath(OUTPUT_CSV)}")


def wait_before_close(seconds: int) -> None:
    for s in range(seconds, 0, -1):
        print(f"\rMenutup browser dalam {s:2d} detik...", end="", flush=True)
        time.sleep(1)
    print("\rBrowser ditutup.                  ")


def main() -> None:
    os.makedirs(INVOICE_DIR, exist_ok=True)
    today = date.today()
    data: list[list[str]] = []
    skipped = 0
    has_missing = False
    start_time = time.perf_counter()

    options = webdriver.FirefoxOptions()
    options.add_argument("--window-size=1440,900")
    options.add_argument("--start-maximized")
    driver = webdriver.Firefox(options=options)
    wait = WebDriverWait(
        driver,
        15,
        ignored_exceptions=(NoSuchElementException, StaleElementReferenceException),
    )

    try:
        driver.get(URL)
        wait.until(
            EC.visibility_of_element_located((By.XPATH, f"{ROW_XPATH}[1]/td[2]"))
        )

        # 1. Klik Start terlebih dahulu
        if LIVE_MODE:
            click_start(driver, wait)
            start_time = time.perf_counter()
            time.sleep(0.3)
            wait.until(
                EC.visibility_of_element_located((By.XPATH, f"{ROW_XPATH}[1]/td[2]"))
            )

        # 2. Scrape 3 halaman + filter DueDate <= hari ini + download + OCR
        page = 1
        while True:
            rows = driver.find_elements(By.XPATH, ROW_XPATH)
            first_id = driver.find_element(
                By.XPATH, f"{ROW_XPATH}[1]/td[2]"
            ).text.strip()
            print(f"--- Halaman {page} ({len(rows)} baris) ---")

            for i in range(1, len(rows) + 1):
                inv_id = driver.find_element(
                    By.XPATH, f"{ROW_XPATH}[{i}]/td[2]"
                ).text.strip()
                due_str = driver.find_element(
                    By.XPATH, f"{ROW_XPATH}[{i}]/td[3]"
                ).text.strip()
                due_date = datetime.strptime(due_str, "%d-%m-%Y").date()

                if due_date > today:
                    skipped += 1
                    print(f"  [SKIP] {inv_id} | {due_str}")
                    continue

                href = driver.find_element(
                    By.XPATH, f"{ROW_XPATH}[{i}]/td[4]/a"
                ).get_attribute("href")
                img_url = urljoin(URL, href)
                ext = os.path.splitext(img_url.split("?")[0])[1] or ".jpg"
                img_path = os.path.join(INVOICE_DIR, f"{inv_id}{ext}")
                urllib.request.urlretrieve(img_url, img_path)

                extracted = parse_invoice(img_path)
                if not all(extracted):
                    has_missing = True

                row_data = [inv_id, due_str, *extracted]
                status = "WARN" if not all(extracted) else "OK"
                print(
                    f"  [{status}] {inv_id} | {due_str} | #{extracted[0]} | {extracted[3]}"
                )
                data.append(row_data)

            next_btn = driver.find_element(By.XPATH, NEXT_XPATH)
            classes = (next_btn.get_attribute("class") or "").lower()
            aria_disabled = (next_btn.get_attribute("aria-disabled") or "").lower()
            if "disabled" in classes or aria_disabled == "true":
                break

            next_btn.click()
            wait.until(
                lambda d: (
                    d.find_element(By.XPATH, f"{ROW_XPATH}[1]/td[2]").text.strip()
                    != first_id
                )
            )
            page += 1

        # 3. Simpan CSV (default csv.writer = CRLF \r\n sesuai example.csv)
        with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(
                ["ID", "DueDate", "InvoiceNo", "InvoiceDate", "CompanyName", "TotalDue"]
            )
            writer.writerows(data)

        elapsed = time.perf_counter() - start_time
        print_results(data, skipped, elapsed)

        # 4. Upload di halaman 3
        if LIVE_MODE:
            if not data or has_missing:
                print(
                    "[STOP] Upload dibatalkan karena ada data kosong / tidak ada baris valid."
                )
            else:
                file_input = wait.until(
                    EC.presence_of_element_located((By.XPATH, UPLOAD_XPATH))
                )
                file_input.send_keys(os.path.abspath(OUTPUT_CSV))
                print("[UPLOAD] result.csv berhasil di-input ke halaman 3.")
    finally:
        wait_before_close(CLOSE_DELAY_SEC)
        driver.quit()


if __name__ == "__main__":
    main()
