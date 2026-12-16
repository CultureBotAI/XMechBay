---
name: setup-lbnl-lib-services
description: Finish or check the LBNL library-services setup on one Mac — publisher TDM keys (Elsevier, Springer LifeScience and the rest), CBORG MCP servers (Context7, Tavily, Valency), Zotero, institution-only databases, and getting keys and servers into agent sessions. Use when the user asks to set up, enter, rotate or check LBNL/TDM/publisher API keys, the CBORG key path, Zotero for agents, or follows an XMechBay coordinator's "Finish setting up the LBNL library services" note. For using these services once they are set up, see lbnl-literature-and-db-access.
---

# Set up LBNL library services

Bring one Mac to the state the XMechBay coordinator asks for: publisher keys in
`~/.config/lbnl-tdm.env`, the CBORG key reachable by agent sessions, Zotero synced to
`~/Zotero`, and the user's own check of the institution-only databases. Work read-only
first, change one thing at a time with the user's OK, and canary each change. Once
setup is done, `lbnl-literature-and-db-access` covers how to use these services.

The maintained source of this skill is `.agents/skills/setup-lbnl-lib-services/SKILL.md`
in the CultureBotAI/XMechBay repository. User-level copies are refreshed from a reviewed
commit of that file; don't edit them in place.

Record per-host status (what's done, backups, canary results) under ignored
`.local/records/` or in the coordinator's deployment workspace, never in this file.

## Hard rules

- **Never print, log, copy or transmit key values.** Only key names, lengths and
  yes/no checks may be shown. The checks below read the key files to compute those;
  nothing else may. This covers `~/.config/lbnl-tdm.env`, `~/.config/cborg.env` and
  `~/.secrets`.
- **Never search for or open the user's own secrets file.** The user knows where it is
  and copies keys from it themselves.
- **The user types the keys.** Agents never enter, paste or pipe a key into anything.
  Keys go in only through the helper's hidden prompts (Part 1, step 1).
- **Every agent step needs the user's OK** for that step, and gets one canary before any
  batch. Back up any file before editing it, with a fresh timestamp each time:
  `cp -p F F.bak-<what>-$(date +%Y%m%d-%H%M%S)`. Don't rely on the scripts' own backups;
  they're created only on the first run.
- **No bulk downloads** from licensed or institution-only sites. Agents may read single
  public summary pages only.
- **Never send keys to the coordinator or anyone else.** Report step status only.

## Locations

| Thing | Path |
|---|---|
| Key helper | `scripts/adhoc/setup_lbnl_tdm_keys.py` in a checkout of this repository at the commit the coordinator pins. Below, `R` is that checkout and `H` the helper's absolute path. |
| Permissions tool | `scripts/adhoc/allow_cborg_mcp_tools.py` in the same checkout |
| Launcher, canaries, CBORG key provisioning | `with_lbnl_access.sh`, `lbnl_provider_canary.py` and `provision_cborg_key.py` (which imports `deploy_lbnl_access`), in `scripts/adhoc/` of the deployment workspace the coordinator names. This repository doesn't ship them. Find the folder with `find <workspace root> -maxdepth 4 -name with_lbnl_access.sh`. Below, `D` is that folder. |
| Readiness inventory | `scripts/adhoc/lbnl_readiness_inventory.py` in this repository |
| Reference doc | [`docs/lbnl-tdm-and-cborg-mcp.md`](../../../docs/lbnl-tdm-and-cborg-mcp.md) |
| Publisher keys | `~/.config/lbnl-tdm.env` (mode 0600) |
| CBORG key | `~/.config/cborg.env` (`CBORG_API_KEY`, mode 0600) |
| Codex MCP config | `$CODEX_HOME/config.toml`, default `~/.codex/config.toml` (`bearer_token_env_var = "CBORG_API_KEY"`) |
| agy MCP config | `~/.gemini/config/mcp_config.json` |

If a path is missing, search with `find`, which doesn't skip gitignored files, before
calling it absent.

### Accepted key-helper hashes (full SHA-256)

| Hash | What it is | Rule |
|---|---|---|
| `24ef24c709c7d048a69baff79f607b89452db82c1dd4431061c8364805788de3` | Private-operations build that has the urllib3 logging guard | Accept. |
| `a4cf6bd06e7c429f8f81fdd63f60262572a1e7e81a510ff1c40f23d3e10c48bf` | Private-operations build without that guard | Accept **only with `--no-canary`**, never with `--verify-elsevier`. |
| `7ff649fb06d696270e15cc31e04a61eea2bca6acbe04a1c3f037e9c4112c0985` | This repository's `scripts/adhoc/setup_lbnl_tdm_keys.py` with the urllib3 logging guard (#185) | Accept. |
| `3da1444cce1d7aa107fd1aa1c5fba9c33a74420ed77b4378cc800af28a35bcd0` | This repository's earlier helper (2fb5051), without that guard | Accept **only with `--no-canary`**, never with `--verify-elsevier`. |
| anything else | — | Stop and ask the coordinator. |

Without the guard, urllib3 can pass a full Springer request URL, `api_key` included, to
any root log handler during the live canaries. `--no-canary` skips those canaries, but
`--verify-elsevier` still calls Elsevier live, so never combine it with an unguarded build.

`tests/test_cborg_and_tdm_helpers.py` fails unless this table has an Accept row for the
current helper's hash, so any change to the helper must update the table in the same PR.

## Step 0: read-only state check (no OK needed)

```bash
echo "$(scutil --get ComputerName) / $(sysctl -n machdep.cpu.brand_string)"   # which Mac?
R='/path/to/pinned/xmechbay-checkout'     # edit first: the checkout the coordinator pinned
H="$R/scripts/adhoc/setup_lbnl_tdm_keys.py"
shasum -a 256 "$H"                        # compare with the accepted-hash table above
ls -l ~/.config/lbnl-tdm.env ~/.config/cborg.env
python3 -I - <<'EOF'                      # names and lengths only; empty keys show len=0
import os, re
for p in ('~/.config/lbnl-tdm.env', '~/.config/cborg.env'):
    p = os.path.expanduser(p)
    if not os.path.exists(p):
        print(p, 'MISSING'); continue
    for line in open(p):
        m = re.match(r'\s*(?:export\s+)?([A-Z_]+)=(.*)', line)
        if m:
            v = m.group(2).strip().strip('"').strip("'")
            ref = ' (reference)' if v.startswith('$') else ''
            print(f'{m.group(1):30} len={len(v)}{ref}')
EOF
for f in ~/.zshenv ~/.zshrc ~/.bashrc ~/.bash_profile; do   # 1 = present, 0 = absent, empty = no such file
  printf '%s lbnl=%s cborg=%s\n' "$f" \
    "$(grep -c '^# >>> lbnl-tdm api keys >>>' "$f" 2>/dev/null)" \
    "$(grep -c '^# >>> cborg api key >>>' "$f" 2>/dev/null)"; done
ls -d /Applications/Zotero.app ~/Zotero/zotero.sqlite ~/Zotero/storage 2>&1
```

`(reference)` marks entries like `SPRINGER_API_KEY`, `SPRINGERNATURE_API_KEY`,
`TDM_API_TOKEN` and `CAS_API_KEY`. They hold a primary key's name, such as
`$WILEY_TDM_TOKEN`, so their length is the length of that name. They're correct.

Report the results to the user as a short status list before proposing anything.

## Part 1: the user's steps (guide them; don't do these yourself)

1. **Publisher keys.** If `~/.config/lbnl-tdm.env` exists, back it up first, as in the
   hard rules. The user then runs this in a **separate Terminal window** (not `!` in
   Claude Code, because getpass needs a real terminal). That window has no `$H`, so give
   the user the command with the absolute path you hashed in Step 0 written out:
   ```bash
   python3 /absolute/path/from/step-0/scripts/adhoc/setup_lbnl_tdm_keys.py --no-canary
   ```
   - `ELSEVIER_API_KEY`: paste the Elsevier key from the user's own secrets file.
   - `SPRINGER_LIFESCIENCE_API_KEY`: press Enter. It is **meant** to be the same as the
     Springer metadata key; the helper falls back to it.
   - Every other prompt: press Enter to keep the current value.
   - **Elsevier insttoken:** don't enter it anywhere. `ELSEVIER_INST_TOKEN` isn't carried
     by the helper or launcher yet; tell the coordinator. Without it, Elsevier full text
     works only on the LBL network or VPN.
   - Ctrl-C at a prompt is safe: the helper writes nothing until all prompts are
     answered. Check with the file's modification time.
   - The helper writes `~/.config/lbnl-tdm.env` and adds a loader block to `~/.zshenv`
     (creating it if missing) and to whichever of `~/.zshrc`, `~/.bashrc` and
     `~/.bash_profile` already exist. It prints a masked "Configured Variables Summary"
     with `set (len=N)` per key.
   - Other flag combinations:
     - `--check-only --no-canary`: lengths only; no prompts, no network, no writes.
     - `--check-only --sync-rc --no-canary`: only adds the loader blocks to the shell
       files.
     - `--sync-rc` on its own still prompts for every key and rewrites the env file.
     - `--check-only` without `--no-canary` **contacts every provider and may rewrite
       the env file**. Treat it as a live step: get the user's OK and use a helper whose
       hash the table accepts without `--no-canary`.
   - **Verify step 1 yourself**, using the Step 0 length listing. Don't trust the summary
     on sight.
     - Step 1 is done only when `ELSEVIER_API_KEY len > 0`. If it shows `len=0`, the paste
       didn't register; that has happened while every other key was fine. Back up the
       file again, have the user re-run the helper, paste at the Elsevier prompt, and
       press Enter everywhere else. Verify again.
     - Stop when the key is set, or when the user confirms their secrets file has no
       Elsevier key. In that case, record "waiting on the coordinator for an Elsevier
       key".
     - `SPRINGER_LIFESCIENCE_API_KEY` having the same length as the metadata key is
       expected; don't flag it. If a LifeScience check gives a 401, look for another
       cause (endpoint, query or entitlement), not the shared key.
2. **Zotero.** Install Zotero 7 from zotero.org, sign in (Settings → Sync), turn on file
   syncing, keep the data folder at `~/Zotero` (what `ZOTERO_DATA_DIR` points to), and let
   the first sync finish. Agents only read `zotero.sqlite`, and only while Zotero is quit
   or idle.
3. **Institution-only databases** (BioCyc, ICSD, WebCSD/CCDC, CHEMnetBASE, SciFinder-n,
   Reaxys; `lbnl-literature-and-db-access` also lists UCB Library Search). The user
   connects to the LBL network or VPN, opens each in a browser, signs in where needed
   (SciFinder-n and Reaxys), and notes which work.
4. **Tell the coordinator** which steps are done on this Mac. No keys.

## Part 2: agent steps (each needs the user's OK)

### A. CBORG key path

Codex reads `CBORG_API_KEY` from the session's environment. If no shell file loads
`~/.config/cborg.env`, sessions don't get it.

- **If `~/.config/cborg.env` is missing:** stop and ask the user or coordinator.
  `provision_cborg_key.py` in the deployment workspace creates it, but it must be run
  from that `scripts/adhoc/` folder (it imports `deploy_lbnl_access`), and only with
  their OK.
- **Preferred fix:** the per-request header helper `mcp_env_headers.py` (not in this
  repository). Use it only once it's been committed through a reviewed PR. Check first.
- **Fallback:** back up each file, then add this block to `~/.zshenv`, and to
  `~/.bashrc` if the user's login shell is bash (`echo $SHELL`; on macOS,
  `~/.bash_profile` normally loads `~/.bashrc`):
  ```sh
  # >>> cborg api key >>>
  if [ -f "$HOME/.config/cborg.env" ]; then
    . "$HOME/.config/cborg.env"
  fi
  # <<< cborg api key <<<
  ```
  In `~/.bashrc`, put the block **above** any early return for non-interactive shells,
  such as `case $- in *i*) ;; *) return;; esac` or `[ -z "$PS1" ] && return`. Otherwise
  non-interactive shells never load it.
