# Security notes

## Revoked credential in git history

`src/offline/verify_ops.py` at commit `38eea98` contained a DashScope API key literal
(`sk-72…`, 35 chars). The value was removed from the file in a later commit, so `HEAD`
only contains the placeholder `sk-TEST-DUMMY-NOT-A-REAL-KEY-000000`.

The exposed key has been revoked. Verification on 2026-12-11:

- `GET https://dashscope.aliyuncs.com/compatible-mode/v1/models` → `401 invalid_api_key`
- `GET https://dashscope-intl.aliyuncs.com/compatible-mode/v1/models` → `401 invalid_api_key`

Because the key no longer authenticates against either DashScope region, the historical
blob is inert and rewriting published git history was not considered necessary. If you
find this key still accepted anywhere, please open an issue so we can treat it as a live
leak.

## No credentials in the repository

- `.env` has never been committed (`git log --all -- .env` is empty).
- A full-history scan over all commits (`git grep` across `git rev-list --all`) for
  `sk-…`, `xai-…`, `ghp_…`, `github_pat_…`, `AKIA…`, `AIza…`, `hf_…`, `xox…` and
  `BEGIN … PRIVATE KEY` finds only the one entry above.
- Runtime keys are supplied through environment variables / GitHub secrets.

## Reporting

If you believe you have found a live credential in this repository, please report it
privately to the team email listed in the competition registration rather than opening
a public issue.