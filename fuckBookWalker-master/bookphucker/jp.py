import ujson as json
import bs4
import io
import logging
import time
from typing import cast
from rich.progress import track
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.common.exceptions import NoSuchElementException, TimeoutException
from selenium.common.exceptions import JavascriptException
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from time import sleep
from pathlib import Path
from bookphucker import Config
from contextlib import suppress
from PIL import Image
from base64 import b64decode
from collections import deque
import numpy as np
from .exc import RequiresCapcha
from .utils import find_click, save_cookies, recover_cookies

domain = "bookwalker.jp"


def capture_high_quality_canvas(driver: webdriver.Chrome, canvas, scale_factor: float) -> str:
    """
    Capture canvas with highest possible quality
    
    Args:
        driver: WebDriver instance
        canvas: Canvas element
        scale_factor: Scaling factor for quality enhancement
        
    Returns:
        Base64 encoded PNG data
    """
    return driver.execute_script(f"""
        const canvas = arguments[0];
        const ctx = canvas.getContext('2d');
        const originalWidth = canvas.width;
        const originalHeight = canvas.height;
        
        // Method 1: Try to get original high-res canvas if available
        let finalCanvas = canvas;
        
        // Check if there's a higher resolution version in the same container
        const container = canvas.closest('.currentScreen') || canvas.parentElement;
        if (container) {{
            const canvases = container.querySelectorAll('canvas');
            for (let c of canvases) {{
                if (c.width > originalWidth || c.height > originalHeight) {{
                    console.log('Found higher resolution canvas:', c.width, 'x', c.height);
                    finalCanvas = c;
                    break;
                }}
            }}
        }}
        
        // Method 2: Create high-quality scaled version if needed
        if (finalCanvas === canvas && {scale_factor} > 1) {{
            const scaledCanvas = document.createElement('canvas');
            const targetWidth = Math.round(originalWidth * {scale_factor});
            const targetHeight = Math.round(originalHeight * {scale_factor});
            
            scaledCanvas.width = targetWidth;
            scaledCanvas.height = targetHeight;
            const scaledCtx = scaledCanvas.getContext('2d');
            
            // Use highest quality settings
            scaledCtx.imageSmoothingEnabled = true;
            scaledCtx.imageSmoothingQuality = 'high';
            scaledCtx.textRenderingOptimization = 'optimizeQuality';
            
            // Scale with proper interpolation
            scaledCtx.scale({scale_factor}, {scale_factor});
            scaledCtx.drawImage(canvas, 0, 0);
            
            console.log('Scaled canvas from', originalWidth, 'x', originalHeight, 'to', targetWidth, 'x', targetHeight);
            finalCanvas = scaledCanvas;
        }}
        
        // Method 3: Try to get actual image data from BookWalker if possible
        try {{
            // Check if BookWalker has higher quality image data available
            const imageElements = container ? container.querySelectorAll('img') : [];
            for (let img of imageElements) {{
                if (img.naturalWidth > originalWidth && img.complete) {{
                    console.log('Found higher resolution image:', img.naturalWidth, 'x', img.naturalHeight);
                    const imgCanvas = document.createElement('canvas');
                    imgCanvas.width = img.naturalWidth;
                    imgCanvas.height = img.naturalHeight;
                    const imgCtx = imgCanvas.getContext('2d');
                    imgCtx.drawImage(img, 0, 0);
                    finalCanvas = imgCanvas;
                    break;
                }}
            }}
        }} catch (e) {{
            console.log('Could not access image elements:', e);
        }}
        
        // Return with maximum PNG quality (no compression)
        return finalCanvas.toDataURL('image/png', 1.0).slice(22);
    """, canvas)