- **Canary** (prints yes/no answers and an HTTP status only):
  ```bash
  env -i HOME=$HOME PATH=/usr/bin:/bin zsh -c '[ -n "$CBORG_API_KEY" ] && echo true || echo false'
  env -i HOME=$HOME PATH=/usr/bin:/bin bash -ic '[ -n "$CBORG_API_KEY" ] && echo true || echo false'
  grep -n -E 'case \$- in|-z "\$PS1"|^# >>> cborg api key' ~/.bashrc   # block must come before any guard
  env -i HOME=$HOME PATH=/usr/bin:/bin zsh -c '
  curl -sS -o /dev/null -w "context7 initialize: HTTP %{http_code}\n" --max-time 30 \
    -H @<(printf "Authorization: Bearer %s\n" "$CBORG_API_KEY") \
    -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"initialize\",\"params\":{\"protocolVersion\":\"2025-06-18\",\"capabilities\":{},\"clientInfo\":{\"name\":\"probe\",\"version\":\"0\"}}}" \
    https://api.cborg.lbl.gov/mcp/context7'
  ```
  - Expect `true`, `true`, a grep listing with the cborg marker above any guard line, and
    `HTTP 200`.
  - Don't test non-interactive bash by sourcing `~/.bashrc` through `BASH_ENV`. On one
    Mac that hung for 10 minutes. Use the line-number check instead.
  - The `-H @<(printf …)` form keeps the key off the command line.
  - A bash `-i` or `-l` test shell may start a spare ssh-agent from `~/.bashrc`. Tell
    the user its pid rather than killing it unasked.

