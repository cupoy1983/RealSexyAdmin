# Playwright Docker seccomp profile

`../seccomp_profile.json` is copied without modification from Microsoft Playwright v1.61.0:

https://github.com/microsoft/playwright/blob/v1.61.0/utils/docker/seccomp_profile.json

Playwright is distributed under Apache License 2.0; the license is included in `PLAYWRIGHT-LICENSE`. The profile is based on the Docker default seccomp profile, with the user namespace permissions documented by Playwright:

https://playwright.dev/python/docs/docker#crawling-and-scraping

This container configuration runs the crawler as a non-root user and preserves Chromium sandboxing. It does not change the host's security configuration.