def crop_whitespace(img: Image.Image, threshold: int = 240, timeout: float = 5.0) -> Image.Image:
    """
    Crop whitespace/empty areas from image
    
    Args:
        img: PIL Image to crop
        threshold: RGB value threshold for considering pixel as "white/empty" (0-255)
        timeout: Maximum time to spend on cropping (seconds)
    
    Returns:
        Cropped PIL Image
    """
    import signal
    
    def timeout_handler(signum, frame):
        raise TimeoutError("Cropping timeout")
    
    try:
        # Set timeout protection
        signal.signal(signal.SIGALRM, timeout_handler)
        signal.alarm(int(timeout))
        
        start_time = time.time()
        # Convert to numpy array for faster processing
        img_array = np.array(img)
        
        # Handle both RGB and RGBA images
        if len(img_array.shape) == 3:
            # For RGB/RGBA, check if all channels are above threshold (whitish)
            if img_array.shape[2] == 4:  # RGBA
                # Consider pixel "empty" if RGB channels are all > threshold OR alpha < 50
                mask = np.logical_or(
                    np.all(img_array[:, :, :3] > threshold, axis=2),
                    img_array[:, :, 3] < 50  # Low alpha = transparent
                )
            else:  # RGB
                # Consider pixel "empty" if all RGB channels > threshold
                mask = np.all(img_array > threshold, axis=2)
        else:
            # Grayscale
            mask = img_array > threshold
        
        # Find content boundaries
        # Get coordinates where mask is False (content pixels)
        content_coords = np.where(~mask)
        
        if len(content_coords[0]) == 0:
            # No content found, return original
            logging.warning("No content detected for cropping, keeping original")
            return img
        
        # Find bounding box
        top = np.min(content_coords[0])
        bottom = np.max(content_coords[0])
        left = np.min(content_coords[1])
        right = np.max(content_coords[1])
        
        # Add small padding to avoid cutting off content
        padding = 5
        height, width = img_array.shape[:2]
        
        top = max(0, top - padding)
        bottom = min(height - 1, bottom + padding)
        left = max(0, left - padding)
        right = min(width - 1, right + padding)
        
        # Crop the image
        cropped = img.crop((left, top, right + 1, bottom + 1))
        
        # Log cropping info
        original_size = img.size
        cropped_size = cropped.size
        saved_pixels = (original_size[0] * original_size[1]) - (cropped_size[0] * cropped_size[1])
        if saved_pixels > 0:
            logging.debug("Cropped image: %dx%d → %dx%d (saved %d pixels)", 
                         original_size[0], original_size[1], 
                         cropped_size[0], cropped_size[1], saved_pixels)
        
        # Clear timeout
        signal.alarm(0)
        
        # Log performance
        elapsed = time.time() - start_time
        if elapsed > 1.0:
            logging.debug("Cropping took %.2fs", elapsed)
        
        return cropped
        
    except (Exception, TimeoutError) as e:
        # Clear timeout
        signal.alarm(0)
        logging.warning("Failed to crop whitespace: %s", str(e))
        return img  # Return original on error


def validate_login(driver: webdriver.Chrome) -> bool:
    url = f"https://member.{domain}/app/03/my/profile"
    driver.get(url)
    with suppress(TimeoutException):
        WebDriverWait(driver, 1).until(lambda x: "ES0001" in x.page_source)
        return False
    try:
        WebDriverWait(driver, 2).until(EC.url_to_be(url))
        return True
    except TimeoutException:
        return False


