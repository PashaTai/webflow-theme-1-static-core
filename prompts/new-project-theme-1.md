This project is a new site built on Webflow theme #1.

Use the baseline from the `webflow-theme-1-static-core` repository.

Requirements:

1. Reuse the existing baseline builder instead of writing a new one from scratch.
2. First adapt via config and selectors.
3. Only patch builder logic if the new export proves a real structural difference.
4. Build a static site into `dist/`.
5. Preserve the same core behavior:
   - blog index
   - post pages
   - author/category/tag archives when present
   - localized images
   - robots.txt
   - sitemap.xml
   - Caddyfile
6. Validate locally before deploy.
7. If deployment is requested, use the `do-static-deploy` skill.

Do not redesign the architecture unless the new theme variant genuinely requires it.
