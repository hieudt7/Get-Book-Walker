import argparse
import sys
import ujson as json
import logging
import requests
from shutil import move, rmtree
from urllib.parse import urlparse
from getpass import getpass
from pathlib import Path
from contextlib import suppress
from selenium.common.exceptions import WebDriverException, TimeoutException, NoSuchWindowException
from bookphucker import Config
from bookphucker.exc import RequiresCapcha
from bookphucker.commonvars import config_path, cache_path


def parse_book_inputs(book_pages: list[str], region: str) -> tuple[list[str], str]:
    """
    Parse book inputs and return list of book UUIDs and detected region.
    Supports both single books and comma-separated lists.
    """
    book_uuids = []
    detected_region = region
    
    # Flatten input - support comma-separated lists
    all_inputs = []
    for book_page in book_pages:
        if ',' in book_page:
            all_inputs.extend([item.strip() for item in book_page.split(',')])
        else:
            all_inputs.append(book_page)
    
    print(f"📚 Processing {len(all_inputs)} book(s):")
    
    for i, book_page in enumerate(all_inputs, 1):
        if "bookwalker" in book_page:
            if not book_page.startswith("http"):
                book_page = "https://" + book_page
            book_url = urlparse(book_page)
            if ".jp" in book_url.hostname:
                if detected_region == "auto":
                    detected_region = "jp"
                book_uuid = book_url.path
                print(f"  {i}. [JP] {book_uuid}")
            elif ".com.tw" in book_url.hostname:
                if detected_region == "auto":
                    detected_region = "tw"
                book_id = ''
                if book_url.path.startswith("/product/"):
                    book_id = book_url.path.removeprefix("/product/").split("/")[0]
                    r = requests.head(
                        f"https://www.bookwalker.com.tw/browserViewer/{book_id}/trial")
                    book_url = urlparse(r.headers["Location"])
                query = book_url.query
                book_uuid = dict([param.split("=")
                                 for param in query.split("&")])["cid"]
                print(f"  {i}. [TW] {book_uuid}{f' ({book_id})' if book_id else ''}")
        else:
            book_uuid = book_page
            print(f"  {i}. [UUID] {book_uuid}")
        book_uuids.append(book_uuid.strip('/')[-36:])
    
    return book_uuids, detected_region


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("book_pages", help="Book page URLs or UUIDs (supports comma-separated lists)", nargs='+')
    parser.add_argument("-r", "--region", help="The region of the bookwalker site",
                        default="auto", choices=["jp", "tw", "auto"])
    parser.add_argument("--no-cache", help="Clear cache directory (cookies, etc.)",
                        action="store_true")
    parser.add_argument("--overwrite", help="Overwrite existing files",
                        action="store_true")
    parser.add_argument("--single-page", help="Enable single page mode (JP only)",
                        action="store_true")
    parser.add_argument("--vertical", help="Use vertical scroll navigation instead of horizontal (JP only)",
                        action="store_true")


    args = parser.parse_args()
    
    # Parse book inputs and get UUIDs
    book_uuids, region = parse_book_inputs(args.book_pages, args.region)
    
    print(f"\n🎯 Total books to process: {len(book_uuids)}")
    print(f"🌍 Detected region: {region.upper()}")
    print("="*50)

    match region:
        case "jp" | "auto":
            from bookphucker.jp import login, download_book, logout
        case "tw":
            from bookphucker.tw import login, download_book, logout

    if not config_path.exists():
        user_input = input(
            "Config file not found. Would you like to create one? (Y/n) ").strip().lower() or "y"
        if user_input == "y":
            username = input("Enter your username: ") or None
            password = getpass("Enter your password: ") or None
            cfg = Config(username=username, password=password)
            config_path.write_text(
                json.dumps(cfg.model_dump(mode="json"), indent=2), encoding = "utf-8")
            print(f"Config file created at {config_path}")
        else:
            cfg = Config()  # Use defaults if user doesn't want to create config
    else:
        print(f"Config file found at {config_path}")
        d = json.loads(config_path.read_text())
        cfg, updated = Config.from_dict(d)
        if updated:
            move(config_path, config_path.with_suffix(".bak"))
            config_path.write_text(
                json.dumps(cfg.model_dump(mode="json"), indent=2), encoding = "utf-8")
            print(f"Config file updated at {config_path}")

    if args.no_cache and cache_path.exists():
        rmtree(cache_path)
        cache_path.mkdir()
        print(f"Cache directory cleared at {cache_path}")

    driver = cfg.get_webdriver()
    cfg.config_logging()

    try:
        username = '' if cfg.manual_login else (
            cfg.username or input("Enter your username: "))
        password = '' if cfg.manual_login else (
            cfg.password or getpass("Enter your password: "))
        max_login_retries = 1
        login_retry = 0
        manual_login = cfg.manual_login or not any([username, password])
        if manual_login and cfg.headless:
            print("Manual login required, but browser is headless.")
            user_input = input(
                "Would you like to stay headless? (Y/n) ").strip().lower() or "y"
            if user_input != "y":
                driver.quit()
                cfg.headless = False
                driver = cfg.get_webdriver()
        while True:
            try:
                login(driver, username, password, error_on_captcha=cfg.headless)
            except RequiresCapcha:
                print("Captcha required, but browser is headless.")
                user_input = input(
                    "Would you like to continue with non-headless browser? (y/N) ").strip().lower() or "y"
                if user_input != "y":
                    return 2
                driver.quit()
                cfg.headless = False
                driver = cfg.get_webdriver()
                login(driver, username, password)

            try:
                # Crawl từng book một cách tuần tự
                successful_books = 0
                failed_books = 0
                
                for i, book_uuid in enumerate(book_uuids, 1):
                    print(f"\n📖 Processing book {i}/{len(book_uuids)}: {book_uuid}")
                    print("-" * 30)
                    logging.info("Processing book %d/%d: %s", i, len(book_uuids), book_uuid)
                    
                    try:
                        # Enable single page mode if requested
                        if args.single_page:
                            cfg.single_page_mode = True
                        # Enable vertical mode if requested  
                        if args.vertical:
                            cfg.isHorizontal = False
                        download_book(driver, cfg, book_uuid, overwrite=args.overwrite)
                        successful_books += 1
                        print(f"✅ Successfully completed book {i}/{len(book_uuids)}")
                        logging.info("Successfully completed book %d/%d: %s", i, len(book_uuids), book_uuid)
                    except Exception as book_error:
                        failed_books += 1
                        print(f"❌ Failed to download book {i}/{len(book_uuids)}: {str(book_error)}")
                        logging.error("Failed to download book %s: %s", book_uuid, str(book_error))
                        # Continue với book tiếp theo thay vì dừng toàn bộ process
                        continue
                
                # Summary
                print(f"\n🎉 Batch crawling completed!")
                print(f"✅ Successful: {successful_books}/{len(book_uuids)} books")
                print(f"❌ Failed: {failed_books}/{len(book_uuids)} books")
                if successful_books > 0:
                    print(f"📁 Books saved in: ./babies/")
                print("="*50)
            except TimeoutException:
                if "ERROR998" in driver.page_source:
                    logging.error("Error 998: Must log out from another device")
                    login_retry += 1
                    if login_retry > max_login_retries:
                        raise
                    logging.warning("Retrying login %s/%s", login_retry, max_login_retries)
                    logout(driver)
                    continue
                else:
                    raise
            break
    except NoSuchWindowException:
        logging.error("Browser window was closed unexpectedly. This might be due to:")
        logging.error("1. Browser crashed or was manually closed")
        logging.error("2. System ran out of memory")
        logging.error("3. Chrome/Chromium version incompatibility")
        logging.error("Try running with --no-cache or restart the application.")
        return 1
    except Exception as e:
        try:
            Path("error.html").write_text(driver.page_source, encoding = "utf-8")
            Path("error.png").write_bytes(driver.get_screenshot_as_png())
            logging.error(
                "An error occurred. Please check error.html and error.png for more information.")
        except Exception:
            logging.error("Could not save error files - browser window may be closed")
        raise e
    except KeyboardInterrupt:
        print("Exiting...")
    finally:
        with suppress(WebDriverException):
            driver.quit()


if __name__ == "__main__":
    sys.exit(main())
