from . import setup_browser
from .api import workflow
from .api import system
from .browser import get_browser_manager

# Run at import time (plugin load)
get_browser_manager().set_missing(setup_browser.prepare())

# Set web directory
WEB_DIRECTORY = "js"

# Since we don't have any nodes, these will be empty
NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

__all__ = ['NODE_CLASS_MAPPINGS', 'NODE_DISPLAY_NAME_MAPPINGS']