def login(driver: webdriver.Chrome, username: str, password: str, error_on_captcha=False):
    """
    Leave username and password empty for manual login
    """
    if (recover_cookies(driver, f"https://{domain}/")
        and recover_cookies(driver, f"https://member.{domain}/app/03/my/profile")
            and validate_login(driver)):
        logging.info("Recovered cookies")
        return
    driver.delete_all_cookies()
    driver.get(f"https://{domain}/")
    driver.execute_script("sendGa(1,'グローバルナビ','クリック','ヘッダログイン');")
    driver.get(f"https://member.{domain}/app/03/webstore/cooperation?r=top%2F")
    WebDriverWait(driver, 10).until(
        EC.presence_of_element_located((By.ID, "mailAddress")))

    if username or password:
        sleep(2)
        driver.find_element(By.ID, "mailAddress").send_keys(username)
        sleep(.2)
        driver.find_element(By.ID, "password").send_keys(password)
        sleep(.2)

        try:
            find_click(driver, By.ID, "loginBtn", 1)
        except NoSuchElementException:
            find_click(driver, By.ID, "recaptchaLoginBtn")
            # check if google recaptcha iframe exists
            with suppress(TimeoutException):
                WebDriverWait(driver, 2).until(
                    EC.visibility_of_element_located(
                        (By.CSS_SELECTOR,
                         "iframe[src^='https://www.recaptcha.net/recaptcha/api2/bframe']")))
                if error_on_captcha:
                    raise RequiresCapcha()
    else:
        print("Manual login required")

    init_time = time.time()
    timeout = 10
    with suppress(NoSuchElementException):
        if driver.find_element(
            By.CSS_SELECTOR,
            "iframe[src^='https://www.recaptcha.net/recaptcha/api2/bframe']"
        ).is_displayed():
            timeout = 180
    while True:
        cookies = driver.get_cookies()
        if any(c["name"] == "bwmember" for c in cookies):
            break
        if time.time() - init_time > timeout:
            raise TimeoutException("Cookies retrieval timeout")
        sleep(.1)

    save_cookies(driver, f"https://{domain}/")
    save_cookies(driver, f"https://member.{domain}/app/03/my/profile")


def logout(driver: webdriver.Chrome):
    driver.get(f"https://member.{domain}/app/03/my/profile")
    find_click(driver, By.CLASS_NAME, "l-header__logout")


def wait4loading(driver: webdriver.Chrome, timeout: int = 30):
    # wait until all loading overlays have disappeared
    WebDriverWait(driver, timeout).until_not(
        lambda d: any(e.is_displayed()
                      for e in d.find_elements(By.CLASS_NAME, "loading"))
    )
    # Debug: print the CSS visibility for each loading element
    print([e.get_attribute("style")
          for e in driver.find_elements(By.CLASS_NAME, "loading")])


def get_menu(driver: webdriver.Chrome) -> str:
    obj_name = driver.execute_script(
        "for (let k in NFBR.a6G.Initializer){"
        "if (NFBR.a6G.Initializer[k]['menu'] !== undefined){ return k; }}")
    return f"NFBR.a6G.Initializer.{obj_name}.menu"


def get_total_pages(driver: webdriver.Chrome):
    return driver.execute_script(
        f"return {get_menu(driver)}.model.attributes.a2u.X2g.length")


def get_total_spreads(driver: webdriver.Chrome):
    return driver.execute_script(
        f"return {get_menu(driver)}.model.attributes.a2u.X2g.length")


def get_current_page(driver: webdriver.Chrome):
    pages = driver.execute_script(
        f"return {get_menu(driver)}.model.attributes.viewera6e.getPageIndex()")
    return pages+1


def get_current_spread(driver: webdriver.Chrome):
    return 1 + driver.execute_script(
        f"return {get_menu(driver)}.model.attributes.viewera6e.getSpreadIndex()")


def go2page(driver: webdriver.Chrome, page: int):
    driver.execute_script(f"{get_menu(driver)}.options.a6l.moveToPage({page-1});")


def go2spread(driver: webdriver.Chrome, spread: int):
    page_index = driver.execute_script(
        f"return {get_menu(driver)}.model.attributes.a2u.X2g[{spread-1}].pageIndex")
    go2page(driver, page_index+1)


