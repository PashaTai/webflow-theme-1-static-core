# Webflow Theme 1 Static Core

Baseline builder for sites that use the same Webflow theme family as `scienceofexpertise.com`.

This repository is intended to be reused across multiple projects that share the same page logic and CMS structure but differ in branding, styling details, CSV headers, content, domain, and hosting target.

## What is included

- `build.py`: static-site builder baseline
- `config.example.json`: starter config for a new project
- `prompts/new-project-theme-1.md`: ready-to-paste prompt for Codex

## Expected inputs

- Webflow export ZIP or extracted export directory
- Posts CSV
- Optional team, categories, and tags CSV files

## Output

The builder generates a static site into `dist/` with:

- homepage and static pages
- `/blog/`
- `/blog/<slug>/`
- `/authors/<slug>/`
- `/categories/<slug>/`
- `/tags/<slug>/` when tags exist
- localized images
- `robots.txt`
- `sitemap.xml`
- `Caddyfile`

## Install

```bash
pip install beautifulsoup4 requests
```

## Usage

1. Copy `build.py` and `config.example.json` into the new project.
2. Rename `config.example.json` to `config.json`.
3. Adapt CSV column names, file paths, domain, and selectors.
4. Run:

```bash
python3 build.py --config config.json
```

5. Preview locally:

```bash
cd dist
python3 -m http.server 8000
```

## Design rule

Do not rewrite the builder from scratch for theme #1 sites. First adapt via config and selector overrides. Patch the builder only when the new export proves a real structural difference.
