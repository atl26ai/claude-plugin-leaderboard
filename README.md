# Claude Code plugin leaderboard

A daily, static table of the plugins and skills in Anthropic's official Claude Code marketplaces, plus the 100 most-starred
community marketplaces on GitHub (repos with a `.claude-plugin/marketplace.json`, found weekly by repository search), with public indicators:
installs (Anthropic's published weekly stats), stars and star growth, npm and release downloads, latest release, last
commit, open issues, licence, security advisories, and links to public discussion. Unofficial; not affiliated with Anthropic.

- `build/fetch.py` reads public APIs (GitHub REST with the workflow's built-in token, npm downloads, Hacker News search)
  and writes `data/snapshots/<date>.json`, `data/latest.json`, `data/installs_history.json`.
- `build/render.py` builds `site/` (leaderboard, one page per entry, `about.html`, `suggestions.json`) and fails if the
  output contains anything that looks private.
- `.github/workflows/daily.yml` runs both twice a day, commits the snapshot and deploys GitHub Pages.

Standard-library Python 3 only. No secrets, no scraping, no installs.

`suggestions.json` is advisory: entries that match a generic profile of needs, each with supply-chain facts and a
checklist. Nothing should be installed from it without a person's review of a pinned version.

Licence: MIT for the code. Data comes from the sources named in `about.html`, under their own terms.