### B. Provider checks for new keys (after the user's step 1)

Run one check per **newly entered** key, through the same launcher that later jobs use:
`with_lbnl_access.sh`, or the Mac's pinned gate if the coordinator set one up.

- `--output-dir` **must contain a `.temp` or `.local` path component**; otherwise the
  live run is refused (`local_preflight_or_persistence_failed`).
- `--plan` is free but doesn't validate `--output-dir`, so check the path yourself.
- **Elsevier full text needs the LBL network or VPN** while there's no insttoken.
  Confirm the connection first. A 401/403 off-network is expected and doesn't mean the
  key is bad.

```bash
D='/path/to/deployment-workspace/scripts/adhoc'   # edit first: from the Locations table
OUT="${D%/scripts/adhoc}/.temp/lbnl-canaries-$(date +%Y%m%d)"
"$D/with_lbnl_access.sh" python3 -I "$D/lbnl_provider_canary.py" --provider elsevier --output-dir "$OUT" --plan
"$D/with_lbnl_access.sh" python3 -I "$D/lbnl_provider_canary.py" --provider elsevier --output-dir "$OUT"
# LifeScience shares the metadata key by design. If it gave a 401 before, check it with --provider springer_lifescience.
```

Verify that the sanitized receipt exists under `$OUT` and is non-empty; don't rely on the
exit code. A metadata pass proves metadata access only. Afterwards, the read-only
readiness inventory (run by the coordinator over ssh) should show `zotero_sqlite: true`
once Zotero has synced.