def scroll_to_page_vertical(driver: webdriver.Chrome, page: int, total_pages: int):
    """Navigate to page using vertical scroll (for vertical reading mode)"""
    try:
        from selenium.webdriver.common.keys import Keys
        
        # Get current page to determine navigation direction
        current_page = get_current_page_vertical(driver, total_pages)
        
        if page == current_page:
            logging.debug("Already on page %s", page)
            return
        
        # Focus on the canvas/body for keyboard navigation
        try:
            canvas = driver.find_element(By.CSS_SELECTOR, ".currentScreen canvas")
            canvas.click()  # Focus on canvas
        except:
            body = driver.find_element(By.TAG_NAME, "body")
            body.click()  # Fallback to body
        
        sleep(0.2)
        
        # Navigate using keyboard (more reliable for BookWalker vertical mode)
        if page > current_page:
            # Navigate forward
            steps = page - current_page
            for i in range(steps):
                # Try multiple methods for forward navigation
                try:
                    # Method 1: Arrow down key
                    driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ARROW_DOWN)
                    sleep(0.3)
                    
                    # Method 2: If that doesn't work, try Page Down
                    if get_current_page_vertical(driver, total_pages) == current_page:
                        driver.find_element(By.TAG_NAME, "body").send_keys(Keys.PAGE_DOWN)
                        sleep(0.3)
                    
                    # Method 3: Wheel scroll down as last resort
                    if get_current_page_vertical(driver, total_pages) == current_page:
                        driver.execute_script("window.scrollBy(0, window.innerHeight * 0.8);")
                        sleep(0.3)
                        
                except Exception as nav_error:
                    logging.warning("Navigation step %s failed: %s", i+1, str(nav_error))
                    continue
                    
                # Check if we've reached the target
                if get_current_page_vertical(driver, total_pages) >= page:
                    break
                    
        elif page < current_page:
            # Navigate backward
            steps = current_page - page
            for i in range(steps):
                try:
                    # Method 1: Arrow up key
                    driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ARROW_UP)
                    sleep(0.3)
                    
                    # Method 2: Page Up
                    if get_current_page_vertical(driver, total_pages) == current_page:
                        driver.find_element(By.TAG_NAME, "body").send_keys(Keys.PAGE_UP)
                        sleep(0.3)
                    
                    # Method 3: Wheel scroll up
                    if get_current_page_vertical(driver, total_pages) == current_page:
                        driver.execute_script("window.scrollBy(0, -window.innerHeight * 0.8);")
                        sleep(0.3)
                        
                except Exception as nav_error:
                    logging.warning("Backward navigation step %s failed: %s", i+1, str(nav_error))
                    continue
                    
                # Check if we've reached the target
                if get_current_page_vertical(driver, total_pages) <= page:
                    break
        
        # Final wait for content to load
        sleep(0.5)
        logging.debug("Navigated to page %s using vertical scroll", page)
        
    except Exception as e:
        logging.warning("Vertical scroll failed for page %s: %s", page, str(e))
        # Fallback to horizontal navigation
        try:
            go2page(driver, page)
        except:
            logging.error("Both vertical and horizontal navigation failed for page %s", page)


def get_current_page_vertical(driver: webdriver.Chrome, total_pages: int):
    """Estimate current page in vertical mode based on scroll position"""
    try:
        scroll_info = driver.execute_script("""
            const canvas = document.querySelector('.currentScreen canvas');
            const container = canvas ? (canvas.closest('.viewer-container') || canvas.parentElement) : null;
            
            if (container && container.scrollHeight > container.clientHeight) {
                return {
                    scrollTop: container.scrollTop,
                    scrollHeight: container.scrollHeight,
                    clientHeight: container.clientHeight
                };
            } else {
                return {
                    scrollTop: window.pageYOffset || document.documentElement.scrollTop,
                    scrollHeight: document.documentElement.scrollHeight,
                    clientHeight: window.innerHeight
                };
            }
        """)
        
        if scroll_info:
            scroll_percentage = scroll_info['scrollTop'] / max(1, scroll_info['scrollHeight'] - scroll_info['clientHeight'])
            estimated_page = int(scroll_percentage * total_pages) + 1
            return min(max(1, estimated_page), total_pages)
        
    except Exception as e:
        logging.debug("Could not get vertical scroll position: %s", str(e))
    
    # Fallback to horizontal method
    return get_current_page(driver)



