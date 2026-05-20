from __future__ import annotations
import undetected_chromedriver as uc
import logging
from typing import Literal
from pydantic import BaseModel, ConfigDict
from semantic_version import Version
from webdriver_manager.chrome import ChromeDriverManager
from webdriver_manager.core.os_manager import ChromeType
from selenium.webdriver.chrome.service import Service


CURRENT_VERSION = Version("0.2.0")

class Config(BaseModel):
    model_config = ConfigDict(extra="allow", validate_assignment=True)
    version: str = str(CURRENT_VERSION)
    browser: Literal["chrome", "chromium"] = "chrome"
    headless: bool = True
    username: str | None = None
    password: str | None = None
    manual_login: bool = False
    viewer_size: tuple[int, int] = (1440, 1440)
    user_agent: str | None = None
    logging_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    timeout_multiplier: float = 1.0  # Multiply all timeouts by this factor
    canvas_scale_factor: float = 2.0  # Scale factor for canvas quality enhancement
    single_page_mode: bool = False  # True: download individual pages, False: download spreads (JP only)
    isHorizontal: bool = True  # True: horizontal navigation (moveToPage), False: vertical scroll navigation
    high_quality_mode: bool = True  # Enable advanced quality enhancement techniques
    enable_cropping: bool = True  # Enable automatic whitespace cropping
    crop_threshold: int = 240  # RGB threshold for cropping whitespace (0-255, higher = more aggressive)

    def get_webdriver(self):
        ua = self.user_agent or "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        options = uc.ChromeOptions()
        options.set_capability("unhandledPromptBehavior", "accept")
        options.add_argument("--high-dpi-support=1")
        options.add_argument(f"--user-agent={ua}")
        options.add_argument(f"--window-size={self.viewer_size[0]},{self.viewer_size[1]}")
        
        # High quality rendering options
        if self.high_quality_mode:
            options.add_argument("--enable-gpu-rasterization")
            options.add_argument("--enable-zero-copy")
            options.add_argument("--disable-gpu-sandbox")
            options.add_argument("--force-color-profile=srgb")
            options.add_argument("--disable-features=VizDisplayCompositor")
            options.add_argument("--use-gl=desktop")
        chrome_type = ChromeType.CHROMIUM if self.browser == "chromium" else ChromeType.GOOGLE
        # Install matching ChromeDriver and create a Service
        service = Service(ChromeDriverManager(chrome_type=chrome_type).install())
        # Handle headless mode via options
        if self.headless:
            # use new headless flag for modern Chrome
            options.add_argument("--headless=new")
        # Initialize undetected_chromedriver with correct service
        driver = uc.Chrome(options=options, service=service)
        return driver

    def config_logging(self):
        level = getattr(logging, self.logging_level)
        logging.basicConfig(level=level)
    
    @classmethod
    def from_dict(cls, data: dict) -> tuple[Config, bool]:
        """
        # Recover Config object from dictionary
        also return if it was updated
        """
        if "version" not in data:
            raise ValueError("Version not found in data")
        data_version = Version(data.pop("version"))
        if (data_version.major, data_version.minor) == (CURRENT_VERSION.major, CURRENT_VERSION.minor):
            # Ensure all fields exist for same major.minor version
            if "canvas_scale_factor" not in data:
                data["canvas_scale_factor"] = cls.canvas_scale_factor
            if "single_page_mode" not in data:
                data["single_page_mode"] = False  # Default value
            if "isHorizontal" not in data:
                data["isHorizontal"] = True  # Default value
            if "high_quality_mode" not in data:
                data["high_quality_mode"] = True  # Default value
            if "crop_threshold" not in data:
                data["crop_threshold"] = 240  # Default value
            if "enable_cropping" not in data:
                data["enable_cropping"] = True  # Default value
            return Config(**data), data_version.patch < CURRENT_VERSION.patch
        if data_version.major > CURRENT_VERSION.major:
            raise ValueError("Unsupported config version")
        if data_version < Version("0.2.0"):
            data["viewer_size"] = data.get("viewer_size", cls.viewer_size)
            data["canvas_scale_factor"] = data.get("canvas_scale_factor", cls.canvas_scale_factor)
            data["single_page_mode"] = data.get("single_page_mode", False)
            data["isHorizontal"] = data.get("isHorizontal", True)
        return Config(**data), True
        
