"""兼容原选品浏览器导入；通用实现由 infra 共享。"""

from app.plugin.infra.crawler.browser import EdgeBrowser, find_edge

__all__ = ["EdgeBrowser", "find_edge"]