### C. Restart sessions so they pick up the keys

Sessions started before a change don't see it.

1. **Inventory first.** List the running Codex, agy and Claude Code sessions. For each,
   find out whether it is mid-task or has **background tasks** (shells it started, long
   jobs, watchers). A restart kills them, and a careless resume can pick up or re-run
   work.
2. **One canary per Mac.** Restart one session that is idle with no prompt showing and
   nothing running in the background. Confirm that the Context7, Tavily and Valency
   servers and the LBNL skills appear.
3. **Then small batches.** Resumes cost usage.

### D. Claude Code and agy

Register the three CBORG servers in one client first, then the others. `R` is the
pinned checkout, as in the Locations table.

- **Claude Code:**
  `claude mcp add --scope user --transport http <name> https://api.cborg.lbl.gov/mcp/<name> --header 'Authorization: Bearer ${CBORG_API_KEY}'`
  - Use single quotes so the *variable name* is stored and Claude Code expands it at
    runtime. Double quotes would write the real key into the user config file.
  - That file is `~/.claude.json`, or `$CLAUDE_CONFIG_DIR/.claude.json` when the
    profile sets `CLAUDE_CONFIG_DIR`. Register and check once per profile the operator
    names.
  - Expansion at user scope is unverified. After adding the first server, check with a
    count only, which never prints the line, from the same profile's environment:
    `grep -c 'Bearer \${CBORG_API_KEY}' "${CLAUDE_CONFIG_DIR:-$HOME}/.claude.json"`
    (expect ≥ 1). Then confirm that `claude mcp list` shows the server connected from a
    fresh shell.
  - If expansion doesn't work, stop and use a header helper. Never type the literal key.
- **agy:** `~/.gemini/config/mcp_config.json`. Back it up first.
- **Permissions:**
  - `python3 -I "$R/scripts/adhoc/allow_cborg_mcp_tools.py"` is a dry run that prints
    counts and hash prefixes, not a diff. Show the user those counts, then use `--apply`
    with their OK.
  - Back up `~/.gemini/antigravity-cli/settings.json` and `~/.claude/settings.json`
    yourself first. The tool's own backup is created only if it doesn't already exist,
    so `--undo` restores the *first-ever* backup, not the state before the last
    `--apply`.
  - The tool edits `~/.claude/settings.json` only (#189). A Claude Code profile whose
    `$CLAUDE_CONFIG_DIR/settings.json` is a separate file, not a symlink to that one,
    doesn't get the permissions; tell the user which profiles are left out.
- **Skills:** this skill expects `lbnl-literature-and-db-access` and
  `lbnl-mech-record-review`, which this repository doesn't ship; get them from the
  source the coordinator names.
  - Claude Code reads user skills from `$CLAUDE_CONFIG_DIR/skills` (default
    `~/.claude/skills`). On a Mac with several Claude Code profiles, install them into
    each profile the operator names, not only `~/.claude/skills`.
  - `scripts/sync_user_skills.py` can do this, but it syncs **every** skill, not just
    these two. It links each skill found in `--canonical` (default `~/.agents/skills`)
    or in any tool directory into all the others, and without `--tool` it targets the
    Claude Code, Codex and Antigravity folders. So put the two skills in the canonical
    directory first, pass one `--tool` per profile the operator named, run it without
    `--apply`, and show the user every new link in the table before applying.
  - For agy and Codex, follow the coordinator's directions.

## Reporting

End with a short per-step status for this Mac (done / waiting on the user / blocked, and
why), the backup paths created, and what each canary proved. Never include key values.
Write host-specific records to `.local/records/` or the deployment workspace, not into
this skill.