def download_book(driver: webdriver.Chrome, cfg: Config, book_uuid: str, overwrite):
    logging.info("Downloading book %s", book_uuid)
    driver.get(
        f"https://member.{domain}/app/03/webstore/cooperation?r=de{book_uuid}%2F")
    WebDriverWait(driver, 30).until(
        EC.presence_of_element_located((By.CLASS_NAME, "t-c-product-main-data__title")))

    soup = bs4.BeautifulSoup(driver.page_source, "lxml")

    title_blk = soup.find(class_="t-c-product-main-data__title")
    if title_blk is None:
        raise ValueError("Title not found")
    title = title_blk.text.strip()
    authors_blk = soup.find(class_="t-c-product-main-data__authors")
    authors = [a.text.strip() for a in cast(bs4.Tag, authors_blk).find_all("dd")]

    logging.info("Titled %s by %s", title, ", ".join(authors))

    driver.set_window_size(*cfg.viewer_size)

    with suppress(TimeoutException):
        WebDriverWait(driver, 3).until(EC.presence_of_element_located(
            (By.CLASS_NAME, "gdpr-accept"))
        )
        find_click(driver, By.CLASS_NAME, "gdpr-accept")

    WebDriverWait(driver, 30).until(
        EC.presence_of_element_located((By.CLASS_NAME, "t-c-read-button")))

    find_click(driver, By.CLASS_NAME, "t-c-read-button")

    save_dir = Path(f"babies/{title}")
    save_dir.mkdir(exist_ok=True, parents=True)
    meta_path = save_dir / "meta.json"
    meta_path.write_text(json.dumps(
        {"title": title, "authors": authors},
        ensure_ascii=False, indent=2), encoding="utf-8")

    driver.switch_to.window(driver.window_handles[-1])

    WebDriverWait(driver, 30).until(
        EC.presence_of_element_located((By.CSS_SELECTOR, ".currentScreen canvas")))

    WebDriverWait(driver, 30).until(
        EC.invisibility_of_element_located((By.CLASS_NAME, "progressbar")))

    init_time = time.time()
    
    # Get total spreads (same for both modes)
    while True:
        try:
            total_spreads = get_total_spreads(driver)
            break
        except JavascriptException:
            if time.time() - init_time > 30:
                raise TimeoutException("Total spreads retrieval timeout")
    
    if cfg.single_page_mode:
        logging.info("Single page mode - Total spreads: %s", total_spreads)
    else:
        logging.info("Spread mode - Total spreads: %s", total_spreads)
    
    if not cfg.isHorizontal:
        logging.info("Using vertical scroll navigation mode")
    
    # Configure reading mode via web interface
    settings_needed = cfg.single_page_mode or not cfg.isHorizontal
    
    if settings_needed:
        logging.info("Opening settings to configure reading mode...")
        try:
            # Step 1: Click on screen to show controls
            canvas = driver.find_element(By.CSS_SELECTOR, ".currentScreen canvas")
            driver.execute_script("arguments[0].click();", canvas)
            sleep(0.5)
            
            # Step 2: Click on settings panel
            try:
                settings_button = driver.find_element(By.ID, "showSettingPanel")
                settings_button.click()
                sleep(1)
                logging.info("Opened settings panel")
                
                # Step 3: Set page transition axis (horizontal/vertical)
                if not cfg.isHorizontal:
                    try:
                        vertical_radio = driver.find_element(By.ID, "pageTransitionAxis_vertical")
                        vertical_label = driver.find_element(By.CSS_SELECTOR, "label[for='pageTransitionAxis_vertical']")
                        vertical_label.click()
                        sleep(1)
                        logging.info("Successfully switched to vertical page transition mode")
                    except Exception as e:
                        logging.warning("Could not click pageTransitionAxis_vertical: %s", str(e))
                
                # Step 4: Set spread mode (single/spread)
                if cfg.single_page_mode:
                    try:
                        single_page_radio = driver.find_element(By.ID, "spread_false")
                        # Click the label instead of the hidden radio button
                        single_page_label = driver.find_element(By.CSS_SELECTOR, "label[for='spread_false']")
                        single_page_label.click()
                        sleep(1)
                        logging.info("Successfully switched to single page mode (spread_false)")
                    except Exception as e:
                        logging.warning("Could not click spread_false: %s", str(e))
                
                # Step 5: Close settings panel by clicking elsewhere
                driver.execute_script("arguments[0].click();", canvas)
                sleep(2)  # Wait longer for UI mode to fully switch
                    
            except Exception as e:
                logging.warning("Could not find showSettingPanel: %s", str(e))
            
        except Exception as e:
            logging.warning("Could not configure reading mode: %s", str(e))
    
    # Wait for UI mode changes to take effect
    if settings_needed:
        logging.info("Waiting for UI mode changes to take effect...")
        sleep(3)  # Extra wait for mode transition
    
    go2spread(driver, 1)
    sleep(2)
    
    # Additional wait for vertical mode to fully initialize
    if not cfg.isHorizontal:
        logging.info("Allowing vertical mode to fully initialize...")
        sleep(2)
    
    prev_imgs = deque[bytes](maxlen=2)  # used for checking update for 2 buffers
    max_retries = 60
    
    # Main processing loop
    if cfg.single_page_mode:
        # Single page mode: navigate by individual pages
        description = "Downloading Pages"
        logging.info("Using single page mode navigation")
        
        # Get total pages from HTML pageSliderCounter (most reliable)
        try:
            # Wait a bit for UI to fully load after mode changes
            sleep(2)
            
            # Click on screen to show controls (same as settings)
            canvas = driver.find_element(By.CSS_SELECTOR, ".currentScreen canvas")
            driver.execute_script("arguments[0].click();", canvas)
            sleep(0.5)  # Wait for controls to appear
            
            # Get page count from HTML element
            page_counter = driver.find_element(By.ID, "pageSliderCounter")
            counter_text = page_counter.text.strip()  # e.g., "2/256"
            
            if "/" in counter_text:
                total_pages = int(counter_text.split("/")[1])
                logging.info("Got total pages from HTML counter: %s", total_pages)
            else:
                raise ValueError(f"Invalid counter format: {counter_text}")
            
            # Click canvas again to hide controls
            driver.execute_script("arguments[0].click();", canvas)
            sleep(0.3)
                
        except Exception as e:
            logging.warning("Failed to get page count from HTML, using spreads * 2: %s", str(e))
            total_pages = total_spreads * 2
            logging.info("Fallback total pages: %s", total_pages)
        
        book_ended_early = False
        for current_page in track(range(1, total_pages + 1), description=description, total=total_pages):
            # Navigate to page based on mode
            if cfg.isHorizontal:
                # Horizontal navigation (original)
                go2page(driver, current_page)
                
                # Protection against infinite loop for non-existent pages
                navigation_timeout = 0
                max_navigation_attempts = 30  # 3 seconds max
                
                while get_current_page(driver) != current_page:
                    sleep(0.1)
                    navigation_timeout += 1
                    
                    if navigation_timeout >= max_navigation_attempts:
                        actual_current = get_current_page(driver)
                        logging.warning("Cannot navigate to page %s (stuck at %s). Likely reached end of book.", 
                                      current_page, actual_current)
                        logging.info("Stopping download at page %s. Total downloaded: %s pages", 
                                   actual_current, actual_current)
                        book_ended_early = True
                        break  # Break from page loop, go to cleanup
            else:
                # Vertical scroll navigation
                scroll_to_page_vertical(driver, current_page, total_pages)
                # Wait longer for vertical scroll to settle and content to load
                sleep(1.0)
                wait4loading(driver)
                # Extra wait for vertical mode content loading
                sleep(0.5)
            sleep(.1)
            if cfg.isHorizontal:
                wait4loading(driver)
            
            # Check if we should stop due to early book end
            if book_ended_early:
                break
                
            # Save with page numbering
            retry = 0
            savename = save_dir / f"page_{current_page:03d}.png"
            if savename.exists() and not overwrite:
                logging.debug("page %s already exists, skipping", current_page)
                continue
            
            canvas = driver.find_element(By.CSS_SELECTOR, ".currentScreen canvas")
            while retry < max_retries:
                # Capture high-quality canvas data
                canvas_base64 = capture_high_quality_canvas(driver, canvas, cfg.canvas_scale_factor)
                img_bytes = b64decode(canvas_base64)
                img = Image.open(io.BytesIO(img_bytes))
                
                # Check for blank page first (before expensive operations)
                if all(all(v == 0 for v in c) for c in img.getdata()):
                    logging.debug("Blank page %s, treated as unloaded", current_page)
                    retry += 1
                    continue
                
                # Check duplicate using original bytes (faster than cropped comparison)
                if img_bytes not in prev_imgs:
                    prev_imgs.append(img_bytes)
                    
                    # Only crop when we're sure this is a valid, non-duplicate image
                    if cfg.enable_cropping:
                        img = crop_whitespace(img, threshold=cfg.crop_threshold)
                    break
                retry += 1
                logging.debug("Retrying page %s (%s/%s)", current_page, retry, max_retries)
                sleep(0.3)
            
            if retry == max_retries:
                logging.warning("Potentially repeated page %s", current_page)
            
            img.save(savename, dpi=(300, 300))
            logging.info("Saved page %s/%s", current_page, total_pages)
    else:
        # Spread mode (original behavior)
        description = "Downloading Spreads"
        for current_spread in track(range(1, total_spreads + 1), description=description, total=total_spreads):
            # Navigate to spread
            go2spread(driver, current_spread)
            
            # Protection against infinite loop for non-existent spreads
            navigation_timeout = 0
            max_navigation_attempts = 30  # 3 seconds max
            
            while get_current_spread(driver) != current_spread:
                sleep(0.1)
                navigation_timeout += 1
                
                if navigation_timeout >= max_navigation_attempts:
                    actual_current = get_current_spread(driver)
                    logging.warning("Cannot navigate to spread %s (stuck at %s). Likely reached end of book.", 
                                  current_spread, actual_current)
                    logging.info("Stopping download at spread %s. Total downloaded: %s spreads", 
                               actual_current, actual_current)
                    break  # Break from spread loop, go to cleanup
            sleep(.1)
            wait4loading(driver)
            
            # Save with spread numbering
            retry = 0
            savename = save_dir / f"page_{current_spread:03d}.png"
            if savename.exists() and not overwrite:
                logging.debug("spread %s already exists, skipping", current_spread)
                continue
            
            # Get canvas
            canvas = driver.find_element(By.CSS_SELECTOR, ".currentScreen canvas")
            
            # Capture the spread
            while retry < max_retries:
                # Capture high-quality canvas data
                canvas_base64 = capture_high_quality_canvas(driver, canvas, cfg.canvas_scale_factor)
                img_bytes = b64decode(canvas_base64)
                img = Image.open(io.BytesIO(img_bytes))
                
                # Check for blank page first (before expensive operations)
                if all(all(v == 0 for v in c) for c in img.getdata()):
                    logging.debug("Blank spread %s, treated as unloaded", current_spread)
                    retry += 1
                    continue
                
                # Check duplicate using original bytes (faster than cropped comparison)
                if img_bytes not in prev_imgs:
                    prev_imgs.append(img_bytes)
                    
                    # Only crop when we're sure this is a valid, non-duplicate image
                    if cfg.enable_cropping:
                        img = crop_whitespace(img, threshold=cfg.crop_threshold)
                    break
                retry += 1
                logging.debug("Retrying spread %s (%s/%s)", current_spread, retry, max_retries)
                sleep(0.3)
            
            if retry == max_retries:
                logging.warning("Potentially repeated spread %s", current_spread)
            
            img.save(savename, dpi=(300, 300))
            logging.info("Saved spread %s/%s", current_spread, total_spreads)
    
    # Cleanup: đóng reader window và quay về main window
    try:
        # Đóng reader window hiện tại
        driver.close()
        # Switch về main window (window đầu tiên)
        driver.switch_to.window(driver.window_handles[0])
        logging.info("Successfully closed reader window for book: %s", book_uuid)
    except Exception as cleanup_error:
        logging.warning("Failed to cleanup reader window: %s", str(cleanup_error))
        # Nếu không đóng được, ít nhất cũng switch về main window
        try:
            driver.switch_to.window(driver.window_handles[0])
        except Exception:
            pass